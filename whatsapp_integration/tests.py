from unittest.mock import MagicMock, patch
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from customers.models import Customer
from insurance.models import InsuranceCompany, InsuranceRecord
from payments.models import Payment
from vehicles.models import Vehicle
from .models import WhatsAppConfig, WhatsAppMessageLog
from .services import WhatsAppClient, normalize_phone_number

User = get_user_model()


class WhatsAppIntegrationTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testadmin", password="password123")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.config = WhatsAppConfig.objects.create(
            is_enabled=True,
            test_mode=True,
            test_phone_number="919999988888",
            phone_number_id="123456789012345",
            waba_id="987654321098765",
            access_token="EAABtesttoken123456",
            api_version="v21.0",
            default_country_code="91",
            policy_template_name="insurance_policy_issued",
            payment_template_name="payment_receipt_collected",
            webhook_verify_token="test_secret_token_123",
        )

        self.customer = Customer.objects.create(
            name="Ramesh Kumar",
            phone="9876543210",
        )
        self.vehicle = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12AB1234",
            vehicle_type="Car",
        )
        self.company = InsuranceCompany.objects.create(name="HDFC ERGO")
        import datetime
        self.record = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle,
            insurance_company=self.company,
            policy_number="POL-100200",
            policy_start_date=datetime.date(2026, 1, 1),
            policy_expiry_date=datetime.date(2026, 12, 31),
            total_premium=Decimal("12500.00"),
        )
        self.payment = Payment.objects.create(
            insurance_record=self.record,
            amount=Decimal("5000.00"),
            payment_method="UPI",
            payment_date=datetime.date(2026, 1, 5),
        )

    def test_phone_number_normalization(self):
        self.assertEqual(normalize_phone_number("9876543210"), "919876543210")
        self.assertEqual(normalize_phone_number("+91 98765 43210"), "919876543210")
        self.assertEqual(normalize_phone_number("098765-43210"), "919876543210")
        self.assertEqual(normalize_phone_number("919876543210"), "919876543210")
        self.assertEqual(normalize_phone_number(""), "")

    @patch("whatsapp_integration.services.requests.post")
    def test_send_template_message_in_test_mode(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "messaging_product": "whatsapp",
            "messages": [{"id": "wamid.HBgLM...test"}]
        }
        mock_post.return_value = mock_response

        # Call with customer's phone
        log = WhatsAppClient.send_template_message(
            to_phone=self.customer.phone,
            template_name="insurance_policy_issued",
            body_parameters=["Ramesh", "MH12AB1234"],
            context_data={"customer": self.customer, "insurance_record": self.record},
        )

        self.assertIsNotNone(log)
        # Because test_mode=True and test_phone_number="919999988888", recipient must be redirected
        self.assertEqual(log.recipient_phone, "919999988888")
        self.assertTrue(log.is_test)
        self.assertEqual(log.status, "sent")
        self.assertEqual(log.wamid, "wamid.HBgLM...test")

    def test_webhook_get_verification(self):
        # Verification success
        response = self.client.get(
            "/api/whatsapp/webhook/",
            {
                "hub.mode": "subscribe",
                "hub.verify_token": "test_secret_token_123",
                "hub.challenge": "challenge_token_response_xyz",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode("utf-8"), "challenge_token_response_xyz")

        # Verification failure
        bad_response = self.client.get(
            "/api/whatsapp/webhook/",
            {
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong_token",
                "hub.challenge": "challenge_token_response_xyz",
            },
        )
        self.assertEqual(bad_response.status_code, 403)

    def test_webhook_post_status_update(self):
        log = WhatsAppMessageLog.objects.create(
            recipient_phone="919876543210",
            status="sent",
            wamid="wamid.test_delivery_id_123",
        )

        webhook_payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "statuses": [
                                    {
                                        "id": "wamid.test_delivery_id_123",
                                        "status": "delivered",
                                        "timestamp": "1710000000",
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }

        response = self.client.post(
            "/api/whatsapp/webhook/",
            webhook_payload,
            format="json",
        )
        self.assertEqual(response.status_code, 200)

        log.refresh_from_db()
        self.assertEqual(log.status, "delivered")

    def test_config_api_endpoints(self):
        get_res = self.client.get("/api/whatsapp/config/")
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertTrue(get_res.data["test_mode"])
        self.assertEqual(get_res.data["test_phone_number"], "919999988888")

        put_res = self.client.put(
            "/api/whatsapp/config/",
            {"test_phone_number": "919888877777", "auto_send_policy_creation": False},
            format="json",
        )
        self.assertEqual(put_res.status_code, status.HTTP_200_OK)
        self.assertEqual(put_res.data["data"]["test_phone_number"], "919888877777")
        self.assertFalse(put_res.data["data"]["auto_send_policy_creation"])

    def test_webhook_without_trailing_slash_handles_get_and_post_directly(self):
        get_res = self.client.get(
            "/api/whatsapp/webhook",
            {
                "hub.mode": "subscribe",
                "hub.verify_token": "test_secret_token_123",
                "hub.challenge": "noslash_challenge",
            },
        )
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.content.decode("utf-8"), "noslash_challenge")

        log = WhatsAppMessageLog.objects.create(
            recipient_phone="919876543210",
            status="sent",
            wamid="wamid.no_slash_test",
        )
        post_res = self.client.post(
            "/api/whatsapp/webhook",
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "statuses": [
                                        {
                                            "id": "wamid.no_slash_test",
                                            "status": "delivered",
                                            "timestamp": "1710000010",
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(post_res.status_code, 200)
        log.refresh_from_db()
        self.assertEqual(log.status, "delivered")

    def test_webhook_failed_status_extracts_meta_error_code_and_is_idempotent(self):
        log = WhatsAppMessageLog.objects.create(
            recipient_phone="919876543210",
            status="sent",
            wamid="wamid.fail_131049",
        )
        payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "statuses": [
                                    {
                                        "id": "wamid.fail_131049",
                                        "status": "failed",
                                        "timestamp": "1710000020",
                                        "errors": [
                                            {
                                                "code": 131049,
                                                "title": "This message was not delivered to maintain healthy ecosystem engagement.",
                                                "error_data": {"details": "Per-user marketing limit reached"},
                                            }
                                        ],
                                    },
                                    {
                                        "id": "wamid.unknown_id",
                                        "status": "failed",
                                        "timestamp": "1710000021",
                                    },
                                ]
                            }
                        }
                    ]
                }
            ]
        }

        res1 = self.client.post("/api/whatsapp/webhook", payload, format="json")
        res2 = self.client.post("/api/whatsapp/webhook", payload, format="json")
        # Out-of-order stale 'sent' after 'failed' must not regress status
        res3 = self.client.post(
            "/api/whatsapp/webhook",
            {"entry": [{"changes": [{"value": {"statuses": [{"id": "wamid.fail_131049", "status": "sent", "timestamp": "1710000019"}]}}]}]},
            format="json",
        )
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res3.status_code, 200)

        log.refresh_from_db()
        self.assertEqual(log.status, "failed")
        self.assertIn("[131049]", log.error_message)
        self.assertIn("Per-user marketing limit reached", log.error_message)
        self.assertEqual(len(log.delivery_events), 2)

    @patch("whatsapp_integration.services.requests.post")
    def test_parameter_sanitization_deduplication_and_serializer_labels(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "messaging_product": "whatsapp",
            "messages": [{"id": "wamid.dedupe_1", "message_status": "accepted"}],
        }
        mock_post.return_value = mock_response

        log1 = WhatsAppClient.send_template_message(
            to_phone=self.customer.phone,
            template_name="insurance_policy_issued",
            body_parameters=["Ramesh\nKumar\t", "   ", "POL-100200"],
            context_data={"customer": self.customer, "insurance_record": self.record},
            message_type="POLICY_ISSUED",
        )
        log2 = WhatsAppClient.send_template_message(
            to_phone=self.customer.phone,
            template_name="insurance_policy_issued",
            body_parameters=["Ramesh Kumar", "", "POL-100200"],
            context_data={"customer": self.customer, "insurance_record": self.record},
            message_type="POLICY_ISSUED",
        )
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(log1.pk, log2.pk)
        self.assertEqual(log1.parameters["body"], ["Ramesh Kumar", "N/A", "POL-100200"])

        logs_res = self.client.get("/api/whatsapp/logs/")
        self.assertEqual(logs_res.status_code, 200)
        item = logs_res.data["results"][0]
        self.assertEqual(item["status"], "sent")
        self.assertEqual(item["status_label"], "Accepted (Unconfirmed)")
        self.assertFalse(item["delivery_confirmed"])
        self.assertFalse(item["webhook_confirmed"])
        self.assertEqual(item["meta_message_status"], "accepted")

        self.client.post(
            "/api/whatsapp/webhook",
            {"entry": [{"changes": [{"value": {"statuses": [{"id": "wamid.dedupe_1", "status": "delivered", "timestamp": "1710000030"}]}}]}]},
            format="json",
        )
        logs_res_after = self.client.get("/api/whatsapp/logs/")
        item_after = logs_res_after.data["results"][0]
        self.assertEqual(item_after["status_label"], "Delivered")
        self.assertTrue(item_after["delivery_confirmed"])
        self.assertTrue(item_after["webhook_confirmed"])

    @patch("whatsapp_integration.services.requests.post")
    def test_send_policy_and_resend_use_configured_language_and_honest_message(self, mock_post):
        self.config.policy_template_language = "en_US"
        self.config.save()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "messaging_product": "whatsapp",
            "messages": [{"id": "wamid.lang_test", "message_status": "accepted"}],
        }
        mock_post.return_value = mock_response

        send_res = self.client.post(f"/api/whatsapp/records/{self.record.pk}/send/")
        self.assertEqual(send_res.status_code, 200)
        self.assertIn("Delivery is unconfirmed", send_res.data["message"])
        self.assertEqual(
            mock_post.call_args.kwargs["json"]["template"]["language"]["code"],
            "en_US",
        )

        # Mark original log as failed so resend is a fresh attempt outside dedupe
        WhatsAppMessageLog.objects.filter(pk=send_res.data["log"]["id"]).update(status="failed")
        resend_res = self.client.post(f"/api/whatsapp/logs/{send_res.data['log']['id']}/resend/")
        self.assertEqual(resend_res.status_code, 200)
        self.assertIn("Delivery is unconfirmed", resend_res.data["message"])
        self.assertEqual(
            mock_post.call_args.kwargs["json"]["template"]["language"]["code"],
            "en_US",
        )

    @patch("whatsapp_integration.services.requests.post")
    def test_payment_v2_header_image_amount_formatting_and_resend(self, mock_post):
        from pathlib import Path
        import tempfile

        self.config.payment_template_name = "payment_received_v2"
        self.config.payment_use_header_image = True
        self.config.policy_template_name = "policy_issued_v2"
        self.config.policy_use_header_image = False
        self.config.save()

        media_resp = MagicMock()
        media_resp.status_code = 200
        media_resp.json.return_value = {"id": "media.general.999"}

        send_resp = MagicMock()
        send_resp.status_code = 200
        send_resp.json.return_value = {
            "messaging_product": "whatsapp",
            "messages": [{"id": "wamid.pay_v2", "message_status": "accepted"}],
        }

        resend_resp = MagicMock()
        resend_resp.status_code = 200
        resend_resp.json.return_value = {
            "messaging_product": "whatsapp",
            "messages": [{"id": "wamid.pay_v2_resend", "message_status": "accepted"}],
        }
        mock_post.side_effect = [media_resp, send_resp, resend_resp]

        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "Shree-Enterprises_General-Template.png"
            img_path.write_bytes(b"fake-general-png")
            with patch("whatsapp_integration.services.GENERAL_HEADER_IMAGE_PATH", img_path), \
                 patch("whatsapp_integration.views.GENERAL_HEADER_IMAGE_PATH", img_path):
                pay_res = self.client.post(f"/api/whatsapp/payments/{self.payment.pk}/send/")
                self.assertEqual(pay_res.status_code, 200)
                sent_json = mock_post.call_args_list[1].kwargs["json"]
                self.assertEqual(sent_json["template"]["name"], "payment_received_v2")
                self.assertEqual(sent_json["template"]["components"][0], {
                    "type": "header",
                    "parameters": [{"type": "image", "image": {"id": "media.general.999"}}],
                })
                body_vals = [p["text"] for p in sent_json["template"]["components"][1]["parameters"]]
                self.assertEqual(body_vals[3], "5,000.00")
                self.assertEqual(body_vals[6], "7,500.00")

                WhatsAppMessageLog.objects.filter(pk=pay_res.data["log"]["id"]).update(status="failed")
                resend_res = self.client.post(f"/api/whatsapp/logs/{pay_res.data['log']['id']}/resend/")
                self.assertEqual(resend_res.status_code, 200)
                resent_json = mock_post.call_args_list[2].kwargs["json"]
                self.assertEqual(resent_json["template"]["components"][0]["type"], "header")

        # Also verify policy_issued_v2 omits INR prefix and omits image header when unchecked
        mock_post.side_effect = [send_resp]
        pol_res = self.client.post(f"/api/whatsapp/records/{self.record.pk}/send/")
        self.assertEqual(pol_res.status_code, 200)
        pol_json = mock_post.call_args_list[-1].kwargs["json"]
        self.assertEqual(len(pol_json["template"]["components"]), 1)
        self.assertEqual(pol_json["template"]["components"][0]["parameters"][5]["text"], "12,500.00")
