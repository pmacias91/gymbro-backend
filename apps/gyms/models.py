from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from common.models import TimestampedModel

from .choices import AccessTypeChoices, GymImportResultChoices


class GymChain(TimestampedModel):
    """Brand operating several gyms; gyms without a chain are independent."""

    name = models.CharField(max_length=120)

    class Meta:
        ordering = ["name", "id"]
        constraints = [models.UniqueConstraint(Lower("name"), name="gym_chain_name_unique")]

    def __str__(self):
        return self.name


class Gym(TimestampedModel):
    city = models.ForeignKey("location.City", on_delete=models.PROTECT, related_name="gyms")
    chain = models.ForeignKey(
        GymChain, on_delete=models.PROTECT, null=True, blank=True, related_name="gyms"
    )
    name = models.CharField(max_length=120)
    address = models.CharField(max_length=200, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    external_code = models.CharField(max_length=80, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(
                "city",
                Lower("name"),
                Lower("address"),
                name="gym_city_location_unique",
            ),
            models.UniqueConstraint(
                fields=["city", "external_code"],
                condition=~Q(external_code=""),
                name="gym_city_external_unique",
            ),
        ]

    def __str__(self):
        return f"{self.name}, {self.city}"


class GymMembership(TimestampedModel):
    """Link an account to a gym it trains at; one live membership per user and gym."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="gym_memberships"
    )
    gym = models.ForeignKey(Gym, on_delete=models.PROTECT, related_name="memberships")
    # Blank for unspecified or legacy access types.
    access_type = models.CharField(
        max_length=10, choices=AccessTypeChoices.choices, blank=True, default=""
    )

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["user", "gym"], name="gym_membership_user_gym_unique"),
            models.CheckConstraint(
                condition=models.Q(access_type__in=[*AccessTypeChoices.values, ""]),
                name="gym_membership_access_type_valid",
            ),
        ]

    def __str__(self):
        return f"{self.user} @ {self.gym}"


class GymImport(TimestampedModel):
    """Import history excluding previews; uploader and city snapshots survive deletion."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="gym_imports",
    )
    user_email = models.EmailField(blank=True)
    city = models.ForeignKey(
        "location.City",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="gym_imports",
    )
    city_name = models.CharField(max_length=120, blank=True)
    file_name = models.CharField(max_length=255, blank=True)
    file_size = models.PositiveIntegerField(default=0)
    file_sha256 = models.CharField(max_length=64, blank=True)
    result = models.CharField(max_length=10, choices=GymImportResultChoices.choices)
    total_rows = models.PositiveIntegerField(default=0)
    created_count = models.PositiveIntegerField(default=0)
    updated_count = models.PositiveIntegerField(default=0)
    duplicate_count = models.PositiveIntegerField(default=0)
    invalid_count = models.PositiveIntegerField(default=0)
    # [{"line": int | None, "field": str | None, "message": str}]; line None: the whole file.
    errors = models.JSONField(default=list, blank=True)
    # [{"line": int, "message": str}]
    warnings = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(result__in=GymImportResultChoices.values),
                name="gym_import_result_valid",
            ),
        ]

    def __str__(self):
        return f"{self.file_name or 'Import'} ({self.get_result_display()})"
