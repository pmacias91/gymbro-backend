from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from apps.gyms.management.commands.import_gyms import CATALOGUE_DIRECTORY
from apps.gyms.management.commands.import_gyms import Command as ImportCommand

LOCAL_PASSWORD = "TestPassword123!"
LOCAL_ACCOUNTS = (
    ("user@example.com", False, False),
    ("user2@example.com", False, False),
    ("staff@example.com", True, False),
    ("admin@example.com", True, True),
)


class Command(ImportCommand):
    help = "Create local verified accounts and the anonymous city-a catalogue atomically."
    default_chains = CATALOGUE_DIRECTORY / "gym_chains.csv"
    default_gyms = CATALOGUE_DIRECTORY / "gyms.csv"

    def handle(self, *args, **options):
        if settings.SETTINGS_MODULE != "config.settings.local":
            raise CommandError("This seed requires config.settings.local.")
        created_users = 0
        with transaction.atomic():
            users = get_user_model().objects
            for email, is_staff, is_superuser in LOCAL_ACCOUNTS:
                user = users.select_for_update().filter(email__iexact=email).first()
                if user is not None:
                    if is_superuser and not (
                        user.is_active and user.is_staff and user.is_superuser
                    ):
                        raise CommandError(
                            f"{email} already exists but is not an active superuser. "
                            "No account has been modified."
                        )
                    continue
                create = users.create_superuser if is_superuser else users.create_user
                create(
                    email=email,
                    password=LOCAL_PASSWORD,
                    email_verified_at=timezone.now(),
                    is_staff=is_staff,
                    is_superuser=is_superuser,
                )
                created_users += 1
            result = self.import_from_options(options)
            if options["dry_run"]:
                transaction.set_rollback(True)
        self.write_summary(result, dry_run=options["dry_run"])
        action = "would be created" if options["dry_run"] else "created"
        self.stdout.write(
            f"Accounts: {created_users} {action}, {len(LOCAL_ACCOUNTS) - created_users} unchanged."
        )
