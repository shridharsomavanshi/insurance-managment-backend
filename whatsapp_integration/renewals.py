"""Durable, fail-closed renewal outbox; only the management worker calls Meta."""
from datetime import timedelta
from pathlib import Path
import re
import requests
from django.db import models, transaction
from django.utils import timezone
from insurance.models import InsuranceRecord
from .models import (
    RenewalReminderJob,
    RenewalReminderOptOut,
    WhatsAppConfig,
    WhatsAppMessageLog,
    default_renewal_template_names,
)
from .services import WhatsAppClient, normalize_phone_number, upload_whatsapp_image

STAGES = (30, 15, 7, 2, 0)
RENEWAL_HEADER_DIR = Path(__file__).resolve().parent / "assets" / "renewal_headers"
STAGE_HEADER_IMAGES = {
    30: "Shree-Enterprises_01_30-days.png",
    15: "Shree-Enterprises_02_15-days.png",
    7: "Shree-Enterprises_03_7-days.png",
    2: "Shree-Enterprises_04_2-days.png",
    0: "Shree-Enterprises_05_0-days.png",
}


def readiness_issues(config):
    """Local blockers that prevent automatic renewal dispatch (no Meta calls)."""
    issues = []
    if not config.is_enabled:
        issues.append("WhatsApp sending is disabled.")
    if not config.renewal_enabled:
        issues.append("Automatic renewal reminders are disabled.")
    if not config.access_token or not config.access_token.strip():
        issues.append("Meta access token is missing.")
    if not config.phone_number_id or not config.phone_number_id.strip():
        issues.append("Meta Phone Number ID is missing.")
    if not config.waba_id or not config.waba_id.strip():
        issues.append("Meta WABA ID is missing.")
    if config.test_mode:
        phone = normalize_phone_number(config.test_phone_number, config.default_country_code)
        if not 8 <= len(phone) <= 15:
            issues.append("A valid admin test phone is required in test mode.")
    if not config.renewal_stages:
        issues.append("No renewal reminder stages are selected.")
    return issues


def template_name(stage, config=None):
    if config is not None:
        return config.get_renewal_template_name(stage)
    return default_renewal_template_names().get(str(stage), f"policy_renewal_reminder_{stage}d")


def current_stage(days):
    # Missed Sunday/holiday dispatches catch up within their stage's window.
    return next((s for s in reversed(STAGES) if 0 <= days <= s), None)


def stop_reason(record, today):
    if record.deleted_at or record.customer.deleted_at or record.vehicle.deleted_at:
        return "Policy, customer or vehicle is archived."
    if record.policy_start_date > today:
        return "Policy is scheduled."
    if record.policy_expiry_date < today or not record.is_active:
        return "Policy is expired or inactive."
    if InsuranceRecord.all_objects.filter(previous_policy_id=record.pk).exists():
        return "Policy already has a renewal (including scheduled renewals)."
    if InsuranceRecord.objects.filter(vehicle_id=record.vehicle_id,
                                      policy_expiry_date__gt=record.policy_expiry_date).exclude(pk=record.pk).exists():
        return "A newer policy exists for this vehicle."
    return ""


def business_time(config, now):
    local = timezone.localtime(now)
    clock = local.time().replace(tzinfo=None)
    # Dispatch on the configured local day, at or after the preferred time.
    if clock < config.renewal_send_time:
        return False
    if config.renewal_skip_sundays and local.weekday() == 6:
        return False
    if config.renewal_skip_holidays and local.date().isoformat() in config.renewal_holidays:
        return False
    return True


def enqueue(record, source="manual"):
    today = timezone.localdate()
    reason = stop_reason(record, today)
    stage = current_stage((record.policy_expiry_date - today).days)
    if reason or stage is None:
        raise ValueError(reason or "Policy is outside the 30-day renewal window.")
    if stage not in WhatsAppConfig.get_config().renewal_stages:
        raise ValueError("This reminder stage is disabled.")
    return RenewalReminderJob.all_objects.get_or_create(
        record=record, expiry_date=record.policy_expiry_date, stage=stage,
        defaults={"source": source})


