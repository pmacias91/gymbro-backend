"""Queued email delivery with short SQLite leases and bounded retries."""

import logging
import math
import uuid
from datetime import timedelta

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from .choices import EmailChallengePurposeChoices
from .email_flows import email_code_cipher, email_code_digest
from .models import AuthEmail

logger = logging.getLogger(__name__)


def deliver_next_auth_email():
    """Lease queued mail, then send outside the transaction; retry expected delivery errors."""
    now = timezone.now()
    with transaction.atomic():
        message = (
            AuthEmail.objects.select_related("challenge")
            .filter(delivered_at__isnull=True, failed_at__isnull=True, available_at__lte=now)
            .filter(Q(lease_until__isnull=True) | Q(lease_until__lte=now))
            .order_by("available_at", "pk")
            .first()
        )
        if not message:
            return False
        challenge = message.challenge
        if challenge.expires_at <= now or challenge.verified_at or not message.encrypted_code:
            message.failed_at = now
            message.encrypted_code = ""
            message.save(update_fields=["failed_at", "encrypted_code"])
            return True
        message.lease_id = uuid.uuid4()
        message.lease_until = now + timedelta(seconds=60)
        message.attempts += 1
        message.save(update_fields=["lease_id", "lease_until", "attempts"])
    try:
        code = email_code_cipher().decrypt(message.encrypted_code.encode()).decode()
        # Skip superseded codes, even if this worker already holds a lease.
        challenge.refresh_from_db()
        if (
            challenge.code_digest != email_code_digest(challenge, code)
            or challenge.verified_at
            or challenge.expires_at <= timezone.now()
        ):
            AuthEmail.objects.filter(pk=message.pk, lease_id=message.lease_id).update(
                failed_at=timezone.now(), encrypted_code="", lease_until=None, lease_id=None
            )
            return True
        recovery = challenge.purpose == EmailChallengePurposeChoices.RESET
        context = {
            "code": code,
            "recovery": recovery,
            "title": "A fresh start." if recovery else "Your circle starts here.",
            "subject": "Reset your Fylko password" if recovery else "Verify your Fylko email",
            "minutes": max(
                1, math.ceil((challenge.expires_at - timezone.now()).total_seconds() / 60)
            ),
        }
        mail = EmailMultiAlternatives(
            context["subject"],
            render_to_string("accounts/email_code.txt", context),
            settings.DEFAULT_FROM_EMAIL,
            [challenge.email],
            headers={"Message-ID": f"<{message.pk}@example.com>"},
        )
        mail.attach_alternative(render_to_string("accounts/email_code.html", context), "text/html")
        if mail.send() != 1:
            raise OSError("SMTP did not accept message")
    except (OSError, InvalidToken) as exc:
        # Log only the error category and message ID; SMTP errors may contain private data.
        permanent = (
            isinstance(exc, InvalidToken)
            or message.attempts >= settings.AUTH_EMAIL_OUTBOX_MAX_ATTEMPTS
        )
        AuthEmail.objects.filter(
            pk=message.pk,
            lease_id=message.lease_id,
            failed_at__isnull=True,
            delivered_at__isnull=True,
        ).update(
            lease_id=None,
            lease_until=None,
            available_at=timezone.now() + timedelta(seconds=min(120, 5 * 2**message.attempts)),
            failed_at=timezone.now() if permanent else None,
            encrypted_code="" if permanent else message.encrypted_code,
        )
        logger.warning("auth_email_delivery_failed id=%s type=%s", message.pk, type(exc).__name__)
        return True
    AuthEmail.objects.filter(
        pk=message.pk, lease_id=message.lease_id, failed_at__isnull=True, delivered_at__isnull=True
    ).update(delivered_at=timezone.now(), encrypted_code="", lease_until=None, lease_id=None)
    logger.info("auth_email_delivered id=%s", message.pk)
    return True
