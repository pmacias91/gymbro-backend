"""Shared helpers for the gym CSV tests: build files and prove the database is only read."""

from contextlib import contextmanager
from pathlib import Path

from django.db import connection
from django.utils.text import slugify

from apps.gyms.csv_import import COLUMNS
from apps.gyms.models import Gym, GymChain, UserGym
from apps.location.models import City, Country

SAMPLE = Path(__file__).resolve().parent / "data" / "gyms_test_data.csv"
HEADER = ",".join(COLUMNS)


def csv_bytes(*lines, header=HEADER, newline="\r\n"):
    return newline.join([header, *lines]).encode() + newline.encode()


def row(
    name="Gym", *, chain="", address="1 Test Street", postal_code="", slug=None, is_active="true"
):
    """One CSV line in the header's column order; values are written as given (no quoting)."""
    slug = (slugify(name)[:180] or "new-gym") if slug is None else slug
    return ",".join([slug, name, address, postal_code, chain, is_active])


# Django constraint checks may use read-only savepoints.
READ_ONLY_SQL = ("SELECT", "SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")


@contextmanager
def database_guard(*allowed_writes):
    """Capture SQL and reject writes unless their prefixes are explicitly allowed."""
    statements = []
    allowed = READ_ONLY_SQL + tuple(write.upper() for write in allowed_writes)

    def guard(execute, sql, params, many, context):
        statements.append(sql)
        if not sql.lstrip().upper().startswith(allowed):
            raise AssertionError(f"Unexpected write: {sql}")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(guard):
        yield statements


def read_only_database():
    return database_guard()


# Exact table prefixes distinguish gym writes from import-history writes.
GYM_INSERT = 'INSERT INTO "gyms_gym" ('
GYM_UPDATE = 'UPDATE "gyms_gym" SET'
GYM_IMPORT_INSERT = 'INSERT INTO "gyms_gymimport" ('


def database_snapshot():
    return {
        model: sorted(model.objects.values_list("pk", "updated_at"))
        for model in (Country, City, GymChain, Gym, UserGym)
    }
