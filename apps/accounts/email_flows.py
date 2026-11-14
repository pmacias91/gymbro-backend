"""Email verification with shared rate limits.

Call outside ATOMIC_REQUESTS so failed-attempt counters survive errors."""

import base64
import hmac
import secrets
from datetime import timedelta

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException

from .choices import EmailChallengePurposeChoices, RevocationReasonChoices, TransportChoices
from .models import AuthEmail, AuthRateBucket, AuthSession, EmailChallenge, User
from .session_devices import client_ip
from .sessions import create_auth_session


class EmailFlowError(APIException):
    """Return registration or recovery errors with a stable client-facing code."""

    status_code = 400

    def __init__(self, code, detail, *, status=400, retry_after=None):
        self.status_code = status
        payload = {"code": code, "detail": detail}
        if retry_after is not None:
            payload["retry_after"] = retry_after
            self.wait = retry_after
        super().__init__(payload)


def hash_email_flow_secret(value, *, purpose):
    """Protect a value with HMAC using a separate key for each purpose."""
    return salted_hmac(f"fylko.email.{purpose}.v1", value, algorithm="sha256").hexdigest()


def email_code_cipher():
    """Return the cipher that protects codes while they await delivery."""
    key = salted_hmac("fylko.email.outbox.encryption.v1", "key", algorithm="sha256").digest()
    return Fernet(base64.urlsafe_b64encode(key))


def email_code_digest(challenge, code):
    """Bind code verification to its challenge and purpose."""
    return hash_email_flow_secret(f"{challenge.pk}:{challenge.purpose}:{code}", purpose="code")


def _email_rate_limit_error(retry_after_seconds):
    """Build a 429 error with the number of seconds the client must wait."""
    return EmailFlowError(
        "rate_limited",
        "Please wait before trying again.",
        status=429,
        retry_after=retry_after_seconds,
    )


def _enforce_email_rate_limits(*, request, email=None, operation="send"):
    """Commit shared rate-limit consumption before running the requested operation."""
    now = timezone.now()
    window_seconds = 3600
    window_id = int(now.timestamp()) // window_seconds
    window_ends_at = timezone.datetime.fromtimestamp(
        (window_id + 1) * window_seconds, tz=now.tzinfo
    )
    request_ip = client_ip(request) or "unknown"
    if operation == "send":
        source_limits = [
            ("global", "all", settings.AUTH_EMAIL_SEND_GLOBAL_HOUR),
            ("ip", request_ip, settings.AUTH_EMAIL_SEND_PER_IP_HOUR),
        ]
        email_hourly_limit = settings.AUTH_EMAIL_SEND_PER_EMAIL_HOUR
    else:
        source_limits = [("ip", request_ip, settings.AUTH_EMAIL_VERIFY_PER_IP_HOUR)]
        email_hourly_limit = settings.AUTH_EMAIL_VERIFY_PER_EMAIL_HOUR
    limit_exceeded = False
    retry_after_seconds = max(1, int((window_ends_at - now).total_seconds()))
    with transaction.atomic():
        rate_buckets = []
        # Check source budgets first to prevent unbounded destination counters.
        for scope, value, hourly_limit in source_limits:
            bucket_key = f"{operation}:{window_id}:" + hash_email_flow_secret(
                f"{scope}:{value}", purpose="budget"
            )
            bucket, _ = AuthRateBucket.objects.get_or_create(
                key=bucket_key, defaults={"expires_at": window_ends_at}
            )
            rate_buckets.append(bucket)
            if bucket.count >= hourly_limit:
                limit_exceeded = True
                break
        send_cooldown = None
        if not limit_exceeded and operation == "send" and email:
            cooldown_key = "send-cooldown:" + hash_email_flow_secret(email, purpose="budget")
            send_cooldown, _ = AuthRateBucket.objects.get_or_create(
                key=cooldown_key, defaults={"expires_at": now}
            )
            if send_cooldown.expires_at > now:
                limit_exceeded = True
                retry_after_seconds = max(
                    1, int((send_cooldown.expires_at - now).total_seconds()) + 1
                )
        if not limit_exceeded and email:
            bucket_key = f"{operation}:{window_id}:" + hash_email_flow_secret(
                f"email:{email}", purpose="budget"
            )
            bucket, _ = AuthRateBucket.objects.get_or_create(
                key=bucket_key, defaults={"expires_at": window_ends_at}
            )
            rate_buckets.append(bucket)
            limit_exceeded = bucket.count >= email_hourly_limit
        if not limit_exceeded:
            if send_cooldown:
                send_cooldown.expires_at = now + timedelta(
                    seconds=settings.AUTH_EMAIL_RESEND_SECONDS
                )
                send_cooldown.save(update_fields=["expires_at"])
            for bucket in rate_buckets:
                bucket.count += 1
                bucket.save(update_fields=["count"])
    if limit_exceeded:
        raise _email_rate_limit_error(retry_after_seconds)


