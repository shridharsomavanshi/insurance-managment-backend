from config.serializers import SoftDeleteModelSerializer
from rest_framework import serializers
from datetime import date
from .models import WhatsAppConfig, WhatsAppMessageLog, default_renewal_template_names
from .renewals import readiness_issues


class WhatsAppConfigSerializer(SoftDeleteModelSerializer):
    has_access_token = serializers.SerializerMethodField()
    masked_token = serializers.SerializerMethodField()
    renewal_readiness_issues = serializers.SerializerMethodField()

    class Meta:
        model = WhatsAppConfig
        fields = [
            "id",
            "is_enabled",
            "test_mode",
            "test_phone_number",
            "phone_number_id",
            "waba_id",
            "access_token",
            "has_access_token",
            "masked_token",
            "api_version",
            "default_country_code",
            "policy_template_name",
            "policy_template_language",
            "payment_template_name",
            "payment_template_language",
            "webhook_verify_token",
            "auto_send_policy_creation",
            "auto_send_payment_receipt",
            "renewal_enabled", "renewal_send_time", "renewal_skip_sundays",
            "renewal_skip_holidays", "renewal_holidays", "renewal_stages",
            "renewal_daily_cap", "renewal_language", "renewal_template_names",
            "policy_use_header_image", "payment_use_header_image",
            "renewal_readiness_issues",
            "updated_at",
        ]
        extra_kwargs = {
            "access_token": {"write_only": False},
        }

    def get_has_access_token(self, obj) -> bool:
        return bool(obj.access_token and obj.access_token.strip())

    def get_renewal_readiness_issues(self, obj):
        return readiness_issues(obj)

    def validate_renewal_stages(self, value):
        if not isinstance(value, list) or any(type(v) is not int or v not in [30, 15, 7, 2, 0] for v in value):
            raise serializers.ValidationError("Stages must be a list containing only 30, 15, 7, 2, 0.")
        return sorted(set(value), reverse=True)

    def validate_renewal_holidays(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("Use a list of YYYY-MM-DD holiday dates.")
        try:
            return sorted(set(date.fromisoformat(v).isoformat() for v in value))
        except (ValueError, TypeError):
            raise serializers.ValidationError("Use YYYY-MM-DD holiday dates.")

    def validate_renewal_daily_cap(self, value):
        if not 1 <= value <= 1000:
            raise serializers.ValidationError("Daily cap must be between 1 and 1000.")
        return value

    def validate_renewal_template_names(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Use an object mapping renewal stages to template names.")
        defaults = default_renewal_template_names()
        merged = dict(defaults)
        if self.instance and isinstance(self.instance.renewal_template_names, dict):
            for k, v in self.instance.renewal_template_names.items():
                if str(k) in defaults and isinstance(v, str) and v.strip():
                    merged[str(k)] = v.strip()
        for raw_key, raw_name in value.items():
            key = str(raw_key)
            if key not in defaults:
                raise serializers.ValidationError(f"Unsupported renewal stage '{raw_key}'. Allowed: 30, 15, 7, 2, 0.")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise serializers.ValidationError(f"Template name for {key}-day stage cannot be empty.")
            cleaned = raw_name.strip()
            if len(cleaned) > 100:
                raise serializers.ValidationError(f"Template name for {key}-day stage must be 100 characters or fewer.")
            merged[key] = cleaned
        return merged

    def to_representation(self, instance):
        data = super().to_representation(instance)
        defaults = default_renewal_template_names()
        raw = data.get("renewal_template_names")
        merged = dict(defaults)
        if isinstance(raw, dict):
            for k, v in raw.items():
                if str(k) in defaults and isinstance(v, str) and v.strip():
                    merged[str(k)] = v.strip()
        data["renewal_template_names"] = merged
        return data

    def get_masked_token(self, obj) -> str:
        tok = (obj.access_token or "").strip()
        if not tok:
            return ""
        if len(tok) <= 12:
            return "******"
        return f"{tok[:6]}...{tok[-4:]}"

    def update(self, instance, validated_data):
        # If access_token in validated_data is empty string or only stars, do not overwrite existing token
        token = validated_data.get("access_token")
        if token is not None and (token.strip() == "" or "*" in token):
            validated_data.pop("access_token", None)
        return super().update(instance, validated_data)


class WhatsAppMessageLogSerializer(SoftDeleteModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True, default="")
    policy_number = serializers.CharField(source="insurance_record.policy_number", read_only=True, default="")
    vehicle_number = serializers.CharField(source="insurance_record.vehicle.vehicle_number", read_only=True, default="")
    formatted_date = serializers.DateTimeField(source="created_at", format="%Y-%m-%d %H:%M:%S", read_only=True)
    delivery_confirmed = serializers.SerializerMethodField()
    webhook_confirmed = serializers.SerializerMethodField()
    meta_message_status = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()

    class Meta:
        model = WhatsAppMessageLog
        fields = [
            "id",
            "recipient_phone",
            "message_type",
            "template_name",
            "parameters",
            "status",
            "status_label",
            "delivery_confirmed",
            "webhook_confirmed",
            "meta_message_status",
            "wamid",
            "request_payload",
            "response_payload",
            "delivery_events",
            "error_message",
            "is_test",
            "customer",
            "customer_name",
            "insurance_record",
            "policy_number",
            "vehicle_number",
            "payment",
            "formatted_date",
            "created_at",
            "updated_at",
        ]


    def get_delivery_confirmed(self, obj) -> bool:
        if obj.status in ("delivered", "read"):
            return True
        return any(
            isinstance(ev, dict) and ev.get("status") in ("delivered", "read")
            for ev in (obj.delivery_events or [])
        )

    def get_webhook_confirmed(self, obj) -> bool:
        return bool(obj.delivery_events)

    def get_meta_message_status(self, obj) -> str:
        payload = obj.response_payload
        if isinstance(payload, dict):
            messages = payload.get("messages")
            if isinstance(messages, list) and messages and isinstance(messages[0], dict):
                return str(messages[0].get("message_status") or "")
        return ""

    def get_status_label(self, obj) -> str:
        if obj.status == "delivered":
            return "Delivered"
        if obj.status == "read":
            return "Read"
        if obj.status == "failed":
            return "Failed"
        if obj.status == "skipped":
            return "Skipped"
        if obj.status == "queued":
            return "Queued"
        if obj.status == "sent":
            has_webhook_sent = any(
                isinstance(ev, dict) and ev.get("status") == "sent"
                for ev in (obj.delivery_events or [])
            )
            return "Sent (Pending Delivery)" if has_webhook_sent else "Accepted (Unconfirmed)"
        return str(obj.status).title()


class WhatsAppTestMessageSerializer(serializers.Serializer):
    phone_number = serializers.CharField(required=True, max_length=25)
    test_type = serializers.ChoiceField(
        choices=["template_policy", "template_payment", "direct_text"],
        default="direct_text",
    )
    custom_text = serializers.CharField(required=False, allow_blank=True, default="")
