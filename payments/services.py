from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce
from rest_framework.exceptions import ValidationError

from insurance.models import InsuranceRecord
from .models import Payment


def get_record_payment_totals(record_id, exclude_payment_id=None):
    """Return live (paid, discount) sums for a policy using a single SQL aggregate."""
    qs = Payment.objects.filter(
        insurance_record_id=record_id,
        deleted_at__isnull=True,
    )
    if exclude_payment_id is not None:
        qs = qs.exclude(pk=exclude_payment_id)
    totals = qs.aggregate(
        paid=Coalesce(Sum("amount"), Decimal("0.00")),
        discount=Coalesce(Sum("discount"), Decimal("0.00")),
    )
    return totals["paid"], totals["discount"]


@transaction.atomic
def create_payment_atomically(record_id, serializer, discount_amount):
    """
    Create a payment and keep InsuranceRecord.discount synchronized under a row lock.
    Returns (payment_instance, refreshed_record).
    """
    record = InsuranceRecord.objects.select_for_update().get(pk=record_id)
    pay_amount = serializer.validated_data.get("amount", Decimal("0.00")) or Decimal("0.00")

    total_prem = record.total_premium or Decimal("0.00")
    current_paid, _ = get_record_payment_totals(record.pk)
    current_discount = record.discount or Decimal("0.00")
    remaining_balance = max(Decimal("0.00"), total_prem - current_discount - current_paid)

    if (pay_amount + discount_amount) > remaining_balance:
        raise ValidationError({
            "amount": (
                f"Total payment (₹{pay_amount:.2f}) plus discount (₹{discount_amount:.2f}) "
                f"cannot exceed remaining balance (₹{remaining_balance:.2f})."
            )
        })

    payment_instance = serializer.save(insurance_record=record, discount=discount_amount)

    if discount_amount > Decimal("0.00"):
        record.discount = current_discount + discount_amount
        record.save(update_fields=["discount", "updated_at"])

    record = InsuranceRecord.objects.prefetch_related("payments").get(pk=record.pk)
    return payment_instance, record
