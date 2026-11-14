from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.accounts.models import AuthSession


class Command(BaseCommand):
    help = "Delete expired JWT families after the retention period; active sessions are preserved."

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=settings.AUTH_SESSION_RETENTION_DAYS)
        deleted, _ = AuthSession.objects.filter(expires_at__lte=cutoff).delete()
        self.stdout.write(f"Deleted {deleted} expired auth sessions.")
