import csv
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.gyms.csv_import import CREATE, DUPLICATE, UPDATE, validate_gym_csv
from apps.gyms.models import Gym, GymChain
from apps.location.models import City, Country

CATALOGUE_DIRECTORY = Path(__file__).resolve().parents[2] / "data" / "city-a"
CITY_NAME = "city-a"


class Command(BaseCommand):
    help = "Import local CSV chains and gyms into city-a, preserving existing records by default."
    default_chains = None
    default_gyms = None

    def add_arguments(self, parser):
        parser.add_argument("--chains", default=self.default_chains, help="Chain catalogue CSV.")
        parser.add_argument("--gyms", default=self.default_gyms, help="Gym CSV in the API format.")
        parser.add_argument(
            "--dry-run", action="store_true", help="Validate and roll back all writes."
        )
        parser.add_argument(
            "--update-existing",
            action="store_true",
            help="Update supplied catalogue fields, retaining IDs and nonempty optional values.",
        )

    def handle(self, *args, **options):
        result = self.import_from_options(options)
        self.write_summary(result, dry_run=options["dry_run"])

    def import_from_options(self, options):
        if not options["chains"] and not options["gyms"]:
            raise CommandError("Provide --chains and/or --gyms.")
        counts = {
            name: {"created": 0, "updated": 0, "unchanged": 0}
            for name in ("countries", "cities", "chains", "gyms")
        }
        try:
            with transaction.atomic():
                if options["chains"]:
                    self.import_chains(
                        options["chains"], counts["chains"], options["update_existing"]
                    )
                if options["gyms"]:
                    country, created = Country.objects.get_or_create(
                        iso_code="ES", defaults={"name": "Spain"}
                    )
                    counts["countries"]["created" if created else "unchanged"] += 1
                    city, created = City.objects.get_or_create(
                        country=country,
                        name__iexact=CITY_NAME,
                        region__iexact="region-a",
                        province__iexact="province-a",
                        defaults={
                            "name": CITY_NAME,
                            "region": "region-a",
                            "province": "province-a",
                        },
                    )
                    counts["cities"]["created" if created else "unchanged"] += 1
                    self.import_gyms(
                        options["gyms"], city, counts["gyms"], options["update_existing"]
                    )
                if options["dry_run"]:
                    transaction.set_rollback(True)
        except (OSError, UnicodeError, csv.Error, ValidationError) as exc:
            message = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            raise CommandError(message) from exc
        return counts

    def import_chains(self, path, counts, update_existing):
        with Path(path).open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file, strict=True)
            if reader.fieldnames != ["slug", "name", "website_url", "is_active"]:
                raise CommandError("Chain CSV columns must be slug,name,website_url,is_active.")
            seen = set()
            for row in reader:
                if None in row or None in row.values():
                    raise CommandError(f"Chain CSV line {reader.line_num}: expected four values.")
                values = {name: value.strip() for name, value in row.items()}
                key = values["slug"]
                if key in seen:
                    raise CommandError(f"Chain CSV line {reader.line_num}: repeated slug {key!r}.")
                seen.add(key)
                active = values["is_active"].lower()
                if active not in ("true", "false", "1", "0"):
                    raise CommandError(f"Chain CSV line {reader.line_num}: use true or false.")
                values["is_active"] = active in ("true", "1")
                chain = GymChain.objects.filter(slug=key).first()
                candidate = GymChain(**values)
                candidate.clean_fields()
                if chain is not None and not update_existing:
                    counts["unchanged"] += 1
                    continue
                if chain is not None:
                    fields = [
                        field
                        for field, value in values.items()
                        if field != "slug" and value != "" and getattr(chain, field) != value
                    ]
                    for field in fields:
                        setattr(chain, field, values[field])
                    chain.full_clean()
                    if fields:
                        chain.save(update_fields=[*fields, "updated_at"])
                    counts["updated" if fields else "unchanged"] += 1
                    continue
                chain = candidate
                chain.full_clean()
                chain.save()
                counts["created"] += 1
            if not seen:
                raise CommandError("Chain CSV has no chains.")

    def import_gyms(self, path, city, counts, update_existing):
        with Path(path).open("rb") as file:
            result = validate_gym_csv(file, city=city)
        errors = [
            f"Line {row.line}, {field}: {message}"
            for row in result.invalid_rows
            for field, messages in row.errors.items()
            for message in messages
        ]
        # A seed must never silently detach a gym from an unknown or ambiguous chain.
        if errors or result.warnings:
            raise CommandError("\n".join([*errors, *result.warnings]))
        created = [Gym(city=city, **row.values) for row in result.with_action(CREATE)]
        Gym.objects.bulk_create(created)
        counts["created"] += len(created)
        counts["unchanged"] += len(result.with_action(DUPLICATE))
        for row in result.with_action(UPDATE):
            fields = [
                name
                for name in row.changes
                if name == "is_active" or row.values[name] not in ("", None)
            ]
            if not update_existing or not fields:
                counts["unchanged"] += 1
                continue
            gym = row.update_of_gym
            for name in fields:
                setattr(gym, name, row.values[name])
            gym.save(update_fields=[*fields, "updated_at"])
            counts["updated"] += 1

    def write_summary(self, result, *, dry_run):
        self.stdout.write("DRY RUN: no changes saved." if dry_run else "Import complete.")
        for name, counts in result.items():
            self.stdout.write(
                f"{name}: {counts['created']} created, {counts['updated']} updated, "
                f"{counts['unchanged']} unchanged."
            )
