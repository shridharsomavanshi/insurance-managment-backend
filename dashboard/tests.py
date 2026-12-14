from decimal import Decimal
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework.authtoken.models import Token

from customers.models import Customer
from insurance.models import InsuranceCompany, InsuranceRecord
from payments.models import Payment
from vehicles.models import Vehicle

User = get_user_model()


class DashboardSummaryApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="testadmin",
            email="admin@test.com",
            password="testpassword123",
        )
        self.token = Token.objects.create(user=self.user)
        self.url = reverse("dashboard-summary")

        # Create Company
        self.company1 = InsuranceCompany.objects.create(name="HDFC ERGO", is_active=True)
        self.company2 = InsuranceCompany.objects.create(name="ICICI Lombard", is_active=True)

        # Create Customer & Vehicle
        self.customer = Customer.objects.create(
            name="Rajesh Kumar", phone="9876543210", email="rajesh@test.com"
        )
        self.vehicle1 = Vehicle.objects.create(
            customer=self.customer, vehicle_number="MH-12-AB-1234", vehicle_type="Car"
        )
        self.vehicle2 = Vehicle.objects.create(
            customer=self.customer, vehicle_number="DL-08-CD-5678", vehicle_type="Bike"
        )
        self.vehicle3 = Vehicle.objects.create(
            customer=self.customer, vehicle_number="KA-01-EF-9999", vehicle_type="Truck"
        )

        today = timezone.localdate()

        # Record 1: Paid in full
        self.rec1 = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle1,
            insurance_company=self.company1,
            policy_number="POL-1001",
            entry_date=today,
            policy_start_date=today,
            policy_expiry_date=today + timezone.timedelta(days=365),
            total_premium=Decimal("12500.00"),
        )
        Payment.objects.create(
            insurance_record=self.rec1,
            amount=Decimal("12500.00"),
            payment_date=today,
            payment_method="Cash",
        )

        # Record 2: Partial payment
        self.rec2 = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle2,
            insurance_company=self.company2,
            policy_number="POL-1002",
            entry_date=today,
            policy_start_date=today,
            policy_expiry_date=today + timezone.timedelta(days=365),
            total_premium=Decimal("8200.00"),
        )
        Payment.objects.create(
            insurance_record=self.rec2,
            amount=Decimal("4000.00"),
            payment_date=today,
            payment_method="Online",
        )

        # Record 3: Completely outstanding (no payments)
        self.rec3 = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle3,
            insurance_company=self.company1,
            policy_number="POL-1003",
            entry_date=today,
            policy_start_date=today,
            policy_expiry_date=today + timezone.timedelta(days=365),
            total_premium=Decimal("15000.00"),
        )

    def test_unauthenticated_access_denied(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_dashboard_summary_success(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data

        # Verify response structure
        self.assertIn("kpis", data)
        self.assertIn("business_summary", data)
        self.assertIn("payment_status_summary", data)
        self.assertIn("company_wise_summary", data)
        self.assertIn("recent_records", data)

        # Verify KPIs
        kpis = data["kpis"]
        self.assertTrue(kpis["is_all_time"])
        self.assertEqual(kpis["today_entries"], 3)
        # Total premium today = 12500 + 8200 + 15000 = 35700
        self.assertEqual(kpis["today_premium"], 35700.0)
        # Total received today = 12500 + 4000 = 16500
        self.assertEqual(kpis["today_received"], 16500.0)
        # Total outstanding = 35700 - 16500 = 19200
        self.assertEqual(kpis["total_outstanding"], 19200.0)
        self.assertEqual(kpis["total_policies"], 3)

        # Verify Payment Status Summary (1 Paid, 1 Partial, 1 Outstanding)
        status_summary = data["payment_status_summary"]
        self.assertEqual(status_summary["total_policies"], 3)
        self.assertEqual(status_summary["paid"]["count"], 1)
        self.assertEqual(status_summary["partial"]["count"], 1)
        self.assertEqual(status_summary["outstanding"]["count"], 1)

        # Verify Company Wise Summary
        companies = data["company_wise_summary"]
        self.assertTrue(len(companies) >= 2)
        company_names = [c["company_name"] for c in companies]
        self.assertIn("HDFC ERGO", company_names)
        self.assertIn("ICICI Lombard", company_names)

        # Verify Recent Records
        recent = data["recent_records"]
        self.assertEqual(len(recent), 3)
        self.assertEqual(recent[0]["policy_number"], "POL-1003")

    def test_dashboard_summary_default_is_all_time(self):
        """
        Verify that requests without date parameters include records from all dates
        by default rather than only today's records.
        """
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        past_date = timezone.localdate() - timezone.timedelta(days=10)
        # Create a record in the past
        vehicle_past = Vehicle.objects.create(
            customer=self.customer,
            vehicle_number="MH-12-PAST-01",
            vehicle_type="Four Wheeler",
        )
        rec_past = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=vehicle_past,
            insurance_company=self.company1,
            policy_number="POL-PAST-1",
            entry_date=past_date,
            policy_start_date=past_date,
            policy_expiry_date=past_date + timezone.timedelta(days=365),
            total_premium=Decimal("5000.00"),
        )
        Payment.objects.create(
            insurance_record=rec_past,
            amount=Decimal("5000.00"),
            payment_date=past_date,
            payment_method="Cash",
        )

        # Request without any date params
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        kpis = response.data["kpis"]
        self.assertTrue(kpis["is_all_time"])
        # Should include all 4 records (3 from today + 1 from past)
        self.assertEqual(kpis["today_entries"], 4)
        self.assertEqual(kpis["today_premium"], 40700.0)
        self.assertEqual(kpis["today_received"], 21500.0)

    def test_dashboard_summary_date_filtering(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        today = timezone.localdate()
        yesterday = today - timezone.timedelta(days=1)

        # Filter for yesterday (should have 0 entries)
        response = self.client.get(self.url, {"start_date": str(yesterday), "end_date": str(yesterday)})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        kpis = response.data["kpis"]
        self.assertEqual(kpis["today_entries"], 0)
        self.assertEqual(kpis["today_premium"], 0.0)
        self.assertEqual(kpis["today_received"], 0.0)
        self.assertEqual(kpis["total_outstanding"], 0.0)

        # Filter for today (should have 3 entries)
        response_today = self.client.get(self.url, {"start_date": str(today), "end_date": str(today)})
        self.assertEqual(response_today.status_code, status.HTTP_200_OK)
        kpis_today = response_today.data["kpis"]
        self.assertEqual(kpis_today["today_entries"], 3)
        self.assertEqual(kpis_today["today_premium"], 35700.0)
        self.assertEqual(kpis_today["today_received"], 16500.0)
        self.assertEqual(kpis_today["total_outstanding"], 19200.0)

    def test_business_summary_fixed_6_months_with_12_month_date_filter(self):
        """
        Ensure that applying a 12-month date filter at the top does NOT cause
        business_summary to return 12 items. It must strictly return 6 items.
        """
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        response = self.client.get(self.url, {"start_date": "2024-01-01", "end_date": "2024-12-31"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["business_summary"]), 6)

    def test_dashboard_business_summary_endpoint(self):
        """
        Test the dedicated DashboardBusinessSummaryView endpoint.
        """
        url = reverse("dashboard-business-summary")
        # Unauthorized access
        res_unauth = self.client.get(url)
        self.assertEqual(res_unauth.status_code, status.HTTP_401_UNAUTHORIZED)

        # Authenticated access defaults to 6 months
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        res_auth = self.client.get(url)
        self.assertEqual(res_auth.status_code, status.HTTP_200_OK)
        self.assertIn("business_summary", res_auth.data)
        self.assertEqual(len(res_auth.data["business_summary"]), 6)

        # Query explicit 6-month window
        res_custom = self.client.get(url, {"start_month": "2024-01", "end_month": "2024-06"})
        self.assertEqual(res_custom.status_code, status.HTTP_200_OK)
        custom_summary = res_custom.data["business_summary"]
        self.assertEqual(len(custom_summary), 6)
        expected_keys = ["2024-01", "2024-02", "2024-03", "2024-04", "2024-05", "2024-06"]
        self.assertEqual([item["month_key"] for item in custom_summary], expected_keys)

    def test_dashboard_summary_discount_kpi(self):
        """Test that discount is correctly calculated in dashboard KPIs and payment status."""
        today = timezone.localdate()
        veh_disc = Vehicle.objects.create(
            customer=self.customer, vehicle_number="MH-99-ZZ-0001", vehicle_type="Car"
        )
        rec_disc = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=veh_disc,
            insurance_company=self.company1,
            policy_number="POL-DISC-DASH-1",
            entry_date=today,
            policy_start_date=today,
            policy_expiry_date=today + timezone.timedelta(days=365),
            total_premium=Decimal("10000.00"),
            discount=Decimal("1000.00"),
        )
        Payment.objects.create(
            insurance_record=rec_disc,
            amount=Decimal("9000.00"),
            payment_date=today,
        )

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        kpis = res.data["kpis"]
        self.assertIn("today_discount", kpis)
        self.assertIn("total_discount", kpis)
        self.assertGreaterEqual(kpis["total_discount"], 1000.0)
        self.assertEqual(rec_disc.outstanding, Decimal("0.00"))
        self.assertEqual(rec_disc.payment_status, "PAID")


class DashboardNotificationsApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="notif_user",
            email="notif@test.com",
            password="testpassword123",
        )
        self.token = Token.objects.create(user=self.user)
        self.url = reverse("dashboard-notifications")

        self.company = InsuranceCompany.objects.create(name="Tata AIG", is_active=True)
        self.customer = Customer.objects.create(
            name="Amit Verma", phone="9898989898", email="amit@test.com"
        )
        self.veh_today = Vehicle.objects.create(
            customer=self.customer, vehicle_number="MH-02-XY-1000", vehicle_type="Car"
        )
        self.veh_yesterday = Vehicle.objects.create(
            customer=self.customer, vehicle_number="MH-02-XY-2000", vehicle_type="Bike"
        )
        self.veh_future = Vehicle.objects.create(
            customer=self.customer, vehicle_number="MH-02-XY-3000", vehicle_type="Car"
        )

        today = timezone.localdate()
        yesterday = today - timezone.timedelta(days=1)
        tomorrow = today + timezone.timedelta(days=1)

        # Policy expiring strictly today
        self.rec_today = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.veh_today,
            insurance_company=self.company,
            policy_number="POL-TODAY-001",
            entry_date=today - timezone.timedelta(days=365),
            policy_start_date=today - timezone.timedelta(days=365),
            policy_expiry_date=today,
            total_premium=Decimal("10000.00"),
        )
        Payment.objects.create(
            insurance_record=self.rec_today,
            amount=Decimal("3000.00"),
            payment_date=today,
            payment_method="Cash",
        )

        # Policy that expired yesterday (MUST NOT appear in today's notifications)
        self.rec_yesterday = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.veh_yesterday,
            insurance_company=self.company,
            policy_number="POL-YEST-002",
            entry_date=yesterday - timezone.timedelta(days=365),
            policy_start_date=yesterday - timezone.timedelta(days=365),
            policy_expiry_date=yesterday,
            total_premium=Decimal("8000.00"),
        )

        # Policy expiring tomorrow (MUST NOT appear in today's notifications)
        self.rec_tomorrow = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.veh_future,
            insurance_company=self.company,
            policy_number="POL-TOM-003",
            entry_date=tomorrow - timezone.timedelta(days=365),
            policy_start_date=tomorrow - timezone.timedelta(days=365),
            policy_expiry_date=tomorrow,
            total_premium=Decimal("12000.00"),
        )

    def test_notifications_unauthenticated_returns_401(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_notifications_strictly_returns_today_not_yesterday_not_tomorrow(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.data
        self.assertEqual(data["count"], 1)
        self.assertEqual(len(data["records"]), 1)

        rec = data["records"][0]
        self.assertEqual(rec["policy_number"], "POL-TODAY-001")
        self.assertEqual(rec["customer_name"], "Amit Verma")
        self.assertEqual(rec["vehicle_number"], "MH-02-XY-1000")
        self.assertEqual(rec["total_premium"], 10000.0)
        self.assertEqual(rec["paid_amount"], 3000.0)
        self.assertEqual(rec["outstanding"], 7000.0)
        self.assertEqual(rec["payment_status"], "Partial")

        # Verify yesterday's and tomorrow's policies are strictly excluded
        policy_numbers = [r["policy_number"] for r in data["records"]]
        self.assertNotIn("POL-YEST-002", policy_numbers)
        self.assertNotIn("POL-TOM-003", policy_numbers)


class EntryDateAttributionAndDiscountTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="attribution_admin",
            email="attr@test.com",
            password="testpassword123",
        )
        self.token = Token.objects.create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        self.company = InsuranceCompany.objects.create(name="Star Health", is_active=True)
        self.customer = Customer.objects.create(name="Vikram Singh", phone="9988776655")
        self.vehicle = Vehicle.objects.create(
            customer=self.customer, vehicle_number="MH-01-XY-9999", vehicle_type="Car"
        )

    def test_cross_month_payment_attributed_to_policy_entry_date(self):
        """
        Policy 123 is created/entered in August with total_premium = 10,000.
        Payment 1: 6,000 paid in August (2026-08-15).
        Payment 2: 4,000 paid in September (2026-09-10).

        Dashboard when filtered for August:
        - Must show total_premium = 10,000
        - Must attribute the September payment to this August policy:
          received = 10,000, outstanding = 0.
        - Equation holds: total_premium == received + discount + outstanding

        Dashboard when filtered for September:
        - Must NOT inflate September with the 4,000 payment for August policy.
        - total_premium = 0, received = 0, outstanding = 0.
        """
        aug_entry = timezone.datetime(2026, 8, 15).date()
        sept_pay_date = timezone.datetime(2026, 9, 10).date()

        record = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle,
            insurance_company=self.company,
            policy_number="POL-AUG-123",
            entry_date=aug_entry,
            policy_start_date=aug_entry,
            policy_expiry_date=aug_entry + timezone.timedelta(days=365),
            total_premium=Decimal("10000.00"),
            discount=Decimal("0.00"),
        )

        # Payment 1 in August
        Payment.objects.create(
            insurance_record=record,
            amount=Decimal("6000.00"),
            discount=Decimal("0.00"),
            payment_date=aug_entry,
            payment_method="Cash",
        )

        # Payment 2 in September
        Payment.objects.create(
            insurance_record=record,
            amount=Decimal("4000.00"),
            discount=Decimal("0.00"),
            payment_date=sept_pay_date,
            payment_method="UPI",
        )

        # 1. Query August dashboard
        aug_res = self.client.get(
            "/api/dashboard/summary/?range=custom&start_date=2026-08-01&end_date=2026-08-31"
        )
        self.assertEqual(aug_res.status_code, status.HTTP_200_OK)
        aug_kpis = aug_res.data["kpis"]
        self.assertEqual(aug_kpis["today_entries"], 1)
        self.assertEqual(float(aug_kpis["today_premium"]), 10000.0)
        self.assertEqual(float(aug_kpis["today_received"]), 10000.0)
        self.assertEqual(float(aug_kpis["today_discount"]), 0.0)
        self.assertEqual(float(aug_kpis["total_outstanding"]), 0.0)
        # Check equation: Premium = Received + Discount + Outstanding
        self.assertEqual(
            float(aug_kpis["today_premium"]),
            float(aug_kpis["today_received"]) + float(aug_kpis["today_discount"]) + float(aug_kpis["total_outstanding"])
        )

        # 2. Query September dashboard
        sept_res = self.client.get(
            "/api/dashboard/summary/?range=custom&start_date=2026-09-01&end_date=2026-09-30"
        )
        self.assertEqual(sept_res.status_code, status.HTTP_200_OK)
        sept_kpis = sept_res.data["kpis"]
        self.assertEqual(sept_kpis["today_entries"], 0)
        self.assertEqual(float(sept_kpis["today_premium"]), 0.0)
        self.assertEqual(float(sept_kpis["today_received"]), 0.0)
        self.assertEqual(float(sept_kpis["today_discount"]), 0.0)
        self.assertEqual(float(sept_kpis["total_outstanding"]), 0.0)

    def test_dashboard_with_discount_equation(self):
        """
        Record with premium 15,000:
        Payment 1: 5,000 received + 1,000 discount.
        Payment 2: 4,000 received + 0 discount.
        Outstanding = 15,000 - 9,000 - 1,000 = 5,000.
        Verify dashboard KPIs preserve: today_premium == today_received + today_discount + total_outstanding.
        """
        entry_d = timezone.datetime(2026, 7, 10).date()
        record = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle,
            insurance_company=self.company,
            policy_number="POL-DISC-777",
            entry_date=entry_d,
            policy_start_date=entry_d,
            policy_expiry_date=entry_d + timezone.timedelta(days=365),
            total_premium=Decimal("15000.00"),
            discount=Decimal("1000.00"),
        )
        Payment.objects.create(
            insurance_record=record,
            amount=Decimal("5000.00"),
            discount=Decimal("1000.00"),
            payment_date=entry_d,
            payment_method="Bank Transfer",
        )
        Payment.objects.create(
            insurance_record=record,
            amount=Decimal("4000.00"),
            discount=Decimal("0.00"),
            payment_date=entry_d + timezone.timedelta(days=5),
            payment_method="Cash",
        )

        res = self.client.get(
            "/api/dashboard/summary/?range=custom&start_date=2026-07-01&end_date=2026-07-31"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        kpis = res.data["kpis"]
        self.assertEqual(kpis["today_entries"], 1)
        self.assertEqual(float(kpis["today_premium"]), 15000.0)
        self.assertEqual(float(kpis["today_received"]), 9000.0)
        self.assertEqual(float(kpis["today_discount"]), 1000.0)
        self.assertEqual(float(kpis["total_outstanding"]), 5000.0)
        self.assertEqual(
            float(kpis["today_premium"]),
            float(kpis["today_received"]) + float(kpis["today_discount"]) + float(kpis["total_outstanding"])
        )

    def test_dashboard_filters_by_policy_start_date_not_entry_date(self):
        """
        Verify that DashboardSummaryView (KPIs, payment status, company-wise summary)
        and DashboardBusinessSummaryView filter/aggregate by policy_start_date
        when entry_date and policy_start_date fall in different months.
        """
        entry_d = timezone.datetime(2026, 4, 25).date()
        start_d = timezone.datetime(2026, 5, 5).date()
        expiry_d = timezone.datetime(2027, 5, 4).date()

        record = InsuranceRecord.objects.create(
            customer=self.customer,
            vehicle=self.vehicle,
            insurance_company=self.company,
            policy_number="POL-START-DATE-555",
            entry_date=entry_d,
            policy_start_date=start_d,
            policy_expiry_date=expiry_d,
            total_premium=Decimal("12000.00"),
            discount=Decimal("0.00"),
        )
        Payment.objects.create(
            insurance_record=record,
            amount=Decimal("7000.00"),
            discount=Decimal("0.00"),
            payment_date=entry_d,
            payment_method="Cash",
        )

        # Filtering for April (entry_date month) must NOT include this record
        april_res = self.client.get(
            "/api/dashboard/summary/?start_date=2026-04-01&end_date=2026-04-30"
        )
        self.assertEqual(april_res.status_code, status.HTTP_200_OK)
        self.assertEqual(april_res.data["kpis"]["today_entries"], 0)
        self.assertEqual(float(april_res.data["kpis"]["today_premium"]), 0.0)
        self.assertEqual(april_res.data["payment_status_summary"]["total_policies"], 0)
        self.assertEqual(april_res.data["company_wise_summary"], [])

        # Filtering for May (policy_start_date month) MUST include this record across all sections
        may_res = self.client.get(
            "/api/dashboard/summary/?start_date=2026-05-01&end_date=2026-05-31"
        )
        self.assertEqual(may_res.status_code, status.HTTP_200_OK)
        may_kpis = may_res.data["kpis"]
        self.assertEqual(may_kpis["today_entries"], 1)
        self.assertEqual(float(may_kpis["today_premium"]), 12000.0)
        self.assertEqual(float(may_kpis["today_received"]), 7000.0)
        self.assertEqual(float(may_kpis["total_outstanding"]), 5000.0)
        self.assertEqual(may_res.data["payment_status_summary"]["total_policies"], 1)
        self.assertEqual(may_res.data["payment_status_summary"]["partial"]["count"], 1)
        self.assertEqual(len(may_res.data["company_wise_summary"]), 1)
        self.assertEqual(float(may_res.data["company_wise_summary"][0]["total_premium"]), 12000.0)
        self.assertEqual(float(may_res.data["company_wise_summary"][0]["premium_collected"]), 7000.0)

        # Business Summary 6-month chart must place it in 2026-05, not 2026-04
        bs_res = self.client.get(
            "/api/dashboard/business-summary/?start_month=2026-01&end_month=2026-06"
        )
        self.assertEqual(bs_res.status_code, status.HTTP_200_OK)
        by_month = {item["month_key"]: item for item in bs_res.data["business_summary"]}
        self.assertEqual(by_month["2026-04"]["premium_collected"], 0.0)
        self.assertEqual(by_month["2026-04"]["outstanding"], 0.0)
        self.assertEqual(by_month["2026-05"]["premium_collected"], 7000.0)
        self.assertEqual(by_month["2026-05"]["outstanding"], 5000.0)




