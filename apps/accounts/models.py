import uuid

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from .choices import (
    ClientTypeChoices,
    DeviceTypeChoices,
    EmailChallengePurposeChoices,
    ExperienceLevelChoices,
    GenderChoices,
    RevocationReasonChoices,
    TransportChoices,
)


class UserManager(BaseUserManager):
    use_in_migrations = True

    @classmethod
    def normalize_email(cls, email):
        # Product policy: the complete email is case insensitive.
        return super().normalize_email(email.strip()).lower()

    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("Email is required")
        user = self.model(email=self.normalize_email(email), **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)
        if not all(extra_fields.get(flag) for flag in ("is_staff", "is_superuser", "is_active")):
            raise ValueError("Superusers must be active staff with superuser permissions")
        return self.create_user(email, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    gender = models.CharField(max_length=20, choices=GenderChoices.choices, blank=True, default="")
    first_name = models.CharField(max_length=60, blank=True, default="")
    date_of_birth = models.DateField(null=True, blank=True)
    city = models.ForeignKey(
        "location.City", on_delete=models.PROTECT, null=True, blank=True, related_name="users"
    )
    experience_level = models.CharField(
        max_length=11, choices=ExperienceLevelChoices.choices, blank=True, default=""
    )
    email = models.EmailField(unique=True)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)
    email_verified_at = models.DateTimeField(null=True, blank=True, editable=False)

    objects = UserManager()
    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("email"), name="accounts_user_email_ci_unique")
        ]

    def save(self, *args, **kwargs):
        self.email = UserManager.normalize_email(self.email)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.email

    @property
    def is_profile_complete(self) -> bool:
        """Derive mobile profile completion from stored fields without duplicating state."""
        return bool(self.first_name and self.date_of_birth and self.gender and self.city_id)


class AuthSession(models.Model):
    """A revocable JWT family shared by access and rotated refresh tokens."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="auth_sessions")
    installation_id = models.UUIDField(null=True, blank=True, editable=False)
    transport = models.CharField(max_length=6, choices=TransportChoices.choices)
    client_type = models.CharField(
        max_length=7, choices=ClientTypeChoices.choices, default=ClientTypeChoices.UNKNOWN
    )
    user_agent = models.CharField(max_length=512, blank=True, default="")
    device_type = models.CharField(
        max_length=7, choices=DeviceTypeChoices.choices, default=DeviceTypeChoices.UNKNOWN
    )
    browser = models.CharField(max_length=100, blank=True, default="")
    os = models.CharField(max_length=100, blank=True, default="")
    browser_version = models.CharField(max_length=100, blank=True, default="")
    os_version = models.CharField(max_length=100, blank=True, default="")
    device_model = models.CharField(max_length=100, blank=True, default="")
    device_brand = models.CharField(max_length=100, blank=True, default="")
    app_version = models.CharField(max_length=50, blank=True, default="")
    app_build = models.CharField(max_length=50, blank=True, default="")
    time_zone = models.CharField(max_length=100, blank=True, default="")
    locale = models.CharField(max_length=35, blank=True, default="")
    is_emulator = models.BooleanField(null=True, blank=True)
    created_ip = models.GenericIPAddressField(null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_refreshed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True, editable=False)
    revocation_reason = models.CharField(
        max_length=20,
        blank=True,
        default="",
        choices=RevocationReasonChoices.choices,
        editable=False,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "transport", "installation_id"),
                condition=models.Q(installation_id__isnull=False, revoked_at__isnull=True),
                name="accounts_installation_one_live_session",
            ),
            models.CheckConstraint(
                condition=models.Q(transport__in=TransportChoices.values),
                name="accounts_authsession_transport_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(client_type__in=ClientTypeChoices.values),
                name="accounts_authsession_client_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(device_type__in=DeviceTypeChoices.values),
                name="accounts_authsession_device_valid",
            ),
        ]


class EmailChallenge(models.Model):
    """Email proof and a single-use registration or reset grant bound to account credentials."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField()
    purpose = models.CharField(max_length=8, choices=EmailChallengePurposeChoices.choices)
    code_digest = models.CharField(max_length=64)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(db_index=True)
    resend_at = models.DateTimeField()
    verified_at = models.DateTimeField(null=True, blank=True)
    grant_digest = models.CharField(max_length=64, blank=True, unique=True, null=True)
    grant_expires_at = models.DateTimeField(null=True, blank=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    # Password changes invalidate earlier reset grants.
    credential_digest = models.CharField(max_length=64, blank=True)
    # Snapshot identity so recreated accounts cannot inherit pending grants.
    subject_id = models.UUIDField(null=True, blank=True)


class AuthRateBucket(models.Model):
    """Shared email-flow counters and cooldowns, keyed by HMAC; expired entries are purged."""

    key = models.CharField(max_length=128, primary_key=True)
    count = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)


class AuthEmail(models.Model):
    """Queued encrypted email; stored with its challenge and leased for delivery retries."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    challenge = models.ForeignKey(EmailChallenge, on_delete=models.CASCADE)
    encrypted_code = models.TextField()
    created_at = models.DateTimeField(default=timezone.now)
    available_at = models.DateTimeField(default=timezone.now, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    delivered_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    lease_id = models.UUIDField(null=True, blank=True)
