from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from customers.models import Customer
from insurance.models import InsuranceCompany, InsuranceRecord
from payments.models import Payment
from vehicles.models import Vehicle


class DashboardReportingFixesTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = get_user_model().objects.create_user(
            username="dash_tester", password="secret"
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.customer = Customer.objects.create(name="Dash User", phone="9991112223")
        self.active_company = InsuranceCompany.objects.create(name="Active Insurer", is_active=True)
        self.inactive_company = InsuranceCompany.objects.create(name="Legacy Insurer", is_active=False)

    def _make_record(
        self,
        policy_number,
        vehicle_number,
        company,
        entry_date,
        start_date,
        expiry_date,
        premium,
        discount="0.00",
        is_active=True,
    ):
        vehicle = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number=vehicle_number,
            vehicle_type="Car",
        )
        return InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle,
            insurance_company=company,
            policy_number=policy_number,
            entry_date=entry_date,
            policy_start_date=start_date,
            policy_expiry_date=expiry_date,
            total_premium=Decimal(str(premium)),
            discount=Decimal(str(discount)),
            is_active=is_active,
        )

    def test_outstanding_does_not_cancel_out_overpayments(self):
        # Policy 1: unpaid 5,000
        self._make_record(
            "POL-DASH-1",
            "MH01D0001",
            self.active_company,
            self.today,
            self.today,
            self.today + timedelta(days=364),
            "5000.00",
        )
        # Policy 2: legacy overpaid by 1,000 (prem 4,000, disc 1,000, paid 4,000)
        overpaid = self._make_record(
            "POL-DASH-2",
            "MH01D0002",
            self.active_company,
            self.today,
            self.today,
            self.today + timedelta(days=364),
            "4000.00",
            discount="0.00",
        )
        Payment.objects.create(
            insurance_record=overpaid,
            amount=Decimal("4000.00"),
            discount=Decimal("0.00"),
            payment_method="Cash",
            payment_date=self.today,
        )
        InsuranceRecord.objects.filter(pk=overpaid.pk).update(discount=Decimal("1000.00"))

        resp = self.client.get("/api/dashboard/summary/?filter=all")
        self.assertEqual(resp.status_code, 200)
        # Must be 5,000.00 (NOT 4,000.00) everywhere
        self.assertEqual(resp.data["kpis"]["all_time_outstanding"], 5000.0)
        self.assertEqual(resp.data["kpis"]["total_outstanding"], 5000.0)
        self.assertEqual(resp.data["payment_status_summary"]["outstanding"]["amount"], 5000.0)
        self.assertEqual(resp.data["company_wise_summary"][0]["outstanding"], 5000.0)

        cur_key = f"{self.today.year}-{self.today.month:02d}"
        cur_month = next(m for m in resp.data["business_summary"] if m["month_key"] == cur_key)
        self.assertEqual(cur_month["outstanding"], 5000.0)

    def test_collected_and_received_use_policy_start_date_not_payment_date(self):
        # Policy started last month, but entered and paid today
        last_month_day = self.today.replace(day=1) - timedelta(days=15)
        rec = self._make_record(
            "POL-DATE-1",
            "MH01D0010",
            self.active_company,
            self.today,
            last_month_day,
            last_month_day + timedelta(days=364),
            "10000.00",
            is_active=False,
        )
        Payment.objects.create(
            insurance_record=rec,
            amount=Decimal("6000.00"),
            payment_method="UPI",
            payment_date=self.today,
        )
        # Multiple payments on same policy must not multiply premium sums
        Payment.objects.create(
            insurance_record=rec,
            amount=Decimal("1500.00"),
            payment_method="Cash",
            payment_date=self.today,
        )

        # Today filter: no policy starts today, so today's payments are not counted
        today_resp = self.client.get(
            f"/api/dashboard/summary/?start_date={self.today}&end_date={self.today}"
        )
        self.assertEqual(today_resp.status_code, 200)
        self.assertEqual(today_resp.data["kpis"]["today_entries"], 0)
        self.assertEqual(today_resp.data["kpis"]["today_premium"], 0.0)
        self.assertEqual(today_resp.data["kpis"]["today_received"], 0.0)
        self.assertEqual(today_resp.data["company_wise_summary"], [])

        # Filtering on the start date counts the payments made later
        start_resp = self.client.get(
            f"/api/dashboard/summary/?start_date={last_month_day}&end_date={last_month_day}"
        )
        self.assertEqual(start_resp.data["kpis"]["today_premium"], 10000.0)
        self.assertEqual(start_resp.data["kpis"]["today_received"], 7500.0)
        self.assertEqual(start_resp.data["kpis"]["total_outstanding"], 2500.0)
        self.assertEqual(start_resp.data["company_wise_summary"][0]["premium_collected"], 7500.0)

        # Business summary: collected 7,500 in the start month, 0 in the current month
        cur_key = f"{self.today.year}-{self.today.month:02d}"
        prev_key = f"{last_month_day.year}-{last_month_day.month:02d}"
        bs = {m["month_key"]: m for m in today_resp.data["business_summary"]}
        self.assertEqual(bs[cur_key]["premium_collected"], 0.0)
        self.assertEqual(bs[cur_key]["outstanding"], 0.0)
        self.assertEqual(bs[prev_key]["premium_collected"], 7500.0)
        self.assertEqual(bs[prev_key]["outstanding"], 2500.0)

        # All-time premium is still 10,000 (no JOIN row multiplication from 2 payments)
        all_resp = self.client.get("/api/dashboard/summary/?filter=all")
        self.assertEqual(all_resp.data["kpis"]["total_premium"], 10000.0)
        self.assertEqual(all_resp.data["kpis"]["total_received"], 7500.0)
        self.assertEqual(all_resp.data["kpis"]["total_outstanding"], 2500.0)

    def test_today_filter_uses_policy_start_date_not_entry_date(self):
        # Entered today, starts in 5 days (future policy_start_date)
        self._make_record(
            "POL-ENTRY-TODAY",
            "MH01D0020",
            self.active_company,
            entry_date=self.today,
            start_date=self.today + timedelta(days=5),
            expiry_date=self.today + timedelta(days=369),
            premium="8000.00",
            is_active=False,
        )
        # Entered 5 days ago, starts today
        self._make_record(
            "POL-START-TODAY",
            "MH01D0021",
            self.active_company,
            entry_date=self.today - timedelta(days=5),
            start_date=self.today,
            expiry_date=self.today + timedelta(days=364),
            premium="12000.00",
        )

        resp = self.client.get(
            f"/api/dashboard/summary/?start_date={self.today}&end_date={self.today}"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["kpis"]["today_entries"], 1)
        self.assertEqual(resp.data["kpis"]["today_premium"], 12000.0)
        self.assertEqual(resp.data["payment_status_summary"]["total_policies"], 1)
        self.assertEqual(resp.data["company_wise_summary"][0]["total_premium"], 12000.0)

    def test_company_wise_chart_includes_inactive_companies(self):
        rec_active = self._make_record(
            "POL-ACT-CO",
            "MH01D0030",
            self.active_company,
            self.today,
            self.today,
            self.today + timedelta(days=364),
            "10000.00",
        )
        rec_inactive = self._make_record(
            "POL-INACT-CO",
            "MH01D0031",
            self.inactive_company,
            self.today,
            self.today,
            self.today + timedelta(days=364),
            "6000.00",
        )
        Payment.objects.create(
            insurance_record=rec_active,
            amount=Decimal("4000.00"),
            payment_method="UPI",
            payment_date=self.today,
        )
        Payment.objects.create(
            insurance_record=rec_inactive,
            amount=Decimal("2000.00"),
            payment_method="Cash",
            payment_date=self.today,
        )

        resp = self.client.get("/api/dashboard/summary/?filter=all")
        self.assertEqual(resp.status_code, 200)
        companies = {c["company_name"]: c for c in resp.data["company_wise_summary"]}
        self.assertIn("Active Insurer", companies)
        self.assertIn("Legacy Insurer", companies)
        self.assertTrue(companies["Active Insurer"]["is_active"])
        self.assertFalse(companies["Legacy Insurer"]["is_active"])

        self.assertEqual(
            sum(c["total_premium"] for c in companies.values()),
            resp.data["kpis"]["total_premium"],
        )
        self.assertEqual(
            sum(c["premium_collected"] for c in companies.values()),
            resp.data["kpis"]["total_received"],
        )
        self.assertEqual(
            sum(c["outstanding"] for c in companies.values()),
            resp.data["kpis"]["total_outstanding"],
        )

    def test_dashboard_get_does_not_call_activate_due_scheduled_or_write(self):
        due_rec = self._make_record(
            "POL-DUE-NOW",
            "MH01D0040",
            self.active_company,
            self.today - timedelta(days=5),
            self.today,
            self.today + timedelta(days=5),
            "3000.00",
            is_active=False,
        )
        # Force is_active=False in DB to simulate a due scheduled renewal before cron runs
        InsuranceRecord.objects.filter(pk=due_rec.pk).update(is_active=False)

        with patch.object(InsuranceRecord, "activate_due_scheduled") as mock_activate:
            summary_resp = self.client.get("/api/dashboard/summary/?filter=all")
            notif_resp = self.client.get("/api/dashboard/notifications/")

        mock_activate.assert_not_called()
        self.assertEqual(summary_resp.status_code, 200)
        self.assertEqual(notif_resp.status_code, 200)

        due_rec.refresh_from_db()
        self.assertFalse(due_rec.is_active)
        # Read-only expiring_soon_count still counts it accurately
        self.assertEqual(summary_resp.data["kpis"]["expiring_soon_count"], 1)
