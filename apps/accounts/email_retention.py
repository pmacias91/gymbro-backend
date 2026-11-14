from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import AuthRateBucket, EmailChallenge


def purge_expired_email_records():
    """Delete old challenges and expired counters in short transactional batches."""
    now = timezone.now()
    removed = 0
    for model, cutoff in (
        (EmailChallenge, now - timedelta(days=1)),
        (AuthRateBucket, now),
    ):
        while True:
            with transaction.atomic():
                identifiers = list(
                    model.objects.filter(expires_at__lt=cutoff)
                    .order_by("pk")
                    .values_list("pk", flat=True)[:1000]
                )
                if not identifiers:
                    break
                count, _ = model.objects.filter(pk__in=identifiers).delete()
                removed += count
    return removed
