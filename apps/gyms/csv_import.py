"""Validate and atomically import gym CSVs for one city.

Slugs identify updates; identical rows are skipped. Revalidate under the write
lock before saving. Imports are recorded; previews only read. See README for CSV rules."""

import csv
import hashlib
import io
import logging
import uuid
from collections import defaultdict
from copy import copy
from dataclasses import dataclass, field

from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

from apps.location.models import City
from common.serializers import CONFLICT_MESSAGE

from .choices import GymImportResultChoices
from .models import Gym, GymChain, GymImport

logger = logging.getLogger(__name__)

COLUMNS = ("slug", "name", "address", "postal_code", "chain_slug", "is_active")
OPTIONAL_COLUMNS = ("website_url", "latitude", "longitude")
TEXT_COLUMNS = ("name", "address", "postal_code", "slug", "website_url")
COORDINATE_COLUMNS = ("latitude", "longitude")
GYM_FIELDS = (*TEXT_COLUMNS, *COORDINATE_COLUMNS, "is_active", "chain")
MAX_FILE_BYTES = 1024 * 1024
MAX_ROWS = 2000
TRUE_VALUES = frozenset({"true", "1"})
FALSE_VALUES = frozenset({"false", "0"})

CREATE = "create"
UPDATE = "update"
DUPLICATE = "duplicate"
ERROR = "error"
CONFLICT_NAME_ADDRESS = "name_address"
CONFLICT_SLUG = "slug"


@dataclass
class GymConflict:
    """A saved gym of the city that a row cannot coexist with."""

    gym: Gym
    reasons: list[str]  # the unique constraints involved
    differences: list[str]  # imported values that differ from the saved gym


@dataclass
class GymCsvRow:
    """One data record of the file. ``line`` is where it starts; the header is line 1."""

    line: int
    # Cleaned Gym values, or None for a malformed row.
    values: dict | None = None
    # Field name (or "__all__") -> validation messages.
    errors: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    conflicts: list[GymConflict] = field(default_factory=list)
    duplicate_of_gym: Gym | None = None
    duplicate_of_line: int | None = None
    # Keep the original gym for change reporting.
    update_of_gym: Gym | None = None
    changes: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return not self.errors

    @property
    def action(self) -> str:
        if self.errors:
            return ERROR
        if self.duplicate_of_gym or self.duplicate_of_line:
            return DUPLICATE
        if self.update_of_gym:
            return UPDATE
        return CREATE


@dataclass
class GymCsvValidation:
    city: City
    rows: list[GymCsvRow]

    def with_action(self, action: str) -> list[GymCsvRow]:
        return [row for row in self.rows if row.action == action]

    @property
    def valid_rows(self) -> list[GymCsvRow]:
        return [row for row in self.rows if row.is_valid]

    @property
    def invalid_rows(self) -> list[GymCsvRow]:
        return self.with_action(ERROR)

    @property
    def warnings(self) -> list[str]:
        return [f"Line {row.line}: {warning}" for row in self.rows for warning in row.warnings]

    @property
    def summary(self) -> dict[str, int]:
        written = self.with_action(CREATE) + self.with_action(UPDATE)
        return {
            "total_rows": len(self.rows),
            "to_create": len(self.with_action(CREATE)),
            "to_update": len(self.with_action(UPDATE)),
            "duplicates": len(self.with_action(DUPLICATE)),
            "invalid": len(self.invalid_rows),
            "chained": sum(1 for row in written if row.values["chain"]),
            "independent": sum(1 for row in written if not row.values["chain"]),
            "rows_with_warnings": sum(1 for row in self.rows if row.warnings),
            "rows_with_conflicts": sum(1 for row in self.rows if row.conflicts),
        }


class GymCsvRowsInvalid(Exception):
    """The file has invalid rows, so nothing was imported."""

    def __init__(self, result: GymCsvValidation):
        super().__init__(f"{len(result.invalid_rows)} invalid rows")
        self.result = result


@dataclass
class GymCsvImport:
    result: GymCsvValidation  # the validation made inside the write transaction
    created: list[Gym]
    updated: list[Gym]
    record: GymImport

    @property
    def applied(self) -> int:
        return len(self.created) + len(self.updated)


