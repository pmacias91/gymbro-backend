from django.core.management.base import BaseCommand

from apps.accounts.email_retention import purge_expired_email_records


class Command(BaseCommand):
    help = "Delete expired mailbox proofs/outbox after 24h, and expired rate budgets."

    def handle(self, *args, **options):
        """Manually purge expired email challenges and rate-limit records."""
        count = purge_expired_email_records()
        self.stdout.write(f"Removed {count} expired proof/outbox records.")
