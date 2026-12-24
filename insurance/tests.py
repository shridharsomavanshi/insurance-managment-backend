from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from customers.models import Customer
from payments.models import Payment
from vehicles.models import Vehicle
from .models import InsuranceCompany, InsuranceRecord


class InsuranceRecordDiscountValidationTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = get_user_model().objects.create_user(
            username="tester", password="secret"
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.customer = Customer.objects.create(name="Test Customer", phone="9876543210")
        self.vehicle = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12AB1234",
            vehicle_type="Car",
        )
        self.company = InsuranceCompany.objects.create(name="Test Insurer")
        self.record = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle,
            insurance_company=self.company,
            policy_number="POL-DISC-001",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("10000.00"),
            discount=Decimal("500.00"),
            remarks="Original remark",
        )
        self.payment = Payment.objects.create(
            insurance_record=self.record,
            amount=Decimal("9500.00"),
            discount=Decimal("500.00"),
            payment_method="UPI",
            payment_date=self.today,
            notes="Full settlement with discount",
        )

    def _url(self, record=None):
        target = record or self.record
        return f"/api/insurance/records/{target.pk}/"

    def test_patch_discount_below_payment_discounts_is_rejected(self):
        response = self.client.patch(
            self._url(),
            {"discount": "200.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("discount", response.data)
        self.assertIn("500.00", str(response.data["discount"][0]))

        self.record.refresh_from_db()
        self.assertEqual(self.record.discount, Decimal("500.00"))
        self.assertEqual(self.record.payment_status, "PAID")
        self.assertEqual(self.record.outstanding, Decimal("0.00"))

    def test_patch_discount_zero_when_payment_has_discount_is_rejected(self):
        response = self.client.patch(
            self._url(),
            {"discount": 0},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("discount", response.data)

        self.record.refresh_from_db()
        self.assertEqual(self.record.discount, Decimal("500.00"))

    def test_patch_other_fields_without_discount_leaves_discount_unchanged(self):
        response = self.client.patch(
            self._url(),
            {"remarks": "Updated remark only"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

        self.record.refresh_from_db()
        self.assertEqual(self.record.remarks, "Updated remark only")
        self.assertEqual(self.record.discount, Decimal("500.00"))
        self.assertEqual(self.record.payment_status, "PAID")
        self.assertEqual(self.record.outstanding, Decimal("0.00"))

    def test_patch_discount_equal_to_payment_discounts_succeeds(self):
        response = self.client.patch(
            self._url(),
            {"discount": "500.00", "remarks": "Keeping same discount"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

        self.record.refresh_from_db()
        self.assertEqual(self.record.discount, Decimal("500.00"))
        self.assertEqual(self.record.remarks, "Keeping same discount")

    def test_patch_discount_higher_than_premium_is_rejected(self):
        response = self.client.patch(
            self._url(),
            {"discount": "10500.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("discount", response.data)

        self.record.refresh_from_db()
        self.assertEqual(self.record.discount, Decimal("500.00"))

    def test_soft_deleted_payment_discount_is_ignored(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12CD5678",
            vehicle_type="Car",
        )
        record2 = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-DISC-002",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("5000.00"),
            discount=Decimal("400.00"),
        )
        Payment.objects.create(
            insurance_record=record2,
            amount=Decimal("1000.00"),
            discount=Decimal("100.00"),
            payment_method="Cash",
            payment_date=self.today,
        )
        deleted_pay = Payment.objects.create(
            insurance_record=record2,
            amount=Decimal("500.00"),
            discount=Decimal("300.00"),
            payment_method="UPI",
            payment_date=self.today,
        )
        deleted_pay.delete()
        record2.refresh_from_db()
        # Soft-delete reverses deleted_pay.discount so record2.discount is 100.00
        self.assertEqual(record2.discount, Decimal("100.00"))

        # Even if record2.discount is artificially raised to 400.00, lowering to 100.00
        # must be allowed because the 300.00 payment is soft-deleted.
        InsuranceRecord.objects.filter(pk=record2.pk).update(discount=Decimal("400.00"))
        response = self.client.patch(
            self._url(record2),
            {"discount": "100.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        record2.refresh_from_db()
        self.assertEqual(record2.discount, Decimal("100.00"))

        # Lowering below the live payment's 100.00 discount must still fail.
        response_bad = self.client.patch(
            self._url(record2),
            {"discount": "50.00"},
            format="json",
        )
        self.assertEqual(response_bad.status_code, 400)
        self.assertIn("discount", response_bad.data)

    def test_patch_discount_below_multiple_live_payments_sum_is_rejected(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12EF9012",
            vehicle_type="Bike",
        )
        record2 = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-DISC-003",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("5000.00"),
            discount=Decimal("350.00"),
        )
        Payment.objects.create(
            insurance_record=record2,
            amount=Decimal("2000.00"),
            discount=Decimal("150.00"),
            payment_method="Cash",
            payment_date=self.today,
        )
        Payment.objects.create(
            insurance_record=record2,
            amount=Decimal("2650.00"),
            discount=Decimal("200.00"),
            payment_method="UPI",
            payment_date=self.today,
        )

        response = self.client.patch(
            self._url(record2),
            {"discount": "300.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("discount", response.data)
        self.assertIn("350.00", str(response.data["discount"][0]))

    def test_patch_other_fields_succeeds_even_on_legacy_mismatched_record(self):
        InsuranceRecord.objects.filter(pk=self.record.pk).update(discount=Decimal("0.00"))
        response = self.client.patch(
            self._url(),
            {"remarks": "Note update on legacy record"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.record.refresh_from_db()
        self.assertEqual(self.record.remarks, "Note update on legacy record")
        self.assertEqual(self.record.discount, Decimal("0.00"))

    def test_increasing_discount_on_fully_paid_policy_is_rejected(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12PAID01",
            vehicle_type="Car",
        )
        paid_record = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-PAID-001",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("10000.00"),
            discount=Decimal("0.00"),
        )
        Payment.objects.create(
            insurance_record=paid_record,
            amount=Decimal("10000.00"),
            discount=Decimal("0.00"),
            payment_method="UPI",
            payment_date=self.today,
        )

        # Increasing discount would push net premium (9500) below paid (10000)
        response = self.client.patch(
            self._url(paid_record),
            {"discount": "500.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("discount", response.data)
        paid_record.refresh_from_db()
        self.assertEqual(paid_record.discount, Decimal("0.00"))

        # Reducing total_premium below paid amount is also rejected
        resp_prem = self.client.patch(
            self._url(paid_record),
            {"total_premium": "9000.00"},
            format="json",
        )
        self.assertEqual(resp_prem.status_code, 400)
        self.assertIn("total_premium", resp_prem.data)

        # Model clean() also rejects direct save making it overpaid
        paid_record.discount = Decimal("500.00")
        with self.assertRaises(Exception):
            paid_record.save()

    def test_increasing_discount_when_payment_tracks_discount_is_rejected(self):
        # self.record has premium=10000, discount=500, paid=9500, payment.discount=500
        # Even on a partially paid policy, diverging policy.discount from payment.discount is blocked
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12TRK001",
            vehicle_type="Car",
        )
        rec = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-TRK-001",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("10000.00"),
            discount=Decimal("500.00"),
        )
        Payment.objects.create(
            insurance_record=rec,
            amount=Decimal("2000.00"),
            discount=Decimal("500.00"),
            payment_method="Cash",
            payment_date=self.today,
        )

        # Detail API exposes payment_discount_total
        detail = self.client.get(self._url(rec))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["payment_discount_total"], "500.00")

        resp = self.client.patch(
            self._url(rec),
            {"discount": "1000.00"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Payment History", str(resp.data["discount"][0]))

    def test_legacy_overpaid_record_can_edit_remarks_and_reduce_discount(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12OVR001",
            vehicle_type="Car",
        )
        rec = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-OVR-FIX",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("10000.00"),
            discount=Decimal("0.00"),
        )
        Payment.objects.create(
            insurance_record=rec,
            amount=Decimal("10000.00"),
            discount=Decimal("0.00"),
            payment_method="Cash",
            payment_date=self.today,
        )
        # Simulate legacy overpayment
        InsuranceRecord.objects.filter(pk=rec.pk).update(discount=Decimal("500.00"))

        resp_note = self.client.patch(self._url(rec), {"remarks": "audit note"}, format="json")
        self.assertEqual(resp_note.status_code, 200)

        resp_fix = self.client.patch(self._url(rec), {"discount": "0.00"}, format="json")
        self.assertEqual(resp_fix.status_code, 200)
        rec.refresh_from_db()
        self.assertEqual(rec.discount, Decimal("0.00"))

    def test_activate_due_scheduled_command(self):
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12CMD001",
            vehicle_type="Car",
        )
        old_pol = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-CMD-OLD",
            entry_date=self.today - timedelta(days=365),
            policy_start_date=self.today - timedelta(days=365),
            policy_expiry_date=self.today - timedelta(days=1),
            total_premium=Decimal("5000.00"),
            is_active=False,
        )
        due_pol = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-CMD-DUE",
            entry_date=self.today - timedelta(days=10),
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("5000.00"),
            is_active=False,
            previous_policy=old_pol,
        )
        self.assertFalse(due_pol.is_active)

        out = StringIO()
        call_command("activate_due_scheduled", stdout=out)
        due_pol.refresh_from_db()
        self.assertTrue(due_pol.is_active)
        self.assertIn("activated successfully", out.getvalue())

    def test_check_discount_mismatches_command_is_read_only_and_reports_issues(self):
        # Clean record should not be flagged
        out_clean = StringIO()
        call_command("check_discount_mismatches", stdout=out_clean)
        self.assertIn("No mismatches found", out_clean.getvalue())

        # Corrupt record discount below payment discount (simulates legacy bug)
        InsuranceRecord.objects.filter(pk=self.record.pk).update(discount=Decimal("0.00"))

        # Add an overpaid record (paid > net premium via queryset update)
        vehicle2 = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH12GH3456",
            vehicle_type="Car",
        )
        overpaid_record = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle2,
            insurance_company=self.company,
            policy_number="POL-OVERPAID-001",
            entry_date=self.today,
            policy_start_date=self.today,
            policy_expiry_date=self.today + timedelta(days=364),
            total_premium=Decimal("4000.00"),
            discount=Decimal("0.00"),
        )
        Payment.objects.create(
            insurance_record=overpaid_record,
            amount=Decimal("4000.00"),
            discount=Decimal("0.00"),
            payment_method="Cash",
            payment_date=self.today,
        )
        InsuranceRecord.objects.filter(pk=overpaid_record.pk).update(discount=Decimal("500.00"))

        out = StringIO()
        call_command("check_discount_mismatches", stdout=out)
        output = out.getvalue()
        self.assertIn("POL-DISC-001", output)
        self.assertIn("discount_mismatch", output)
        self.assertIn("POL-OVERPAID-001", output)
        self.assertIn("overpaid_net_premium", output)

        # Verify command made zero mutations
        self.record.refresh_from_db()
        overpaid_record.refresh_from_db()
        self.assertEqual(self.record.discount, Decimal("0.00"))
        self.assertEqual(overpaid_record.discount, Decimal("500.00"))


class InsuranceRecordSummaryEndpointTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = get_user_model().objects.create_user(
            username="summary_tester", password="secret"
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.customer = Customer.objects.create(name="Summary Customer", phone="9998887776")
        self.company = InsuranceCompany.objects.create(name="Summary Insurer")

    def _create_record(
        self,
        policy_number,
        vehicle_number,
        start_date,
        expiry_date,
        is_active=True,
        previous_policy=None,
    ):
        vehicle = Vehicle.objects.filter(vehicle_number=vehicle_number).first()
        if vehicle is None:
            vehicle = Vehicle.objects.create(
                customer=self.customer,
                vehicle_number=vehicle_number,
                vehicle_type="Car",
            )
        return InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle,
            insurance_company=self.company,
            policy_number=policy_number,
            entry_date=self.today,
            policy_start_date=start_date,
            policy_expiry_date=expiry_date,
            total_premium=Decimal("5000.00"),
            discount=Decimal("0.00"),
            is_active=is_active,
            previous_policy=previous_policy,
        )

    def test_summary_requires_authentication(self):
        anon = APIClient()
        response = anon.get("/api/insurance/records/summary/")
        self.assertIn(response.status_code, (401, 403))

    def test_summary_counts_match_list_filters_and_exclude_soft_deleted(self):
        # 1. Active (not expiring soon)
        self._create_record(
            "POL-SUM-ACTIVE",
            "MH01AA0001",
            self.today - timedelta(days=30),
            self.today + timedelta(days=120),
        )
        # 2. Expiring soon (5 days left, also active)
        self._create_record(
            "POL-SUM-EXP5",
            "MH01AA0002",
            self.today - timedelta(days=360),
            self.today + timedelta(days=5),
        )
        # 3. Expiring today (0 days left, also active)
        self._create_record(
            "POL-SUM-EXP0",
            "MH01AA0003",
            self.today - timedelta(days=365),
            self.today,
        )
        # 4. Expired / needs renewal
        self._create_record(
            "POL-SUM-EXPIRED",
            "MH01AA0004",
            self.today - timedelta(days=400),
            self.today - timedelta(days=35),
            is_active=False,
        )
        # 5. Renewed pair: old expired (renewed) + new active
        old_renewed = self._create_record(
            "POL-SUM-OLD",
            "MH01AA0005",
            self.today - timedelta(days=400),
            self.today - timedelta(days=10),
            is_active=False,
        )
        self._create_record(
            "POL-SUM-NEW",
            "MH01AA0005",
            self.today - timedelta(days=9),
            self.today + timedelta(days=355),
            is_active=True,
            previous_policy=old_renewed,
        )
        # 6. Scheduled renewal (future start)
        current_for_sched = self._create_record(
            "POL-SUM-CUR",
            "MH01AA0006",
            self.today - timedelta(days=300),
            self.today + timedelta(days=20),
            is_active=True,
        )
        self._create_record(
            "POL-SUM-SCHED",
            "MH01AA0006",
            self.today + timedelta(days=21),
            self.today + timedelta(days=385),
            is_active=False,
            previous_policy=current_for_sched,
        )
        # 7. Soft-deleted active record (must be excluded)
        deleted_rec = self._create_record(
            "POL-SUM-DEL",
            "MH01AA0007",
            self.today - timedelta(days=10),
            self.today + timedelta(days=200),
        )
        deleted_rec.delete()

        response = self.client.get("/api/insurance/records/summary/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                "total_count": 8,
                "active_count": 5,
                "expiring_soon_count": 2,
                "expired_count": 1,
                "scheduled_count": 1,
                "renewed_count": 1,
            },
        )

        # Verify consistency with list endpoint ?status=... filters
        for param, key in (
            ("active", "active_count"),
            ("expiring_soon", "expiring_soon_count"),
            ("expired", "expired_count"),
            ("scheduled", "scheduled_count"),
            ("renewed", "renewed_count"),
        ):
            list_res = self.client.get(f"/api/insurance/records/?status={param}")
            self.assertEqual(list_res.status_code, 200)
            self.assertEqual(
                list_res.data["count"],
                response.data[key],
                f"Mismatch between summary {key} and ?status={param}",
            )