def validate_gym_csv(
    file, *, city, max_bytes: int = MAX_FILE_BYTES, max_rows: int = MAX_ROWS
) -> GymCsvValidation:
    """Validate a binary CSV without writes; return row errors or raise file/city errors."""
    data = _read_bytes(file, max_bytes)
    _check_size(data, max_bytes)
    columns, records = _parse_records(data, max_rows=max_rows)
    return _validate_records(city, columns, records)


def import_gym_csv(
    file,
    *,
    city,
    user=None,
    file_name: str = "",
    max_bytes: int = MAX_FILE_BYTES,
    max_rows: int = MAX_ROWS,
) -> GymCsvImport:
    """Atomically import valid rows and record the result.

    Call outside an outer transaction so failed-import history survives rollback."""
    record = GymImport(
        user=user,
        user_email=getattr(user, "email", "") or "",
        file_name=file_name[: GymImport._meta.get_field("file_name").max_length],
    )
    try:
        # For the record only: errors are reported in their usual order below.
        record.city = _existing_city(city)
        record.city_name = record.city.name
    except ValidationError:
        pass
    result = None
    try:
        data = _read_bytes(file, max_bytes)
        record.file_sha256, record.file_size = _digest(data, file)
        _check_size(data, max_bytes)
        columns, records = _parse_records(data, max_rows=max_rows)
        # Reject invalid files before taking the write lock.
        result = _validate_records(city, columns, records)
        if result.invalid_rows:
            raise GymCsvRowsInvalid(result)
        with transaction.atomic():
            # Revalidate under SQLite's IMMEDIATE write lock to catch concurrent changes.
            result = _validate_records(result.city.pk, columns, records)
            if result.invalid_rows:
                raise GymCsvRowsInvalid(result)
            created = Gym.objects.bulk_create(
                [Gym(city=result.city, **row.values) for row in result.with_action(CREATE)]
            )
            updated = _apply_updates(result.with_action(UPDATE))
            _describe(record, result, created=len(created), updated=len(updated))
            record.result = GymImportResultChoices.SUCCEEDED
            record.save()  # with the gym changes: both commit, or neither
    except GymCsvRowsInvalid as exc:
        _record_failure(record, exc.result, _row_errors(exc.result))
        raise
    except IntegrityError:
        # Only possible if another connection saved a conflicting gym despite the recheck.
        error = ValidationError({NON_FIELD_ERRORS: [CONFLICT_MESSAGE]})
        _record_failure(record, result, _message_errors(error))
        raise error from None
    except ValidationError as exc:  # the city or the file as a whole
        _record_failure(record, result, _message_errors(exc))
        raise
    except Exception as exc:
        # The type only: messages of unexpected errors can contain SQL or data.
        message = f"Unexpected error ({type(exc).__name__}); nothing was saved."
        _record_failure(record, result, [{"line": None, "field": None, "message": message}])
        raise
    return GymCsvImport(result=result, created=created, updated=updated, record=record)


def _digest(data: bytes, file) -> tuple[str, int]:
    """SHA-256 and size of the whole file, also when it is larger than what was read."""
    digest, size = hashlib.sha256(data), len(data)
    while chunk := file.read(64 * 1024):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def _describe(record: GymImport, result, *, created: int = 0, updated: int = 0) -> None:
    if result is not None:
        record.city = result.city
        record.city_name = result.city.name
        summary = result.summary
        record.total_rows = summary["total_rows"]
        record.duplicate_count = summary["duplicates"]
        record.invalid_count = summary["invalid"]
        record.warnings = [
            {"line": row.line, "message": warning}
            for row in result.rows
            for warning in row.warnings
        ]
    record.created_count, record.updated_count = created, updated


def _record_failure(record: GymImport, result, errors: list[dict]) -> None:
    """Save the failed import once its transaction has been rolled back."""
    _describe(record, result)
    if record.city_id and not City.objects.filter(pk=record.city_id).exists():
        record.city = None  # deleted while importing; its name stays in city_name
    record.result = GymImportResultChoices.FAILED
    record.errors = errors
    record.pk = uuid.uuid4()  # never the ID of a success record that was rolled back
    record._state.adding = True
    try:
        record.save()
    except DatabaseError:
        # The import's own error matters more to the caller than its history.
        logger.exception("Could not record the failed gym import")


def _row_errors(result) -> list[dict]:
    return [
        {"line": row.line, "field": None if key == NON_FIELD_ERRORS else key, "message": message}
        for row in result.invalid_rows
        for key, messages in row.errors.items()
        for message in messages
    ]


