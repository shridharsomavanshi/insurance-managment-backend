from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db.models import DecimalField, Q, Sum
from django.db.models.functions import Coalesce

from insurance.models import InsuranceRecord


class Command(BaseCommand):
    help = (
        "Read-only check for live insurance records where policy discount differs from "
        "the sum of live payment discounts, or where total paid exceeds net premium."
    )

    def handle(self, *args, **options):
        live_payments_filter = Q(payments__deleted_at__isnull=True)
        records = (
            InsuranceRecord.objects.select_related(
                "customer", "vehicle", "insurance_company"
            )
            .prefetch_related("payments")
            .annotate(
                payment_discount_total=Coalesce(
                    Sum("payments__discount", filter=live_payments_filter),
                    Decimal("0.00"),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                ),
                annotated_paid_total=Coalesce(
                    Sum("payments__amount", filter=live_payments_filter),
                    Decimal("0.00"),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                ),
            )
            .order_by("id")
        )

        flagged = []
        for record in records:
            total_premium = (record.total_premium or Decimal("0.00")).quantize(Decimal("0.01"))
            policy_discount = (record.discount or Decimal("0.00")).quantize(Decimal("0.01"))
            payment_discount_total = (record.payment_discount_total or Decimal("0.00")).quantize(
                Decimal("0.01")
            )
            total_paid = (record.annotated_paid_total or Decimal("0.00")).quantize(Decimal("0.01"))
            net_premium = max(Decimal("0.00"), total_premium - policy_discount).quantize(
                Decimal("0.01")
            )

            reasons = []
            if policy_discount != payment_discount_total:
                reasons.append("discount_mismatch")
            if total_paid > net_premium:
                reasons.append("overpaid_net_premium")

            if reasons:
                flagged.append(
                    (
                        record,
                        total_premium,
                        policy_discount,
                        payment_discount_total,
                        net_premium,
                        total_paid,
                        reasons,
                    )
                )

        if not flagged:
            self.stdout.write(
                self.style.SUCCESS(
                    f"No mismatches found across {records.count()} live insurance record(s)."
                )
            )
            return

        self.stdout.write(
            self.style.WARNING(
                f"Found {len(flagged)} live insurance record(s) with discount/payment mismatches "
                f"(out of {records.count()} total live records). Read-only report; no data changed.\n"
            )
        )

        for (
            record,
            total_premium,
            policy_discount,
            payment_discount_total,
            net_premium,
            total_paid,
            reasons,
        ) in flagged:
            expected_net = max(Decimal("0.00"), total_premium - payment_discount_total).quantize(
                Decimal("0.01")
            )
            diff = (payment_discount_total - policy_discount).quantize(Decimal("0.01"))
            overpaid = max(Decimal("0.00"), total_paid - net_premium).quantize(Decimal("0.01"))

            self.stdout.write(
                f"Record #{record.id} | Policy: {record.policy_number} | "
                f"Customer: {record.customer.name or record.customer.phone} | "
                f"Vehicle: {record.vehicle.vehicle_number}"
            )
            self.stdout.write(f"  Reasons: {', '.join(reasons)}")
            self.stdout.write(
                f"  Total Premium: ₹{total_premium:.2f} | "
                f"Policy Discount: ₹{policy_discount:.2f} | "
                f"Payment Discount Sum: ₹{payment_discount_total:.2f} (diff: ₹{diff:.2f})"
            )
            self.stdout.write(
                f"  Net Premium: ₹{net_premium:.2f} | "
                f"Total Paid: ₹{total_paid:.2f} | "
                f"Overpaid vs Net: ₹{overpaid:.2f} | "
                f"Current Status: {record.payment_status}"
            )

            live_payments = list(record.payments.all().order_by("payment_date", "id"))
            if live_payments:
                self.stdout.write("  Live payments:")
                for payment in live_payments:
                    self.stdout.write(
                        f"    - Payment #{payment.id} ({payment.payment_date}, {payment.payment_method}): "
                        f"amount=₹{payment.amount:.2f}, discount=₹{payment.discount:.2f}"
                    )
            else:
                self.stdout.write("  Live payments: none")

            if policy_discount < payment_discount_total and total_paid <= expected_net:
                self.stdout.write(
                    f"  Proposed correction: set record #{record.id}.discount = ₹{payment_discount_total:.2f} "
                    f"(matches payment discounts; net premium becomes ₹{expected_net:.2f}, "
                    f"outstanding becomes ₹{max(Decimal('0.00'), expected_net - total_paid):.2f})."
                )
            elif policy_discount > payment_discount_total:
                self.stdout.write(
                    f"  Proposed correction: review manually — policy discount (₹{policy_discount:.2f}) "
                    f"exceeds payment discount sum (₹{payment_discount_total:.2f}); "
                    "confirm whether discount was granted upfront without a payment discount or needs reduction."
                )
            else:
                self.stdout.write(
                    "  Proposed correction: review manually — total paid exceeds net premium even after "
                    f"comparing with payment discount sum (₹{payment_discount_total:.2f})."
                )
            self.stdout.write("")
