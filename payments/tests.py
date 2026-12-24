from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from customers.models import Customer
from insurance.models import InsuranceCompany, InsuranceRecord
from vehicles.models import Vehicle
from .models import Payment


class PaymentUpdateSyncTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = get_user_model().objects.create_user(
            username="payments_tester", password="secret"
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.customer = Customer.objects.create(name="Kunal", phone="9876543210")
        self.vehicle = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="GJ05AB1234",
            vehicle_type="Car",
        )
        self.company = InsuranceCompany.objects.create(name="Insurer Co")
        self.record = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle,
            insurance_company=self.company,
            policy_number="POL-PAY-001",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("25000.00"),
            discount=Decimal("21000.00"),
        )
        self.payment = Payment.objects.create(
            insurance_record=self.record,
            amount=Decimal("4000.00"),
            discount=Decimal("21000.00"),
            payment_method="UPI",
            payment_date=self.today,
            notes="Initial payment with mistaken discount",
        )

    def _url(self, payment=None):
        target = payment or self.payment
        return f"/api/payments/{target.pk}/"

    def test_reversing_mistaken_discount_syncs_policy_and_outstanding(self):
        response = self.client.patch(
            self._url(),
            {"discount": "0.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["discount"], "0.00")
        self.assertEqual(response.data["net_premium"], "25000.00")
        self.assertEqual(response.data["total_paid"], "4000.00")
        self.assertEqual(response.data["outstanding"], "21000.00")
        self.assertEqual(response.data["payment_status"], "PARTIAL")

        self.payment.refresh_from_db()
        self.record.refresh_from_db()
        self.assertEqual(self.payment.discount, Decimal("0.00"))
        self.assertEqual(self.record.discount, Decimal("0.00"))
        self.assertEqual(self.record.outstanding, Decimal("21000.00"))
        self.assertEqual(self.record.payment_status, "PARTIAL")

    def test_edit_all_transaction_fields(self):
        new_date = self.today - timedelta(days=3)
        response = self.client.patch(
            self._url(),
            {
                "payment_date": str(new_date),
                "payment_method": "Cash",
                "amount": "5000.00",
                "discount": "1000.00",
                "notes": "Corrected transaction details",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["discount"], "1000.00")
        self.assertEqual(response.data["total_paid"], "5000.00")
        self.assertEqual(response.data["outstanding"], "19000.00")

        self.payment.refresh_from_db()
        self.record.refresh_from_db()
        self.assertEqual(self.payment.payment_date, new_date)
        self.assertEqual(self.payment.payment_method, "Cash")
        self.assertEqual(self.payment.amount, Decimal("5000.00"))
        self.assertEqual(self.payment.discount, Decimal("1000.00"))
        self.assertEqual(self.payment.notes, "Corrected transaction details")
        self.assertEqual(self.record.discount, Decimal("1000.00"))

    def test_patch_notes_only_preserves_amount_and_discount(self):
        response = self.client.patch(
            self._url(),
            {"notes": "Updated note only"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.record.refresh_from_db()
        self.assertEqual(self.payment.notes, "Updated note only")
        self.assertEqual(self.payment.amount, Decimal("4000.00"))
        self.assertEqual(self.payment.discount, Decimal("21000.00"))
        self.assertEqual(self.record.discount, Decimal("21000.00"))

    def test_reject_amount_plus_discount_exceeding_total_premium(self):
        response = self.client.patch(
            self._url(),
            {"amount": "6000.00", "discount": "21000.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("amount", response.data)

        self.payment.refresh_from_db()
        self.record.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal("4000.00"))
        self.assertEqual(self.record.discount, Decimal("21000.00"))

    def test_reject_both_amount_and_discount_zero(self):
        response = self.client.patch(
            self._url(),
            {"amount": "0.00", "discount": "0.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("amount", response.data)

    def test_reject_negative_values(self):
        resp_neg_disc = self.client.patch(self._url(), {"discount": "-100.00"}, format="json")
        self.assertEqual(resp_neg_disc.status_code, 400)
        resp_neg_amt = self.client.patch(self._url(), {"amount": "-100.00"}, format="json")
        self.assertEqual(resp_neg_amt.status_code, 400)

    def test_reject_moving_payment_to_another_policy(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="GJ05CD5678",
            vehicle_type="Bike",
        )
        record2 = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-PAY-002",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("5000.00"),
            discount=Decimal("0.00"),
        )
        response = self.client.patch(
            self._url(),
            {"insurance_record_id": record2.pk},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("insurance_record_id", response.data)

    def test_policy_edit_error_points_to_payment_history(self):
        response = self.client.patch(
            f"/api/insurance/records/{self.record.pk}/",
            {"discount": "0.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Payment History", str(response.data["discount"][0]))

    def test_edit_payment_respects_policy_level_discount(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="GJ05PL1234",
            vehicle_type="Car",
        )
        policy = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-POLICY-DISC-001",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("10000.00"),
            discount=Decimal("2000.00"),  # Net payable is 8000.00
        )
        pay = Payment.objects.create(
            insurance_record=policy,
            amount=Decimal("5000.00"),
            discount=Decimal("0.00"),  # Discount entered on policy directly
            payment_method="UPI",
            payment_date=self.today,
        )

        # Editing payment above net premium (8000) must fail
        resp_bad = self.client.patch(
            self._url(pay),
            {"amount": "9000.00"},
            format="json",
        )
        self.assertEqual(resp_bad.status_code, 400)
        self.assertIn("8000.00", str(resp_bad.data["amount"]))

        # Model clean() also rejects exceeding net premium
        pay.amount = Decimal("9000.00")
        with self.assertRaises(Exception):
            pay.clean()

        # Editing payment up to exact net premium (8000) succeeds
        resp_ok = self.client.patch(
            self._url(pay),
            {"amount": "8000.00"},
            format="json",
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.data["outstanding"], "0.00")
        self.assertEqual(resp_ok.data["payment_status"], "PAID")

    def test_edit_payment_with_mixed_policy_and_payment_discounts(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="GJ05MX1234",
            vehicle_type="Car",
        )
        policy = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-MIX-DISC-001",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("20000.00"),
            discount=Decimal("7000.00"),  # 5000 policy-only + 2000 on pay1
        )
        Payment.objects.create(
            insurance_record=policy,
            amount=Decimal("5000.00"),
            discount=Decimal("2000.00"),
            payment_method="Cash",
            payment_date=self.today,
        )
        pay2 = Payment.objects.create(
            insurance_record=policy,
            amount=Decimal("5000.00"),
            discount=Decimal("0.00"),
            payment_method="UPI",
            payment_date=self.today,
        )
        # Remaining room for pay2 = 20000 - 5000(pay1 amt) - 2000(pay1 disc) - 5000(policy-only) = 8000
        resp_bad = self.client.patch(
            self._url(pay2),
            {"amount": "8500.00"},
            format="json",
        )
        self.assertEqual(resp_bad.status_code, 400)
        self.assertIn("8000.00", str(resp_bad.data["amount"]))

        resp_ok = self.client.patch(
            self._url(pay2),
            {"amount": "8000.00"},
            format="json",
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.data["outstanding"], "0.00")

    def test_record_payments_endpoint_uses_atomic_sync(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="GJ05AT1234",
            vehicle_type="Car",
        )
        policy = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-ATOM-001",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("10000.00"),
            discount=Decimal("2000.00"),
        )
        # Remaining is 8000
        resp_bad = self.client.post(
            f"/api/insurance/records/{policy.pk}/payments/",
            {"amount": "7000.00", "discount": "2000.00", "payment_method": "UPI", "payment_date": str(self.today)},
            format="json",
        )
        self.assertEqual(resp_bad.status_code, 400)

        resp_ok = self.client.post(
            f"/api/insurance/records/{policy.pk}/payments/",
            {"amount": "7000.00", "discount": "1000.00", "payment_method": "UPI", "payment_date": str(self.today)},
            format="json",
        )
        self.assertEqual(resp_ok.status_code, 201)
        policy.refresh_from_db()
        self.assertEqual(policy.discount, Decimal("3000.00"))
        self.assertEqual(policy.outstanding, Decimal("0.00"))