def enqueue_due():
    config = WhatsAppConfig.get_config()
    if not config.is_enabled or not config.renewal_enabled:
        return 0
    today = timezone.localdate()
    count = 0
    records = InsuranceRecord.objects.filter(
        is_active=True, policy_start_date__lte=today,
        policy_expiry_date__range=(today, today + timedelta(days=30))
    ).select_related("customer", "vehicle")
    for record in records.iterator():
        stage = current_stage((record.policy_expiry_date - today).days)
        if stage not in config.renewal_stages or stop_reason(record, today):
            continue
        _, created = enqueue(record, "automatic")
        count += created
    return count


def _template_spec(template_meta):
    components = template_meta.get("components")
    if not components:
        return {"has_image_header": False, "body_count": 5, "quick_reply_count": 3}
    has_image_header = any(c.get("type") == "HEADER" and c.get("format") == "IMAGE" for c in components)
    body_comp = next((c for c in components if c.get("type") == "BODY"), None)
    placeholders = re.findall(r"\{\{(\d+)\}\}", (body_comp or {}).get("text") or "")
    body_count = max((int(n) for n in placeholders), default=0)
    buttons_comp = next((c for c in components if c.get("type") == "BUTTONS"), None)
    quick_reply_count = sum(1 for b in (buttons_comp or {}).get("buttons", []) if b.get("type") == "QUICK_REPLY")
    return {
        "has_image_header": has_image_header,
        "body_count": body_count,
        "quick_reply_count": quick_reply_count,
    }


def upload_stage_header_media(config, stage):
    filename = STAGE_HEADER_IMAGES.get(stage)
    if not filename:
        raise ValueError(f"No renewal header image configured for stage {stage}.")
    return upload_whatsapp_image(
        config,
        RENEWAL_HEADER_DIR / filename,
        cache_key_suffix=str(stage),
        post_fn=requests.post,
    )


