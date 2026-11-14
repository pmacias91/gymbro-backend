from django.db import models


class AccessTypeChoices(models.TextChoices):
    MEMBERSHIP = "MEMBERSHIP", "Membership"
    DAY_PASS = "DAY_PASS", "Day pass"


class GymImportResultChoices(models.TextChoices):
    SUCCEEDED = "SUCCEEDED", "Succeeded"
    FAILED = "FAILED", "Failed"