def email_challenge_response(challenge):
    """Expose the challenge ID and deadlines without returning codes or grants."""
    return {
        "challenge_id": str(challenge.pk),
        "expires_at": challenge.expires_at.isoformat(),
        "resend_at": challenge.resend_at.isoformat(),
        "server_time": timezone.now().isoformat(),
    }


def _enqueue_email_code(challenge):
    """Queue a new encrypted code and cancel earlier pending deliveries."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    challenge.code_digest = email_code_digest(challenge, code)
    challenge.save(update_fields=["code_digest", "resend_at"])
    # Cancel queued older codes; in-flight mail may still arrive but is no longer valid.
    AuthEmail.objects.filter(challenge=challenge, delivered_at__isnull=True).update(
        encrypted_code="", failed_at=timezone.now()
    )
    AuthEmail.objects.create(
        challenge=challenge, encrypted_code=email_code_cipher().encrypt(code.encode()).decode()
    )


def start_email_challenge(*, request, email, purpose):
    """Create a challenge and queue its code without creating a user account."""
    _enforce_email_rate_limits(request=request, email=email)
    now = timezone.now()
    with transaction.atomic():
        challenge = EmailChallenge.objects.create(
            email=email,
            purpose=purpose,
            code_digest="",
            expires_at=now + timedelta(seconds=settings.AUTH_EMAIL_CODE_SECONDS),
            resend_at=now + timedelta(seconds=settings.AUTH_EMAIL_RESEND_SECONDS),
        )
        # Uniform HTTP contract; unknown reset destinations never receive a code.
        if (
            purpose == EmailChallengePurposeChoices.REGISTER
            or User.objects.filter(email=email, is_active=True).exists()
        ):
            _enqueue_email_code(challenge)
        else:
            challenge.code_digest = hash_email_flow_secret(
                secrets.token_urlsafe(32), purpose="dummy"
            )
            challenge.save(update_fields=["code_digest"])
    return email_challenge_response(challenge)


def _get_email_challenge_error(challenge, purpose, now):
    """Detect missing, wrong-purpose, expired, consumed or exhausted challenges."""
    if not challenge or challenge.purpose != purpose:
        return EmailFlowError("challenge_invalid", "This code cannot be used. Request a new one.")
    if challenge.verified_at or challenge.consumed_at:
        return EmailFlowError("challenge_invalid", "This code has already been used.")
    if challenge.attempts >= settings.AUTH_EMAIL_MAX_ATTEMPTS:
        return EmailFlowError("verification_locked", "Too many attempts. Request a new code.")
    if challenge.expires_at <= now:
        return EmailFlowError("challenge_expired", "This code has expired. Request a new one.")
    return None


def resend_email_challenge(*, request, challenge_id, purpose):
    """Replace the code within cooldowns and rate limits without resetting attempts."""
    preliminary = EmailChallenge.objects.filter(pk=challenge_id, purpose=purpose).first()
    preliminary_error = _get_email_challenge_error(preliminary, purpose, timezone.now())
    if preliminary_error:
        raise preliminary_error
    _enforce_email_rate_limits(request=request, email=preliminary.email)
    with transaction.atomic():
        challenge = EmailChallenge.objects.filter(pk=challenge_id).first()
        now = timezone.now()
        error = _get_email_challenge_error(challenge, purpose, now)
        if not error and challenge.resend_at > now:
            error = _email_rate_limit_error(
                max(1, int((challenge.resend_at - now).total_seconds()) + 1)
            )
        if not error:
            challenge.resend_at = now + timedelta(seconds=settings.AUTH_EMAIL_RESEND_SECONDS)
            if (
                purpose == EmailChallengePurposeChoices.REGISTER
                or User.objects.filter(email=challenge.email, is_active=True).exists()
            ):
                _enqueue_email_code(challenge)
            else:
                challenge.save(update_fields=["resend_at"])
    if error:
        raise error
    return email_challenge_response(challenge)


def verify_email_challenge(*, request, challenge_id, code, purpose):
    """Verify once and issue a grant; commit failed attempts before raising errors."""
    preliminary = EmailChallenge.objects.filter(pk=challenge_id, purpose=purpose).first()
    _enforce_email_rate_limits(
        request=request, email=preliminary.email if preliminary else None, operation="verify"
    )
    result = None
    with transaction.atomic():
        challenge = EmailChallenge.objects.filter(pk=challenge_id).first()
        now = timezone.now()
        error = _get_email_challenge_error(challenge, purpose, now)
        if not error:
            challenge.attempts += 1
            if not hmac.compare_digest(challenge.code_digest, email_code_digest(challenge, code)):
                error = EmailFlowError("challenge_invalid", "That code is not correct. Try again.")
                if challenge.attempts >= settings.AUTH_EMAIL_MAX_ATTEMPTS:
                    error = EmailFlowError(
                        "verification_locked", "Too many attempts. Request a new code."
                    )
                challenge.save(update_fields=["attempts"])
            else:
                user = User.objects.filter(email=challenge.email).first()
                if user and not user.is_active:
                    error = EmailFlowError(
                        "challenge_invalid", "Unable to continue with this account."
                    )
                elif purpose == EmailChallengePurposeChoices.RESET and not user:
                    error = EmailFlowError("challenge_invalid", "This code cannot be used.")
                else:
                    challenge.verified_at = now
                    challenge.code_digest = ""
                    result = {"email": challenge.email}
                    if (
                        purpose == EmailChallengePurposeChoices.REGISTER
                        and user
                        and user.email_verified_at is not None
                    ):
                        challenge.consumed_at = now
                        result["action"] = "SIGN_IN"
                    else:
                        grant = secrets.token_urlsafe(32)
                        challenge.grant_digest = hash_email_flow_secret(grant, purpose="grant")
                        challenge.grant_expires_at = now + timedelta(
                            seconds=settings.AUTH_EMAIL_GRANT_SECONDS
                        )
                        if user:
                            challenge.subject_id = user.pk
                            challenge.credential_digest = hash_email_flow_secret(
                                user.password, purpose="credential"
                            )
                        result.update(
                            grant=grant,
                            grant_expires_at=challenge.grant_expires_at.isoformat(),
                        )
                        if purpose == EmailChallengePurposeChoices.REGISTER:
                            result["action"] = "CREATE_PASSWORD"
                    challenge.save()
                    AuthEmail.objects.filter(challenge=challenge, delivered_at__isnull=True).update(
                        encrypted_code="", failed_at=now
                    )
    if error:
        raise error
    return result


def _get_verified_email_challenge(grant, purpose):
    """Validate an unconsumed grant for the expected purpose inside a write transaction."""
    challenge = EmailChallenge.objects.filter(
        grant_digest=hash_email_flow_secret(grant, purpose="grant"), purpose=purpose
    ).first()
    if (
        not challenge
        or not challenge.verified_at
        or not challenge.grant_expires_at
        or challenge.grant_expires_at <= timezone.now()
    ):
        raise EmailFlowError(
            "grant_expired", "Your verification has expired. Verify your email again."
        )
    if challenge.consumed_at:
        raise EmailFlowError("registration_completed", "This verification has already been used.")
    return challenge


def _validate_new_password(password, email):
    """Apply Django password validators with the user email as context."""
    try:
        validate_password(password, user=User(email=email))
    except DjangoValidationError as exc:
        raise EmailFlowError("password_invalid", " ".join(exc.messages)) from None


def complete_registration(*, request, grant, password, transport=TransportChoices.BEARER, **device):
    """Consume a grant, set a new password and open a session atomically."""
    _enforce_email_rate_limits(request=request, operation="complete")
    with transaction.atomic():
        challenge = _get_verified_email_challenge(grant, EmailChallengePurposeChoices.REGISTER)
        _validate_new_password(password, challenge.email)
        user = User.objects.filter(email=challenge.email).first()
        if user:
            if (
                user.email_verified_at is not None
                or not user.is_active
                or user.pk != challenge.subject_id
            ):
                raise EmailFlowError(
                    "registration_completed", "An account is ready. Please sign in.", status=409
                )
            if not hmac.compare_digest(
                challenge.credential_digest,
                hash_email_flow_secret(user.password, purpose="credential"),
            ):
                raise EmailFlowError(
                    "grant_expired", "This verification is no longer valid. Start again."
                )
            # Claim legacy accounts with a new password; never activate their old credentials.
            _revoke_all_sessions(user)
            user.set_password(password)
            user.email_verified_at = timezone.now()
            user.save(update_fields=["password", "email_verified_at"])
        else:
            if challenge.subject_id is not None:
                raise EmailFlowError(
                    "grant_expired", "This verification is no longer valid. Start again."
                )
            try:
                with transaction.atomic():
                    user = User.objects.create_user(
                        email=challenge.email, password=password, email_verified_at=timezone.now()
                    )
            except IntegrityError:
                # Concurrent enrollments must never replace another credential.
                raise EmailFlowError(
                    "registration_completed", "An account is ready. Please sign in.", status=409
                ) from None
        issued = create_auth_session(user=user, transport=transport, request=request, **device)
        challenge.consumed_at = timezone.now()
        challenge.save(update_fields=["consumed_at"])
    return issued


def _revoke_all_sessions(user):
    """Revoke active sessions before replacing the user password in the same transaction."""
    AuthSession.objects.filter(user=user, revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revocation_reason=RevocationReasonChoices.PASSWORD_RESET
    )


def complete_password_reset(*, request, grant, password):
    """Reset the password, revoke prior sessions and consume the grant once."""
    _enforce_email_rate_limits(request=request, operation="complete")
    with transaction.atomic():
        challenge = _get_verified_email_challenge(grant, EmailChallengePurposeChoices.RESET)
        _validate_new_password(password, challenge.email)
        user = User.objects.filter(email=challenge.email, is_active=True).first()
        if (
            not user
            or user.pk != challenge.subject_id
            or not hmac.compare_digest(
                challenge.credential_digest,
                hash_email_flow_secret(user.password, purpose="credential"),
            )
        ):
            raise EmailFlowError(
                "grant_expired", "This verification is no longer valid. Start again."
            )
        # Revoke session families explicitly to close password-change races.
        _revoke_all_sessions(user)
        user.set_password(password)
        user.email_verified_at = user.email_verified_at or timezone.now()
        user.save(update_fields=["password", "email_verified_at"])
        challenge.consumed_at = timezone.now()
        challenge.save(update_fields=["consumed_at"])
