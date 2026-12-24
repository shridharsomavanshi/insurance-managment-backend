from django.core.management.base import BaseCommand

from insurance.models import InsuranceRecord


class Command(BaseCommand):
    help = "Promote due scheduled renewals and retire their previous active policies."

    def handle(self, *args, **options):
        InsuranceRecord.activate_due_scheduled()
        self.stdout.write(
            self.style.SUCCESS("Due scheduled policies activated successfully.")
        )
