from decimal import Decimal
import logging
from django.db import transaction
from django.db.models import (
    Case,
    CharField,
    Count,
    DecimalField,
    F,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from insurance.models import InsuranceRecord
from .models import Payment
from .serializers import (
    LedgerRecordSerializer,
    LedgerSummarySerializer,
    PaymentSerializer,
)

logger = logging.getLogger(__name__)


class PaymentViewSet(viewsets.ModelViewSet):
    """
    Payment Transactions API:
    - GET    /api/payments/?insurance_record_id=<id> -> List payments for a record
    - POST   /api/payments/                         -> Create a payment
    - GET    /api/payments/<id>/                    -> Retrieve payment
    - PUT    /api/payments/<id>/                    -> Update payment
    - PATCH  /api/payments/<id>/                    -> Partial update payment
    - DELETE /api/payments/<id>/                    -> Delete payment
    - GET    /api/payments/history/?insurance_record_id=<id> -> Detailed payment history & summary
    """
    permission_classes = [IsAuthenticated]
    serializer_class = PaymentSerializer

    def get_queryset(self):
        # Requirement: Payment history must always be fetched using insurance_record_id, never customer phone/customer_id.
        params = self.request.query_params
        customer_phone = params.get("customer_phone") or params.get("phone")
        customer_id = params.get("customer_id") or params.get("customer")

        record_id = (
            params.get("insurance_record_id")
            or params.get("insurance_record")
            or params.get("record_id")
            or params.get("record")
        )

        if customer_phone or customer_id:
            if not record_id:
                raise ValidationError(
                    {"insurance_record_id": "Payment history must always be fetched using insurance_record_id, never customer phone/customer_id."}
                )

        queryset = Payment.objects.select_related("insurance_record").all()
        if record_id:
            queryset = queryset.filter(insurance_record_id=record_id)
        return queryset.order_by("-payment_date", "-created_at")

    def create(self, request, *args, **kwargs):
        record_id = (
            request.data.get("insurance_record_id")
            or request.data.get("insurance_record")
            or request.data.get("record_id")
            or request.data.get("record")
        )
        if not record_id:
            raise ValidationError({"insurance_record_id": "insurance_record_id is required."})

        record = get_object_or_404(InsuranceRecord, pk=record_id)
        data = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)
        data["insurance_record_id"] = record.id

        # Handle discount when recording payment
        raw_discount = request.data.get("discount")
        discount_amount = Decimal("0.00")
        if raw_discount is not None and str(raw_discount).strip() != "":
            try:
                discount_amount = Decimal(str(raw_discount).strip())
                if discount_amount < Decimal("0.00"):
                    raise ValidationError({"discount": "Discount cannot be negative."})
            except (ValueError, TypeError):
                discount_amount = Decimal("0.00")

        data["discount"] = discount_amount

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        pay_amount = serializer.validated_data.get("amount", Decimal("0.00"))

        total_prem = record.total_premium or Decimal("0.00")
        current_paid = record.total_paid
        current_discount = record.discount or Decimal("0.00")
        remaining_balance = max(Decimal("0.00"), total_prem - current_discount - current_paid)

        if (pay_amount + discount_amount) > remaining_balance:
            raise ValidationError({
                "amount": f"Total payment (₹{pay_amount:.2f}) plus discount (₹{discount_amount:.2f}) cannot exceed remaining balance (₹{remaining_balance:.2f})."
            })

        payment_instance = serializer.save(insurance_record=record, discount=discount_amount)

        if discount_amount > Decimal("0.00"):
            record.discount = current_discount + discount_amount
            record.save(update_fields=["discount", "updated_at"])

        record.refresh_from_db()

        # Auto WhatsApp Payment Receipt Trigger
        try:
            from whatsapp_integration.models import WhatsAppConfig
            from whatsapp_integration.services import WhatsAppClient

            wa_cfg = WhatsAppConfig.get_config()
            if wa_cfg.is_enabled and wa_cfg.auto_send_payment_receipt:
                if payment_instance:
                    WhatsAppClient.send_payment_received_notification(payment_instance, async_send=True)
        except Exception:
            logger.exception("Failed to queue auto WhatsApp payment receipt for payment_id=%s", getattr(payment_instance, "pk", None))

        return Response(
            {
                "message": "Payment recorded successfully.",
                "data": serializer.data,
                "total_paid": f"{record.total_paid:.2f}",
                "discount": f"{record.discount:.2f}",
                "outstanding": f"{record.outstanding:.2f}",
                "payment_status": record.payment_status,
                "status": record.payment_status,
            },
            status=status.HTTP_201_CREATED,
        )

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        record = InsuranceRecord.objects.select_for_update().get(pk=instance.insurance_record_id)
        payment = Payment.objects.select_for_update().get(pk=instance.pk)
        old_discount = payment.discount or Decimal("0.00")

        serializer = self.get_serializer(payment, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)

        new_record = serializer.validated_data.get("insurance_record")
        if new_record is not None and new_record.pk != record.pk:
            raise ValidationError(
                {"insurance_record_id": "A payment cannot be moved to a different policy."}
            )

        new_amount = serializer.validated_data.get("amount", payment.amount or Decimal("0.00"))
        new_discount = serializer.validated_data.get("discount", old_discount)

        total_prem = record.total_premium or Decimal("0.00")
        other_totals = (
            Payment.objects.filter(
                insurance_record_id=record.pk,
                deleted_at__isnull=True,
            )
            .exclude(pk=payment.pk)
            .aggregate(
                paid=Coalesce(Sum("amount"), Decimal("0.00")),
                discount=Coalesce(Sum("discount"), Decimal("0.00")),
            )
        )
        other_paid = other_totals["paid"]
        other_discount = other_totals["discount"]
        remaining = max(Decimal("0.00"), total_prem - other_paid - other_discount)

        if (new_amount + new_discount) > remaining:
            raise ValidationError({
                "amount": (
                    f"Payment amount (₹{new_amount:.2f}) plus discount (₹{new_discount:.2f}) "
                    f"cannot exceed remaining balance (₹{remaining:.2f})."
                )
            })

        discount_delta = new_discount - old_discount
        updated_payment = serializer.save(insurance_record=record)

        if discount_delta != Decimal("0.00"):
            new_record_discount = max(
                Decimal("0.00"), (record.discount or Decimal("0.00")) + discount_delta
            )
            live_payment_discount = other_discount + new_discount
            if new_record_discount < live_payment_discount:
                new_record_discount = live_payment_discount
            record.discount = new_record_discount
            record.save(update_fields=["discount", "updated_at"])

        record = InsuranceRecord.objects.prefetch_related("payments").get(pk=record.pk)

        return Response(
            {
                "message": "Payment updated successfully.",
                "data": self.get_serializer(updated_payment).data,
                "total_paid": f"{record.total_paid:.2f}",
                "discount": f"{record.discount:.2f}",
                "net_premium": f"{record.net_premium:.2f}",
                "outstanding": f"{record.outstanding:.2f}",
                "payment_status": record.payment_status,
                "status": record.payment_status,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["get"], url_path="history")
    def history(self, request):
        """
        GET /api/payments/history/?insurance_record_id=<id>
        """
        record_id = (
            request.query_params.get("insurance_record_id")
            or request.query_params.get("insurance_record")
            or request.query_params.get("record_id")
            or request.query_params.get("record")
        )
        if not record_id:
            raise ValidationError(
                {"insurance_record_id": "insurance_record_id is required to fetch payment history."}
            )

        record = get_object_or_404(InsuranceRecord, pk=record_id)
        payments = record.payments.all().order_by("-payment_date", "-created_at")
        serializer = self.get_serializer(payments, many=True)

        return Response(
            {
                "insurance_record_id": record.id,
                "total_premium": f"{record.total_premium:.2f}",
                "discount": f"{record.discount:.2f}",
                "net_premium": f"{record.net_premium:.2f}",
                "total_paid": f"{record.total_paid:.2f}",
                "outstanding": f"{record.outstanding:.2f}",
                "status": record.payment_status,
                "payment_status": record.payment_status,
                "payments": serializer.data,
                "transactions": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class LedgerPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 100

    def paginate_queryset(self, queryset, request, view=None):
        paginate_param = request.query_params.get("paginate", "").lower()
        page_size_param = request.query_params.get("page_size", "").lower()
        if paginate_param in ["false", "0", "no"] or page_size_param in ["all", "none"]:
            return None
        return super().paginate_queryset(queryset, request, view=view)



class LedgerViewSet(viewsets.ReadOnlyModelViewSet):
    """
    High-Performance Outstanding & Ledger API:
    - GET /api/payments/ledger/         -> Paginated records + Top 4 KPI summary cards in a single fast SQL trip
    - GET /api/payments/ledger/summary/ -> Just the KPI summary metrics
    - GET /api/payments/ledger/<id>/    -> Record details with payments transaction history
    """
    permission_classes = [IsAuthenticated]
    serializer_class = LedgerRecordSerializer
    pagination_class = LedgerPagination

    def get_annotated_queryset(self):
        return (
            InsuranceRecord.objects.select_related(
                "customer", "vehicle", "insurance_company"
            )
            .annotate(
                annotated_paid=Coalesce(
                    Sum("payments__amount", filter=Q(payments__deleted_at__isnull=True)),
                    Decimal("0.00"),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                )
            )
            .annotate(
                annotated_outstanding=Coalesce(
                    Case(
                        When(
                            annotated_paid__gte=F("total_premium") - F("discount"),
                            then=Value(Decimal("0.00")),
                        ),
                        default=F("total_premium") - F("discount") - F("annotated_paid"),
                        output_field=DecimalField(max_digits=12, decimal_places=2),
                    ),
                    Decimal("0.00"),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                )
            )
            .annotate(
                annotated_status=Case(
                    When(annotated_paid__gte=F("total_premium") - F("discount"), then=Value("Paid")),
                    When(annotated_paid__lte=Decimal("0.00"), then=Value("Outstanding")),
                    default=Value("Partial"),
                    output_field=CharField(),
                )
            )
        )

    def apply_filters(self, queryset, params, include_status_filter=True):
        # 1. Search filter
        search = params.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(customer__name__icontains=search)
                | Q(customer__phone__icontains=search)
                | Q(vehicle__vehicle_number__icontains=search)
                | Q(policy_number__icontains=search)
                | Q(insurance_company__name__icontains=search)
            )

        # 2. Insurance company filter
        company_id = (
            params.get("insurance_company_id")
            or params.get("company_id")
            or params.get("company")
        )
        if company_id and str(company_id).lower() not in ["all", "all companies", ""]:
            try:
                queryset = queryset.filter(insurance_company_id=int(company_id))
            except (ValueError, TypeError):
                queryset = queryset.filter(insurance_company__name__icontains=str(company_id).strip())

        # 3. Date range filters. Keep entry-date parameters for existing API callers.
        policy_start_from = params.get("policy_start_date_from")
        if policy_start_from:
            queryset = queryset.filter(policy_start_date__gte=policy_start_from)

        policy_start_to = params.get("policy_start_date_to")
        if policy_start_to:
            queryset = queryset.filter(policy_start_date__lte=policy_start_to)

        date_from = params.get("date_from") or params.get("entry_date_from") or params.get("start_date")
        if date_from:
            queryset = queryset.filter(entry_date__gte=date_from)

        date_to = params.get("date_to") or params.get("entry_date_to") or params.get("end_date")
        if date_to:
            queryset = queryset.filter(entry_date__lte=date_to)

        # 4. Payment status filter
        if include_status_filter:
            payment_status = params.get("payment_status", "outstanding_partial").strip().lower()
            if payment_status in ["outstanding_partial", "outstanding & partial", "pending"]:
                queryset = queryset.filter(annotated_outstanding__gt=0)
            elif payment_status in ["outstanding", "unpaid"]:
                queryset = queryset.filter(annotated_paid__lte=0, annotated_outstanding__gt=0)
            elif payment_status == "partial":
                queryset = queryset.filter(annotated_paid__gt=0, annotated_paid__lt=F("total_premium") - F("discount"))
            elif payment_status == "paid":
                queryset = queryset.filter(annotated_paid__gte=F("total_premium") - F("discount"))
            elif payment_status in ["all", "all statuses"]:
                pass

        return queryset

    def compute_summary(self, queryset):
        aggr = queryset.aggregate(
            total_premium=Coalesce(Sum("total_premium"), Decimal("0.00"), output_field=DecimalField()),
            total_discount=Coalesce(Sum("discount"), Decimal("0.00"), output_field=DecimalField()),
            total_received=Coalesce(Sum("annotated_paid"), Decimal("0.00"), output_field=DecimalField()),
            total_outstanding=Coalesce(Sum("annotated_outstanding"), Decimal("0.00"), output_field=DecimalField()),
            total_customers_pending=Count(
                "customer_id",
                filter=Q(annotated_outstanding__gt=0),
                distinct=True,
            ),
        )
        return {
            "total_premium": float(aggr["total_premium"]),
            "total_discount": float(aggr["total_discount"]),
            "total_received": float(aggr["total_received"]),
            "total_outstanding": float(aggr["total_outstanding"]),
            "total_customers_pending": aggr["total_customers_pending"],
        }

    def get_queryset(self):
        qs = self.get_annotated_queryset()
        qs = self.apply_filters(qs, self.request.query_params, include_status_filter=True)

        ordering = self.request.query_params.get("ordering", "-entry_date")
        valid_orderings = [
            "entry_date", "-entry_date",
            "total_premium", "-total_premium",
            "annotated_paid", "-annotated_paid",
            "annotated_outstanding", "-annotated_outstanding",
            "created_at", "-created_at",
        ]
        if ordering in valid_orderings:
            qs = qs.order_by(ordering, "-id")
        else:
            qs = qs.order_by("-entry_date", "-id")

        return qs

    def list(self, request, *args, **kwargs):
        # 1. Base annotated queryset
        base_qs = self.get_annotated_queryset()

        # 2. Scoped queryset for summary
        summary_scope = request.query_params.get("summary_scope", "scope").lower()
        if summary_scope == "table":
            summary_qs = self.apply_filters(base_qs, request.query_params, include_status_filter=True)
        else:
            summary_qs = self.apply_filters(base_qs, request.query_params, include_status_filter=False)

        summary_data = self.compute_summary(summary_qs)

        # 3. Filtered queryset for table listing
        queryset = self.filter_queryset(self.get_queryset())

        # 4. Paginate
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            paginator = self.paginator
            return Response({
                "summary": summary_data,
                "count": paginator.page.paginator.count,
                "page": paginator.page.number,
                "page_size": paginator.get_page_size(request),
                "total_pages": paginator.page.paginator.num_pages,
                "results": serializer.data,
            })

        serializer = self.get_serializer(queryset, many=True)
        return Response({
            "summary": summary_data,
            "count": queryset.count(),
            "results": serializer.data,
        })

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        base_qs = self.get_annotated_queryset()
        summary_qs = self.apply_filters(base_qs, request.query_params, include_status_filter=False)
        data = self.compute_summary(summary_qs)
        return Response(data, status=status.HTTP_200_OK)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_annotated_queryset().filter(pk=kwargs.get("pk")).first()
        if not instance:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.get_serializer(instance)
        payments = instance.payments.all().order_by("-payment_date", "-created_at")
        payments_data = PaymentSerializer(payments, many=True).data
        res = dict(serializer.data)
        res["payments"] = payments_data
        res["transactions"] = payments_data
        return Response(res, status=status.HTTP_200_OK)

