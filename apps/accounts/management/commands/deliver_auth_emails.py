import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from apps.accounts.email_delivery import deliver_next_auth_email
from apps.accounts.email_retention import purge_expired_email_records


class Command(BaseCommand):
    help = "Deliver the authentication outbox. Default: persistent worker; --once: drain and exit."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--poll-seconds", type=float, default=1)

    def handle(self, *args, **options):
        """Process the outbox and purge expired records at startup and hourly."""
        next_cleanup = 0
        try:
            while True:
                close_old_connections()
                if time.monotonic() >= next_cleanup:
                    purge_expired_email_records()
                    next_cleanup = time.monotonic() + 3600
                if not deliver_next_auth_email():
                    if options["once"]:
                        return
                    time.sleep(max(0.1, options["poll_seconds"]))
        except KeyboardInterrupt:
            return
