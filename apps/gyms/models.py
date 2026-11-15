from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from common.models import TimestampedModel

from .choices import AccessTypeChoices, GymImportResultChoices


class GymChain(TimestampedModel):
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True)
    website_url = models.URLField(max_length=500, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name", "id"]

    def __str__(self):
        return self.name


class Gym(TimestampedModel):
    chain = models.ForeignKey(
        GymChain, null=True, blank=True, on_delete=models.PROTECT, related_name="gyms"
    )
    city = models.ForeignKey("location.City", on_delete=models.PROTECT, related_name="gyms")
    name = models.CharField(max_length=180)
    slug = models.SlugField(max_length=180, unique=True)
    address = models.CharField(max_length=255)
    postal_code = models.CharField(max_length=20, blank=True)
    website_url = models.URLField(max_length=500, blank=True)
    latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)],
    )
    longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)],
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name", "id"]
        indexes = [
            models.Index(fields=["city", "chain", "is_active"], name="gym_city_chain_active")
        ]
        constraints = [
            models.UniqueConstraint(
                "city",
                Lower("name"),
                Lower("address"),
                name="gym_location_unique",
            ),
            models.CheckConstraint(
                condition=Q(latitude__isnull=True) | Q(latitude__gte=-90, latitude__lte=90),
                name="gym_latitude_range",
            ),
            models.CheckConstraint(
                condition=Q(longitude__isnull=True) | Q(longitude__gte=-180, longitude__lte=180),
                name="gym_longitude_range",
            ),
            models.CheckConstraint(
                condition=Q(latitude__isnull=True, longitude__isnull=True)
                | Q(latitude__isnull=False, longitude__isnull=False),
                name="gym_coordinate_pair",
            ),
        ]

    def __str__(self):
        return self.name


class UserGym(TimestampedModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="user_gyms"
    )
    gym = models.ForeignKey(Gym, on_delete=models.PROTECT, related_name="user_gyms")
    access_type = models.CharField(max_length=20, choices=AccessTypeChoices.choices)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["user", "gym"], name="user_gym_unique"),
            models.CheckConstraint(
                condition=Q(access_type__in=AccessTypeChoices.values),
                name="user_gym_access_valid",
            ),
        ]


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
