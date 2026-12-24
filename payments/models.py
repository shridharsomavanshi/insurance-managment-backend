from config.soft_delete import SoftDeleteModel
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Payment(SoftDeleteModel):
    insurance_record = models.ForeignKey(
        "insurance.InsuranceRecord",
        on_delete=models.CASCADE,
        related_name="payments",
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    discount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Discount granted in this transaction",
    )
    payment_method = models.CharField(max_length=50, default="Cash")
    payment_date = models.DateField(default=timezone.localdate)
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "objects"
        base_manager_name = "all_objects"
        ordering = ["-payment_date", "-created_at"]
        verbose_name = "Payment"
        verbose_name_plural = "Payments"

    def clean(self):
        super().clean()
        try:
            amt = Decimal(str(self.amount)) if self.amount is not None else Decimal("0.00")
        except Exception:
            amt = Decimal("0.00")
        try:
            disc = Decimal(str(self.discount)) if self.discount is not None else Decimal("0.00")
        except Exception:
            disc = Decimal("0.00")

        if amt < Decimal("0.00"):
            raise ValidationError({"amount": "Payment amount cannot be negative."})
        if disc < Decimal("0.00"):
            raise ValidationError({"discount": "Discount cannot be negative."})
        if amt <= Decimal("0.00") and disc <= Decimal("0.00"):
            raise ValidationError({"amount": "Payment amount or discount must be greater than zero."})

        if self.insurance_record_id:
            record = self.insurance_record
            total_prem = Decimal(str(record.total_premium)) if record.total_premium is not None else Decimal("0.00")
            other_payments = record.payments.exclude(pk=self.pk) if self.pk else record.payments.all()
            other_paid = other_payments.aggregate(total=models.Sum("amount"))["total"] or Decimal("0.00")
            other_discount = other_payments.aggregate(total=models.Sum("discount"))["total"] or Decimal("0.00")
            policy_only_discount = Decimal("0.00")
            if self.pk:
                old_discount = (
                    type(self).all_objects.filter(pk=self.pk).values_list("discount", flat=True).first()
                    or Decimal("0.00")
                )
                record_discount = Decimal(str(record.discount)) if record.discount is not None else Decimal("0.00")
                policy_only_discount = max(Decimal("0.00"), record_discount - (other_discount + old_discount))
            remaining = max(Decimal("0.00"), total_prem - other_paid - other_discount - policy_only_discount)
            if (amt + disc) > remaining:
                raise ValidationError({
                    "amount": f"Payment amount (₹{amt:.2f}) plus discount (₹{disc:.2f}) exceeds the remaining balance (₹{remaining:.2f})."
                })

    def _invalidate_parent_payment_cache(self, cached_record=None):
        if cached_record is None:
            cached_record = self._state.fields_cache.get("insurance_record")
        if cached_record is not None and hasattr(cached_record, "invalidate_payment_cache"):
            cached_record.invalidate_payment_cache()

    def save(self, *args, **kwargs):
        self.clean()
        cached_record = self._state.fields_cache.get("insurance_record")
        super().save(*args, **kwargs)
        self._invalidate_parent_payment_cache(cached_record)

    def delete(self, using=None, keep_parents=False):
        cached_record = self._state.fields_cache.get("insurance_record")
        result = super().delete(using=using, keep_parents=keep_parents)
        self._invalidate_parent_payment_cache(cached_record)
        return result

    def restore(self, using=None):
        cached_record = self._state.fields_cache.get("insurance_record")
        result = super().restore(using=using)
        self._invalidate_parent_payment_cache(cached_record)
        return result

    def __str__(self):
        return f"Payment #{self.id} - {self.amount} ({self.payment_method}) for Record #{self.insurance_record_id}"

    @property
    def status(self) -> str:
        if self.insurance_record_id:
            try:
                return self.insurance_record.payment_status
            except Exception:
                pass
        return "PAID"