def make_payload(config, job, record, phone, template_spec=None, header_media_id=None):
    spec = template_spec or {"has_image_header": False, "body_count": 5, "quick_reply_count": 3}
    customer_name = (record.customer.name or "Customer") if record else "Test Customer"
    vehicle_num = record.vehicle.vehicle_number if record else "MH12AB1234"
    policy_num = record.policy_number if record else "POL-TEST-001"
    expiry_date = record.policy_expiry_date.isoformat() if record else job.expiry_date.isoformat()
    company_name = record.insurance_company.name if record else "Test General Insurance"

    if spec["body_count"] == 4:
        params = [customer_name, vehicle_num, company_name, expiry_date]
    elif spec["body_count"] == 0:
        params = []
    else:
        params = [customer_name, vehicle_num, policy_num, expiry_date, company_name]

    components = []
    if spec["has_image_header"]:
        if not header_media_id:
            raise ValueError("Header image media ID is required for IMAGE template.")
        components.append({
            "type": "header",
            "parameters": [{"type": "image", "image": {"id": header_media_id}}],
        })
    if params:
        components.append({"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in params]})
    if spec["quick_reply_count"] > 0:
        actions = ("renew", "quote", "contact")[:spec["quick_reply_count"]]
        components.extend(
            {
                "type": "button",
                "sub_type": "quick_reply",
                "index": str(i),
                "parameters": [{"type": "payload", "payload": f"renewal:{job.pk}:{action}"}],
            }
            for i, action in enumerate(actions)
        )

    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone,
        "type": "template",
        "template": {
            "name": template_name(job.stage, config),
            "language": {"code": config.renewal_language},
            "components": components,
        },
    }


def skip(job, reason, config=None):
    job.status, job.reason = "skipped", reason
    job.log = WhatsAppMessageLog.objects.create(
        insurance_record=job.record, recipient_phone=job.recipient_phone,
        message_type="RENEWAL_REMINDER", template_name=template_name(job.stage, config),
        status="skipped", error_message=reason, is_test=job.is_test)
    job.save()


def claim_one():
    config_id = WhatsAppConfig.get_config().pk
    with transaction.atomic():
        # An actual write also serializes SQLite workers (select_for_update alone does not).
        models.QuerySet(model=WhatsAppConfig).filter(pk=config_id).update(updated_at=timezone.now())
        config = WhatsAppConfig.objects.select_for_update().get(pk=config_id)
        now = timezone.now()
        if not config.is_enabled or not business_time(config, now):
            return None
        if config.renewal_last_attempt_at and (now - config.renewal_last_attempt_at).total_seconds() < 4:
            return None  # global ceiling: 15 messages/minute, including overlapping workers
        today = timezone.localdate(now)
        attempts = RenewalReminderJob.all_objects.filter(attempted_at__date=today)
        if attempts.count() >= config.renewal_daily_cap:
            return None
        jobs = RenewalReminderJob.objects.filter(status="queued").select_for_update().order_by("expiry_date", "stage", "id")
        for job in jobs:
            if job.is_test and timezone.localtime(job.created_at).date() != today:
                skip(job, "Test reminder expired; queue a new test.", config=config)
                continue
            if not job.is_test and job.source == "automatic" and not config.renewal_enabled:
                continue
            if not job.is_test and job.stage not in config.renewal_stages:
                skip(job, "Reminder stage disabled.", config=config)
                continue
            record = (InsuranceRecord.all_objects.select_related("customer", "vehicle", "insurance_company")
                      .filter(pk=job.record_id).first())
            if not job.is_test:
                reason = stop_reason(record, today) if record else "Policy no longer exists."
                if not reason and (record.policy_expiry_date != job.expiry_date or
                                   current_stage((job.expiry_date - today).days) != job.stage):
                    reason = "Reminder stage or expiry date is stale."
                if reason:
                    skip(job, reason, config=config)
                    continue
            original_phone = normalize_phone_number(
                (record.customer.phone or record.alternative_mobile_number) if record else config.test_phone_number,
                config.default_country_code)
            phone = normalize_phone_number(config.test_phone_number, config.default_country_code) if (job.is_test or config.test_mode) else original_phone
            job.recipient_phone = phone
            if not job.is_test and RenewalReminderOptOut.objects.filter(recipient_phone=original_phone).exists():
                skip(job, "Customer opted out of renewal reminders.", config=config)
                continue
            if not phone or not 8 <= len(phone) <= 15:
                skip(job, "Valid recipient/admin test phone is required; no customer fallback.", config=config)
                continue
            if attempts.filter(recipient_phone=phone).exists():
                continue  # one dispatch attempt per destination per local day
            if not config.access_token or not config.phone_number_id or not config.waba_id:
                skip(job, "Meta token, Phone Number ID and WABA ID are required.", config=config)
                continue
            payload = make_payload(config, job, record, phone)
            body_comp = next((c for c in payload["template"]["components"] if c.get("type") == "body"), {})
            job.log = WhatsAppMessageLog.objects.create(
                insurance_record=record, customer=record.customer if record else None,
                recipient_phone=phone, message_type="RENEWAL_REMINDER", template_name=template_name(job.stage, config),
                parameters={"body": [p["text"] for p in body_comp.get("parameters", [])],
                            "stage": job.stage, "original_recipient": original_phone},
                request_payload=payload, is_test=job.is_test or config.test_mode)
            job.status, job.attempted_at = "attempting", now
            job.save()
            config.renewal_last_attempt_at = now
            config.save(update_fields=["renewal_last_attempt_at"])
            return job.pk
    return None


def dispatch_one():
    job_id = claim_one()
    if job_id is None:
        return False
    job = RenewalReminderJob.objects.select_related("log").get(pk=job_id)
    config = WhatsAppConfig.get_config()
    resolved_template = template_name(job.stage, config)
    approved_config = (config.renewal_language, resolved_template, config.waba_id, config.phone_number_id, config.access_token, config.api_version)
    log = job.log
    try:
        headers = {"Authorization": f"Bearer {config.access_token.strip()}"}
        # Never assume that a local template name implies Meta approval.
        endpoint = WhatsAppClient.get_api_endpoint(config)
        version = endpoint.split("/")[3]
        response = requests.get(f"https://graph.facebook.com/{version}/{config.waba_id}/message_templates",
                                params={"name": resolved_template, "fields": "name,status,language,components"},
                                headers=headers, timeout=12)
        response.raise_for_status()
        matched_template = next(
            (t for t in response.json().get("data", [])
             if t.get("name") == resolved_template and t.get("status") == "APPROVED" and
             t.get("language") == config.renewal_language),
            None,
        )
        if not matched_template:
            raise ValueError("Meta template is not approved for the configured language.")
        spec = _template_spec(matched_template)
        header_media_id = upload_stage_header_media(config, job.stage) if spec["has_image_header"] else None
        with transaction.atomic():
            models.QuerySet(model=WhatsAppConfig).filter(pk=config.pk).update(updated_at=timezone.now())
            config = WhatsAppConfig.objects.select_for_update().get(pk=config.pk)
            record = (InsuranceRecord.all_objects.select_for_update().select_related("customer", "vehicle", "insurance_company")
                      .filter(pk=job.record_id).first())
            reason = ""
            if approved_config != (config.renewal_language, template_name(job.stage, config), config.waba_id, config.phone_number_id, config.access_token, config.api_version):
                reason = "Meta credentials, template name or template language changed during approval check."
            elif not config.is_enabled or not business_time(config, timezone.now()):
                reason = "Sending disabled or business window has closed."
            elif not job.is_test:
                reason = stop_reason(record, timezone.localdate()) if record else "Policy no longer exists."
                if not reason and (record.policy_expiry_date != job.expiry_date or
                    current_stage((job.expiry_date - timezone.localdate()).days) != job.stage):
                    reason = "Reminder stage or expiry date changed."
                if job.stage not in config.renewal_stages or (job.source == "automatic" and not config.renewal_enabled):
                    reason = "Reminder automation/stage disabled."
            if (config.test_mode or job.is_test) and log.recipient_phone != normalize_phone_number(config.test_phone_number, config.default_country_code):
                reason = "Admin test destination changed; queue a new test."
            elif not config.test_mode and not job.is_test and record and log.recipient_phone != normalize_phone_number(
                    record.customer.phone or record.alternative_mobile_number, config.default_country_code):
                reason = "Customer destination changed during approval check."
            if not job.is_test and record and RenewalReminderOptOut.objects.filter(recipient_phone=normalize_phone_number(
                    record.customer.phone or record.alternative_mobile_number, config.default_country_code)).exists():
                reason = "Customer opted out of renewal reminders."
            if reason:
                log.status, log.error_message = "skipped", reason
                job.status, job.reason = "skipped", reason
            else:
                # Rebuild parameters from current policy immediately before the request.
                log.request_payload = make_payload(
                    config, job, record, log.recipient_phone,
                    template_spec=spec, header_media_id=header_media_id,
                )
                log.template_name = log.request_payload["template"]["name"]
                body_comp = next((c for c in log.request_payload["template"]["components"] if c.get("type") == "body"), {})
                log.parameters["body"] = [p["text"] for p in body_comp.get("parameters", [])]
                response = requests.post(WhatsAppClient.get_api_endpoint(config), json=log.request_payload,
                                         headers={"Authorization": f"Bearer {config.access_token.strip()}"}, timeout=12)
                try:
                    log.response_payload = response.json()
                except ValueError:
                    log.response_payload = {"raw_text": response.text}
                messages = log.response_payload.get("messages", [])
                if response.status_code in (200, 201) and messages and messages[0].get("id"):
                    log.wamid, log.status = messages[0]["id"], "sent"
                    job.status = "sent"
                else:
                    log.status, job.status = "failed", "failed"
                    log.error_message = f"Meta HTTP {response.status_code}: {log.response_payload}"
            log.save()
            job.save()
    except (requests.RequestException, ValueError) as exc:
        log.status, log.error_message = "failed", str(exc)
        log.save()
        job.status, job.reason = "failed", str(exc)
        job.save()
    return True
