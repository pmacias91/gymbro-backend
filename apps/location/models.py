from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from common.models import TimestampedModel


class Country(TimestampedModel):
    name = models.CharField(max_length=120)
    iso_code = models.CharField(
        max_length=2, unique=True, validators=[RegexValidator(r"^[A-Z]{2}$")]
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "countries"
        ordering = ["name", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(iso_code__regex=r"^[A-Z]{2}$"), name="country_iso_alpha2"
            )
        ]

    def __str__(self):
        return self.name


class City(TimestampedModel):
    country = models.ForeignKey(Country, on_delete=models.PROTECT, related_name="cities")
    name = models.CharField(max_length=120)
    region = models.CharField(max_length=120, blank=True)
    province = models.CharField(max_length=120, blank=True)
    external_code = models.CharField(max_length=80, blank=True)

    class Meta:
        verbose_name_plural = "cities"
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(
                "country",
                Lower("name"),
                Lower("region"),
                Lower("province"),
                name="city_location_unique",
            ),
            models.UniqueConstraint(
                fields=["country", "external_code"],
                condition=~Q(external_code=""),
                name="city_country_external_unique",
            ),
        ]

    def __str__(self):
        return f"{self.name}, {self.country}"
