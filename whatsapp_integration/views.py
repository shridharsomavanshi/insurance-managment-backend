import json
import logging
import os
import hmac
import hashlib
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from insurance.models import InsuranceRecord
from payments.models import Payment
from .models import WhatsAppConfig, WhatsAppMessageLog, RenewalReminderJob, RenewalReminderOptOut
from .renewals import STAGES, enqueue
from .serializers import (
    WhatsAppConfigSerializer,
    WhatsAppMessageLogSerializer,
    WhatsAppTestMessageSerializer,
)
from .services import (
    GENERAL_HEADER_IMAGE_PATH,
    WhatsAppClient,
    format_template_amount,
    normalize_phone_number,
)

logger = logging.getLogger(__name__)


class StandardPagination(PageNumberPagination):
    page_size = 15
    page_size_query_param = "page_size"
    max_page_size = 100


class WhatsAppConfigView(APIView):
    """
    GET  /api/whatsapp/config/ -> Fetch current WhatsApp Meta API settings
    PUT  /api/whatsapp/config/ -> Update WhatsApp Meta API settings
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        config = WhatsAppConfig.get_config()
        serializer = WhatsAppConfigSerializer(config)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request):
        config = WhatsAppConfig.get_config()
        serializer = WhatsAppConfigSerializer(config, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            {
                "message": "WhatsApp configuration updated successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class WhatsAppTestMessageView(APIView):
    """
    POST /api/whatsapp/send-test/
    Send a test WhatsApp message to verify Meta Cloud API connectivity.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = WhatsAppTestMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        target_phone = data["phone_number"]
        test_type = data["test_type"]
        config = WhatsAppConfig.get_config()

        if test_type == "direct_text":
            text_body = data.get("custom_text") or (
                "🧪 *InsureLedger WhatsApp Test*\n\n"
                "Congratulations! Your Meta WhatsApp Cloud API connection has been verified successfully.\n\n"
                "Policy and payment updates will now automatically be dispatched through this number."
            )
            log = WhatsAppClient.send_text_message(
                to_phone=target_phone,
                text=text_body,
                is_test=True,
            )
        elif test_type == "template_policy":
            body_params = [
                "Test Customer",
                "MH 12 AB 1234",
                "POL-TEST-001",
                "Test General Insurance",
                "2026-12-31",
                format_template_amount(15000, config.policy_template_name),
                format_template_amount(5000, config.policy_template_name),
                format_template_amount(10000, config.policy_template_name),
            ]
            log = WhatsAppClient.send_template_message(
                to_phone=target_phone,
                template_name=config.policy_template_name,
                language_code=config.policy_template_language,
                body_parameters=body_params,
                message_type="TEST",
                header_image_path=GENERAL_HEADER_IMAGE_PATH if config.policy_use_header_image else None,
            )
        elif test_type == "template_payment":
            body_params = [
                "Test Customer",
                "MH 12 AB 1234",
                "RCP-TEST-99",
                format_template_amount(5000, config.payment_template_name),
                "2026-09-25",
                "UPI",
                format_template_amount(5000, config.payment_template_name),
            ]
            log = WhatsAppClient.send_template_message(
                to_phone=target_phone,
                template_name=config.payment_template_name,
                language_code=config.payment_template_language,
                body_parameters=body_params,
                message_type="TEST",
                header_image_path=GENERAL_HEADER_IMAGE_PATH if config.payment_use_header_image else None,
            )
        else:
            return Response(
                {"error": "Invalid test_type specified."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        log_data = WhatsAppMessageLogSerializer(log).data
        success = log.status in ("sent", "delivered", "read")
        msg = (
            f"Meta accepted the test message for {log.recipient_phone}. Delivery is not confirmed yet; check webhook updates."
            if success
            else f"Failed to send test message: {log.error_message}"
        )

        return Response(
            {
                "success": success,
                "message": msg,
                "log": log_data,
            },
            status=status.HTTP_200_OK if success else status.HTTP_400_BAD_REQUEST,
        )


class WhatsAppMessageLogViewSet(viewsets.ReadOnlyModelViewSet):
    """
    GET /api/whatsapp/logs/ -> List delivery audit logs with filtering and pagination
    GET /api/whatsapp/logs/<id>/ -> View detailed log
    """
    permission_classes = [IsAuthenticated]
    serializer_class = WhatsAppMessageLogSerializer
    pagination_class = StandardPagination

    def get_queryset(self):
        queryset = WhatsAppMessageLog.objects.select_related(
            "customer", "insurance_record", "insurance_record__vehicle", "payment"
        ).all()

        params = self.request.query_params
        msg_type = params.get("message_type")
        msg_status = params.get("status")
        phone = params.get("phone") or params.get("recipient")
        search = params.get("search")
        is_test = params.get("is_test")

        if msg_type:
            queryset = queryset.filter(message_type__iexact=msg_type.strip())
        if msg_status:
            queryset = queryset.filter(status__iexact=msg_status.strip())
        if phone:
            clean_phone = normalize_phone_number(phone)
            queryset = queryset.filter(recipient_phone__icontains=clean_phone)
        if search:
            queryset = queryset.filter(
                recipient_phone__icontains=search
            ) | queryset.filter(
                template_name__icontains=search
            ) | queryset.filter(
                customer__name__icontains=search
            ) | queryset.filter(
                wamid__icontains=search
            )
        if is_test is not None and is_test != "":
            queryset = queryset.filter(is_test=is_test.lower() in ("true", "1"))

        return queryset.order_by("-created_at")


class WhatsAppSendPolicyView(APIView):
    """POST /api/whatsapp/records/<record_id>/send/"""
    permission_classes = [IsAuthenticated]

    def post(self, request, record_id):
        record = get_object_or_404(InsuranceRecord, pk=record_id)
        log = WhatsAppClient.send_policy_issued_notification(record, async_send=False)
        if not log:
            return Response(
                {"error": "WhatsApp sending is disabled or could not be initiated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        success = log.status in ("sent", "delivered", "read")
        msg = (
            f"Meta accepted the policy notification for {log.recipient_phone} "
            f"(WAMID: {log.wamid or 'pending'}). Delivery is unconfirmed until webhook updates arrive."
            if success
            else f"Failed to send policy notification: {log.error_message}"
        )
        return Response(
            {
                "success": success,
                "message": msg,
                "log": WhatsAppMessageLogSerializer(log).data,
            },
            status=status.HTTP_200_OK if success else status.HTTP_400_BAD_REQUEST,
        )


class WhatsAppSendPaymentView(APIView):
    """POST /api/whatsapp/payments/<payment_id>/send/"""
    permission_classes = [IsAuthenticated]

    def post(self, request, payment_id):
        payment = get_object_or_404(Payment, pk=payment_id)
        log = WhatsAppClient.send_payment_received_notification(payment, async_send=False)
        if not log:
            return Response(
                {"error": "WhatsApp sending is disabled or could not be initiated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        success = log.status in ("sent", "delivered", "read")
        msg = (
            f"Meta accepted the payment receipt for {log.recipient_phone} "
            f"(WAMID: {log.wamid or 'pending'}). Delivery is unconfirmed until webhook updates arrive."
            if success
            else f"Failed to send payment receipt: {log.error_message}"
        )
        return Response(
            {
                "success": success,
                "message": msg,
                "log": WhatsAppMessageLogSerializer(log).data,
            },
            status=status.HTTP_200_OK if success else status.HTTP_400_BAD_REQUEST,
        )


class WhatsAppResendLogView(APIView):
    """POST /api/whatsapp/logs/<log_id>/resend/"""
    permission_classes = [IsAuthenticated]

    def post(self, request, log_id):
        original_log = get_object_or_404(WhatsAppMessageLog, pk=log_id)
        if original_log.message_type == "RENEWAL_REMINDER":
            return Response({"error": "Renewal reminders cannot be resent from logs. Use the policy renewal button; all safety checks apply."}, status=400)
        config = WhatsAppConfig.get_config()

        if original_log.template_name:
            body_params = original_log.parameters.get("body", [])
            is_payment = original_log.message_type == "PAYMENT_RECEIPT" or original_log.template_name == config.payment_template_name
            if is_payment:
                language_code = config.payment_template_language or "en"
            else:
                language_code = config.policy_template_language or "en"
            use_header_image = bool((original_log.parameters or {}).get("header_image")) or (
                config.payment_use_header_image if is_payment else config.policy_use_header_image
            )
            new_log = WhatsAppClient.send_template_message(
                to_phone=original_log.recipient_phone,
                template_name=original_log.template_name,
                language_code=language_code,
                body_parameters=body_params,
                context_data={
                    "customer": original_log.customer,
                    "insurance_record": original_log.insurance_record,
                    "payment": original_log.payment,
                },
                message_type=original_log.message_type,
                header_image_path=GENERAL_HEADER_IMAGE_PATH if use_header_image else None,
            )
        else:
            text = original_log.parameters.get("text", "")
            new_log = WhatsAppClient.send_text_message(
                to_phone=original_log.recipient_phone,
                text=text,
                is_test=original_log.is_test,
            )

        success = new_log.status in ("sent", "delivered", "read")
        msg = (
            f"Meta accepted the resent message for {new_log.recipient_phone} "
            f"(WAMID: {new_log.wamid or 'pending'}). Delivery is unconfirmed until webhook updates arrive."
            if success
            else f"Resend failed: {new_log.error_message}"
        )
        return Response(
            {
                "success": success,
                "message": msg,
                "log": WhatsAppMessageLogSerializer(new_log).data,
            },
            status=status.HTTP_200_OK if success else status.HTTP_400_BAD_REQUEST,
        )


@method_decorator(csrf_exempt, name="dispatch")
class WhatsAppWebhookView(APIView):
    """
    Official Meta Cloud API Webhook Handler:
    - GET  /api/whatsapp/webhook/ -> Hub challenge verification
    - POST /api/whatsapp/webhook/ -> Real-time status updates (sent, delivered, read, failed)
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        mode = request.GET.get("hub.mode")
        verify_token = (request.GET.get("hub.verify_token") or "").strip()
        challenge = request.GET.get("hub.challenge")

        config = WhatsAppConfig.get_config()
        configured_secret = (config.webhook_verify_token or "insure_wa_webhook_secret_key").strip()

        if mode == "subscribe" and verify_token == configured_secret:
            logger.info("Meta WhatsApp Webhook successfully verified with challenge.")
            return HttpResponse(challenge or "", content_type="text/plain", status=200)

        logger.warning(
            "Meta WhatsApp Webhook verification failed. Received mode=%s verify_token_present=%s",
            mode,
            bool(verify_token),
        )
        return HttpResponse("Verification token mismatch", status=403)

    def post(self, request):
        app_secret = os.getenv("WHATSAPP_APP_SECRET", "").strip()
        if app_secret:
            expected = "sha256=" + hmac.new(app_secret.encode("utf-8"), request.body, hashlib.sha256).hexdigest()
            signature = request.headers.get("X-Hub-Signature-256", "")
            if not hmac.compare_digest(expected, signature):
                logger.warning("Meta WhatsApp Webhook signature validation failed.")
                return HttpResponse("Invalid webhook signature", status=403)
        try:
            payload = json.loads(request.body.decode("utf-8")) if request.body else {}
        except Exception:
            if isinstance(getattr(request, "data", None), dict):
                payload = request.data
            else:
                logger.warning("Meta WhatsApp Webhook received malformed JSON payload.")
                return HttpResponse("Invalid webhook payload", status=400)

        if not isinstance(payload, dict):
            logger.warning("Meta WhatsApp Webhook received non-object JSON payload.")
            return HttpResponse("Invalid webhook payload", status=400)

        entries = payload.get("entry") or []
        for entry in entries:
            changes = entry.get("changes") or []
            for change in changes:
                value = change.get("value") or {}
                for incoming in value.get("messages") or []:
                    msg_type = incoming.get("type")
                    sender_phone = normalize_phone_number(incoming.get("from", ""))
                    text = (incoming.get("text") or {}).get("body", "").strip().upper()
                    logger.info(
                        "Received incoming WhatsApp message type=%s from=%s wamid=%s",
                        msg_type,
                        sender_phone or incoming.get("from", ""),
                        incoming.get("id", ""),
                    )
                    if text in ("STOP", "UNSUBSCRIBE") and sender_phone:
                        opt_out, _ = RenewalReminderOptOut.all_objects.get_or_create(recipient_phone=sender_phone)
                        if opt_out.deleted_at:
                            opt_out.restore()

                statuses = value.get("statuses") or []
                for item in statuses:
                    wamid = item.get("id")
                    meta_status = item.get("status")  # sent, delivered, read, failed
                    recipient_id = item.get("recipient_id", "")

                    if not wamid or not meta_status:
                        logger.warning("Webhook status item missing id or status: %s", item)
                        continue

                    with transaction.atomic():
                        log = WhatsAppMessageLog.all_objects.select_for_update().filter(wamid=wamid).first()
                        if not log:
                            logger.warning(
                                "Webhook status '%s' received for unmatched WAMID %s (recipient=%s)",
                                meta_status,
                                wamid,
                                recipient_id,
                            )
                            continue

                        errors = item.get("errors") or []
                        event = {
                            "status": meta_status,
                            "timestamp": item.get("timestamp"),
                            "errors": errors,
                        }
                        existing_events = list(log.delivery_events or [])
                        if event not in existing_events:
                            log.delivery_events = [*existing_events, event]

                        ranks = {"queued": 0, "sent": 1, "failed": 2, "delivered": 3, "read": 4}
                        if meta_status in ("sent", "delivered", "read", "failed"):
                            if ranks.get(meta_status, 0) > ranks.get(log.status, 0):
                                log.status = meta_status

                        if meta_status == "failed":
                            err_parts = []
                            for err in errors:
                                code = err.get("code")
                                title = err.get("title") or err.get("message") or "Unknown error"
                                details = (err.get("error_data") or {}).get("details") or ""
                                part = f"[{code}] {title}" if code else title
                                if details and details not in part:
                                    part = f"{part} ({details})"
                                err_parts.append(part)
                            err_str = "; ".join(err_parts) or "Meta reported delivery failure without error details."
                            log.error_message = f"Delivery failed: {err_str}"
                            logger.error(
                                "WhatsApp delivery failed via webhook: log_id=%s wamid=%s recipient=%s error=%s",
                                log.pk,
                                wamid,
                                log.recipient_phone,
                                err_str,
                            )
                        elif meta_status in ("delivered", "read") and log.status == meta_status:
                            log.error_message = ""

                        log.save()
                        logger.info(
                            "Processed WhatsApp webhook: log_id=%s wamid=%s webhook_status=%s stored_status=%s",
                            log.pk,
                            wamid,
                            meta_status,
                            log.status,
                        )

        return HttpResponse("EVENT_RECEIVED", status=200)


class WhatsAppRenewalView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, record_id):
        record = get_object_or_404(InsuranceRecord.objects.select_related("customer", "vehicle"), pk=record_id)
        config = WhatsAppConfig.get_config()
        if not config.is_enabled:
            return Response({"error": "WhatsApp sending is disabled."}, status=400)
        try:
            job, created = enqueue(record)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)
        if job.stage not in config.renewal_stages:
            return Response({"error": "This reminder stage is disabled."}, status=400)
        return Response({"success": True, "job_id": job.pk, "status": job.status,
                         "message": "Renewal reminder queued for the worker." if created else
                         f"This stage already exists ({job.status}); no duplicate queued."}, status=202)


class WhatsAppRenewalTestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        config = WhatsAppConfig.get_config()
        stage = request.data.get("stage", 30)
        if type(stage) is not int or stage not in STAGES:
            return Response({"error": "Choose stage 30, 15, 7, 2 or 0."}, status=400)
        phone = normalize_phone_number(config.test_phone_number, config.default_country_code)
        if not config.is_enabled or not phone or not 8 <= len(phone) <= 15:
            return Response({"error": "Enable WhatsApp and save a valid admin test phone first."}, status=400)
        # Test destination comes exclusively from saved config, including in live mode.
        job = RenewalReminderJob.objects.create(stage=stage, is_test=True, source="test",
               recipient_phone=phone, expiry_date=timezone.localdate() + timedelta(days=stage))
        return Response({"success": True, "job_id": job.pk, "status": "queued",
                         "message": "Admin test reminder queued. Business hours, holidays and safety cap apply."}, status=202)
