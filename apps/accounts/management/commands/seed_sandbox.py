from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.gyms.models import Gym, GymChain
from apps.location.models import City, Country

SANDBOX_PASSWORD = "TestPassword123!"


class Command(BaseCommand):
    help = "Create sample locations, chains, a gym and verified accounts; preserve existing data."

    @transaction.atomic
    def handle(self, *args, **options):
        """Create sample locations, gyms and accounts without modifying existing records."""
        if settings.SETTINGS_MODULE != "config.settings.local":
            raise CommandError("Sample data requires local settings.")
        country, _ = Country.objects.get_or_create(iso_code="ES", defaults={"name": "Spain"})
        city, _ = City.objects.get_or_create(
            country=country,
            name__iexact="Test City 1",
            defaults={
                "name": "Test City 1",
                "region": "Test Region",
                "province": "Test Province",
            },
        )
        created_chains = 0
        for name in ("Chain A", "Chain B", "Chain C", "Chain D"):
            _, created = GymChain.objects.get_or_create(name__iexact=name, defaults={"name": name})
            created_chains += created
        gym, _ = Gym.objects.get_or_create(
            city=city, name="Test Gym", defaults={"address": "1 Test Street"}
        )
        created_users = 0
        for email, is_admin in (
            ("user@example.com", False),
            ("user2@example.com", False),
            ("admin@example.com", True),
        ):
            _, created = User.objects.get_or_create(
                email=email,
                defaults={
                    "password": make_password(SANDBOX_PASSWORD),
                    "email_verified_at": timezone.now(),
                    "is_staff": is_admin,
                    "is_superuser": is_admin,
                },
            )
            created_users += created
        self.stdout.write(
            self.style.SUCCESS(
                f"Created {created_users} accounts and {created_chains} chains; "
                f"Test City 1 ID: {city.pk}; gym ID: {gym.pk}"
            )
        )