def _message_errors(error: ValidationError) -> list[dict]:
    return [
        {"line": None, "field": None if key == NON_FIELD_ERRORS else key, "message": message}
        for key, messages in error.message_dict.items()
        for message in messages
    ]


def _apply_updates(rows: list[GymCsvRow]) -> list[Gym]:
    """Write the changed values of saved gyms, keeping their IDs, creation dates and relations."""
    if not rows:
        return []
    now = timezone.now()
    gyms = []
    for row in rows:
        gym = copy(row.update_of_gym)  # the row keeps the gym as it was, for reference
        for name in row.changes:
            setattr(gym, name, row.values[name])
        # bulk_update() does not refresh auto_now fields by itself.
        gym.updated_at = now
        gyms.append(gym)
    fields = sorted({name for row in rows for name in row.changes})
    Gym.objects.bulk_update(gyms, [*fields, "updated_at"])
    return gyms


def chain_key(name: str) -> str:
    """Match the unique chain slug exactly, ignoring surrounding whitespace."""
    return name.strip()


def _existing_city(city) -> City:
    pk = city.pk if isinstance(city, City) else city
    try:
        return City.objects.select_related("country").get(pk=pk)
    except (City.DoesNotExist, ValidationError, ValueError, TypeError):
        raise ValidationError({"city": ["Choose an existing city."]}) from None


def _file_error(message: str) -> ValidationError:
    return ValidationError({"file": [message]})


def _read_bytes(file, max_bytes: int) -> bytes:
    """Read at most one byte more than allowed, enough to tell that a file is too large."""
    data = file.read(max_bytes + 1)
    if not isinstance(data, bytes):
        raise TypeError("Open the CSV file in binary mode.")
    return data


def _check_size(data: bytes, max_bytes: int) -> None:
    if len(data) > max_bytes:
        raise _file_error(f"The file is larger than {max_bytes} bytes.")


def _parse_records(data: bytes, *, max_rows: int):
    """Return the header's column names and the (start line, values) of each record."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _file_error("The file must be UTF-8 encoded.") from None
    if not text.strip():
        raise _file_error("The file is empty.")

    # newline="" leaves line breaks inside quoted values to the csv module.
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    records = []
    try:
        header = next(reader)
        columns = _check_header(header)
        while True:
            line = reader.line_num + 1
            try:
                values = next(reader)
            except StopIteration:
                break
            if not values:  # a blank line
                continue
            if len(records) == max_rows:
                raise _file_error(f"The file has more than {max_rows} gym rows.")
            records.append((line, values))
    except csv.Error as exc:
        raise _file_error(f"Line {reader.line_num}: the CSV is malformed ({exc}).") from None
    if not records:
        raise _file_error("The file has no gym rows.")
    return columns, records


def _check_header(header: list[str]) -> list[str]:
    columns = [column.strip().lower() for column in header]
    duplicated = sorted({column for column in columns if columns.count(column) > 1})
    missing = [column for column in COLUMNS if column not in columns]
    unknown = [column for column in columns if column not in (*COLUMNS, *OPTIONAL_COLUMNS)]
    problems = []
    if duplicated:
        problems.append(f"repeated columns: {', '.join(duplicated)}")
    if missing:
        problems.append(f"missing columns: {', '.join(missing)}")
    if unknown:
        problems.append(f"unknown columns: {', '.join(repr(column) for column in unknown)}")
    if problems:
        raise _file_error(
            f"Line 1: expected the columns {', '.join(COLUMNS)}; " + "; ".join(problems)
        )
    return columns


def _validate_records(city, columns, records) -> GymCsvValidation:
    city = _existing_city(city)
    chains = _chains_by_key()
    saved = _SavedGyms(city)
    claimed = {}  # key of a valid row's final gym -> that row, for clashes within the file
    rows = []
    for line, values in records:
        row = _validate_row(line, columns, values, city=city, chains=chains, saved=saved)
        if row.is_valid:
            _check_file_consistency(row, claimed)
        rows.append(row)
    return GymCsvValidation(city=city, rows=rows)


def _chains_by_key() -> dict[str, list[GymChain]]:
    chains = defaultdict(list)
    for chain in GymChain.objects.all():
        chains[chain_key(chain.slug)].append(chain)
    return chains


def _validate_row(
    line: int, columns: list[str], values: list[str], *, city: City, chains: dict, saved
) -> GymCsvRow:
    row = GymCsvRow(line=line)
    if len(values) != len(columns):
        row.errors[NON_FIELD_ERRORS] = [f"Expected {len(columns)} values, found {len(values)}."]
        return row
    values = dict(zip(columns, values, strict=True))

    cleaned = {}
    for column in TEXT_COLUMNS:
        # Stripped and NUL-free, like the admin forms and the API serializers.
        value = values.get(column, "").strip()
        if "\x00" in value:
            row.errors[column] = ["Null characters are not allowed."]
        cleaned[column] = value
    is_active = _parse_is_active(values["is_active"], row)
    cleaned["is_active"] = IS_ACTIVE_DEFAULT if is_active is None else is_active
    cleaned["chain"] = _match_chain(values["chain_slug"], chains, row)
    for column in COORDINATE_COLUMNS:
        cleaned[column] = values.get(column, "").strip() or None
    row.values = cleaned

    candidate = Gym(city=city, **cleaned)
    errors = _model_errors(candidate)
    for column in COORDINATE_COLUMNS:
        # Invalid numeric text cannot be rendered by the preview's DecimalField.
        cleaned[column] = None if column in errors else getattr(candidate, column)
    failed = _failed_fields(errors)
    target = None
    if cleaned["slug"] and "slug" not in failed:
        targets = saved.by_slug.get(cleaned["slug"], [])
        # Slugs are global; importing into another city must not move a saved gym.
        target = targets[0] if len(targets) == 1 else None
        if target and target.city_id != city.pk:
            row.errors["slug"] = ["This slug belongs to a gym in another city."]
            target = None
    if target and is_active is None:
        cleaned["is_active"] = target.is_active  # a blank never changes a saved gym's status
    # Check constraints only for valid fields, excluding the update target.
    row.conflicts, violated = saved.conflicts(cleaned, skip_fields=failed, exclude=target)
    if violated:
        messages = errors.setdefault(NON_FIELD_ERRORS, [])
        messages += [constraint.get_violation_error_message() for constraint in violated]
        # Without an update target, only an exact match to one saved gym is a duplicate.
        identical = [c.gym for c in row.conflicts if not c.differences]
        if not target and set(errors) == {NON_FIELD_ERRORS} and not row.errors:
            if len(row.conflicts) == 1 and identical:
                row.duplicate_of_gym = identical[0]
                row.conflicts = []
                return row
    for key, messages in errors.items():
        row.errors.setdefault(key, []).extend(messages)
    if target and row.is_valid:
        changes = _differences(cleaned, _saved_values(target))
        if changes:
            row.update_of_gym, row.changes = target, changes
        else:
            row.duplicate_of_gym = target
    return row


def _model_errors(gym: Gym) -> dict[str, list[str]]:
    """Validate fields; loaded references and indexed constraints are checked separately."""
    errors = {}
    try:
        gym.clean_fields(exclude={"city", "chain"})
    except ValidationError as exc:
        errors = exc.update_error_dict(errors)
    try:
        gym.clean()
    except ValidationError as exc:
        errors = exc.update_error_dict(errors)
    try:
        gym.validate_unique(exclude=_failed_fields(errors) | {"id", "slug"})
    except ValidationError as exc:
        errors = exc.update_error_dict(errors)
    failed = _failed_fields(errors)
    valid_coordinates = not failed.intersection(COORDINATE_COLUMNS)
    if valid_coordinates and ((gym.latitude is None) != (gym.longitude is None)):
        constraint = next(c for c in Gym._meta.constraints if c.name == "gym_coordinate_pair")
        errors.setdefault(NON_FIELD_ERRORS, []).append(constraint.get_violation_error_message())
    return ValidationError(errors).message_dict if errors else {}


def _failed_fields(errors: dict) -> set[str]:
    return {name for name in errors if name != NON_FIELD_ERRORS}


IS_ACTIVE_DEFAULT = Gym._meta.get_field("is_active").get_default()


def _parse_is_active(value: str, row: GymCsvRow) -> bool | None:
    """True, False, or None when blank (new gyms then get the model default)."""
    value = value.strip().lower()
    if not value:
        return None
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    row.errors["is_active"] = ["Use true or false."]
    return False


def _match_chain(value: str, chains: dict, row: GymCsvRow) -> GymChain | None:
    key = chain_key(value)
    if not key:
        return None
    matches = chains.get(key, [])
    if len(matches) == 1:
        return matches[0]
    if matches:
        row.warnings.append(
            f"Chain {value!r} matches {len(matches)} existing chains; the gym will be independent."
        )
    else:
        row.warnings.append(
            f"Chain {value!r} does not match an existing chain; the gym will be independent."
        )
    return None


def _comparable(values: dict) -> dict:
    """The imported values of a row or a saved gym, with the chain as its primary key."""
    chain = values["chain"]
    return {name: values[name] for name in GYM_FIELDS} | {"chain": getattr(chain, "pk", chain)}


def _differences(values: dict, other: dict) -> list[str]:
    """The imported values that differ, exactly (case included)."""
    values, other = _comparable(values), _comparable(other)
    return [name for name in GYM_FIELDS if values[name] != other[name]]


def _location_key(name: str, address: str) -> tuple[str, str]:
    # str.lower() is LOWER() in this project's SQLite connections (see common.sqlite).
    return name.lower(), address.lower()


class _SavedGyms:
    """Index city locations and global slugs to avoid per-row queries."""

    LOCATION = "gym_location_unique"  # city, Lower(name), Lower(address)
    SLUG = "gym_slug_unique"  # global SlugField(unique=True)
    FIELDS = {LOCATION: {"name", "address"}, SLUG: {"slug"}}
    REASONS = {LOCATION: CONFLICT_NAME_ADDRESS, SLUG: CONFLICT_SLUG}

    def __init__(self, city: City):
        self.by_location = defaultdict(list)
        self.by_slug = defaultdict(list)
        for gym in Gym.objects.select_related("chain").order_by("name", "id"):
            if gym.city_id == city.pk:
                self.by_location[_location_key(gym.name, gym.address)].append(gym)
            if gym.slug:
                self.by_slug[gym.slug].append(gym)

    def conflicts(self, values: dict, *, skip_fields: set[str], exclude: Gym | None = None):
        """Return conflicts and violated constraints, excluding the gym being updated."""
        matches = {}
        if not self.FIELDS[self.LOCATION] & skip_fields:
            key = _location_key(values["name"], values["address"])
            matches[self.LOCATION] = self.by_location.get(key, [])
        if not self.FIELDS[self.SLUG] & skip_fields and values["slug"]:
            matches[self.SLUG] = self.by_slug.get(values["slug"], [])
        if exclude is not None:
            matches = {
                name: [gym for gym in gyms if gym.pk != exclude.pk]
                for name, gyms in matches.items()
            }
        conflicts = {}
        for constraint_name, gyms in matches.items():
            for gym in gyms:
                if gym.pk not in conflicts:
                    differences = _differences(values, _saved_values(gym))
                    conflicts[gym.pk] = GymConflict(gym=gym, reasons=[], differences=differences)
                conflicts[gym.pk].reasons.append(self.REASONS[constraint_name])
        violated = [c for c in Gym._meta.constraints if matches.get(c.name)]
        return list(conflicts.values()), violated


def _saved_values(gym: Gym) -> dict:
    return {name: getattr(gym, name) for name in (*TEXT_COLUMNS, *COORDINATE_COLUMNS)} | {
        "is_active": gym.is_active,
        "chain": gym.chain_id,
    }


def _check_file_consistency(row: GymCsvRow, claimed: dict) -> None:
    """Skip identical rows; reject conflicting location or slug keys."""
    values = row.values
    keys = {("location", *_location_key(values["name"], values["address"])): "name and address"}
    if values["slug"]:
        keys[("slug", values["slug"])] = "slug"
    earlier = {claimed[key].line: claimed[key] for key in keys if key in claimed}
    if len(earlier) == 1:
        [first] = earlier.values()
        if not _differences(values, first.values):
            row.duplicate_of_line = first.line
            row.update_of_gym, row.changes = None, []  # applied once, by the first row
            return
    for key, label in keys.items():
        if key in claimed:
            # Match full_clean() non-field errors.
            row.errors.setdefault(NON_FIELD_ERRORS, []).append(
                f"Same {label} as line {claimed[key].line}, with different values."
            )
    if row.is_valid:
        for key in keys:
            claimed[key] = row
