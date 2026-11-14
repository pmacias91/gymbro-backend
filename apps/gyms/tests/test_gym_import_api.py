import hashlib
import uuid
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.query import QuerySet
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms import csv_import, views
from apps.gyms.csv_import import MAX_FILE_BYTES, MAX_ROWS
from apps.gyms.models import Gym, GymChain, GymImport, GymMembership
from apps.location.models import City, Country
from common.serializers import CONFLICT_MESSAGE

from .csv_helpers import (
    GYM_IMPORT_INSERT,
    GYM_INSERT,
    READ_ONLY_SQL,
    SAMPLE,
    csv_bytes,
    database_guard,
    database_snapshot,
    read_only_database,
    row,
)
from .test_catalogue_writes import ACCOUNTS, PASSWORD, admin_allows_add, client_for, make_user

pytestmark = pytest.mark.django_db

URL = "/api/v1/gyms/import/"


@pytest.fixture
def city():
    return City.objects.create(
        country=Country.objects.create(name="Spain", iso_code="ES"), name="Test City 1"
    )


@pytest.fixture
def chains():
    return {
        letter: GymChain.objects.create(name=f"Chain {letter}") for letter in ("A", "B", "C", "D")
    }


@pytest.fixture
def admin():
    return client_for(make_user("staff@example.com", is_staff=True, perms=("add_gym",)))


def upload(content: bytes, name="gyms.csv"):
    return SimpleUploadedFile(name, content, content_type="text/csv")


def form(city, content=None, **changes):
    data = {
        "file": upload(SAMPLE.read_bytes() if content is None else content),
        "city_id": str(city.pk),
        "dry_run": "true",
    }
    return {key: value for key, value in (data | changes).items() if value is not None}


def post(client, data, **extra):
    return client.post(URL, data, format="multipart", **extra)


def by_code(response):
    return {r["gym"]["external_code"]: r for r in response.json()["rows"]}


# Preview


def test_preview_of_the_sample_file_plans_gyms_without_saving(admin, city, chains):
    digest = hashlib.sha256(SAMPLE.read_bytes()).hexdigest()
    before = database_snapshot()

    with read_only_database():
        response = post(admin, form(city))

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["dry_run"] is True
    assert body["city"]["id"] == str(city.pk)
    assert body["summary"] == {
        "total_rows": 60,
        "to_create": 60,
        "to_update": 0,
        "duplicates": 0,
        "invalid": 0,
        "chained": 39,
        "independent": 21,
        "rows_with_warnings": 15,
        "rows_with_conflicts": 0,
    }
    rows = by_code(response)
    assert len(rows) == 60
    # Surrounding spaces are ignored: the gym joins the existing chain.
    assert rows["VAL-A-04"] == {
        "line": 5,
        "action": "create",
        "gym": {
            "name": "Gym A04",
            "address": "Test Street A04, 1",
            "postal_code": "",
            "external_code": "VAL-A-04",
            "is_active": True,
            "chain": {"id": str(chains["A"].pk), "name": "Chain A"},
        },
        "duplicate_of_gym_id": None,
        "duplicate_of_line": None,
        "update_of_gym_id": None,
        "changes": [],
        "errors": {},
        "warnings": [],
        "conflicts": [],
    }
    # A quoted name with a line break is not guessed: independent, warned, still created.
    assert rows["VAL-B-12"]["line"] == 18
    assert rows["VAL-B-12"]["action"] == "create"
    assert rows["VAL-B-12"]["gym"]["chain"] is None
    assert rows["VAL-B-12"]["warnings"] == [
        "Chain 'Chain B\\nAnnex' does not match an existing chain; the gym will be independent."
    ]
    assert rows["VAL-C-04"]["gym"]["chain"]["name"] == "Chain C"  # tabs around the name
    assert rows["VAL-B-18"]["gym"]["is_active"] is False
    assert rows["VAL-D-07"]["gym"]["chain"] is None and rows["VAL-D-07"]["warnings"] == []
    assert database_snapshot() == before
    assert GymChain.objects.count() == 4
    assert hashlib.sha256(SAMPLE.read_bytes()).hexdigest() == digest


def test_preview_shows_updates_and_conflicts_with_saved_gyms(admin, city, chains):
    other_city = City.objects.create(country=city.country, name="Other Town")
    same_location = Gym.objects.create(city=city, name="GYM A01", address="test street a01, 1")
    same_code = Gym.objects.create(
        city=city, name="Closed Gym", external_code="VAL-B-03", is_active=False
    )
    only_chain = Gym.objects.create(
        city=city, name="Gym D01", address="Test Street D01, 1", external_code="VAL-D-01"
    )
    Gym.objects.create(city=other_city, name="Gym C01", external_code="VAL-C-01")
    before = database_snapshot()

    with read_only_database():
        response = post(admin, form(city))

    assert response.status_code == 200
    summary = response.json()["summary"]
    assert (
        summary["to_create"],
        summary["to_update"],
        summary["invalid"],
        summary["rows_with_conflicts"],
    ) == (57, 2, 1, 1)
    rows = by_code(response)
    # No external code on the saved gym: the row cannot adopt it, so it is a conflict.
    assert rows["VAL-A-01"]["action"] == "error"
    assert rows["VAL-A-01"]["errors"] == {
        "non_field_errors": ["Constraint “gym_city_location_unique” is violated."]
    }
    assert rows["VAL-A-01"]["conflicts"] == [
        {
            "id": str(same_location.pk),
            "name": "GYM A01",
            "address": "test street a01, 1",
            "external_code": "",
            "is_active": True,
            "reasons": ["name_address"],
            "differences": ["name", "address", "external_code", "chain"],
        }
    ]
    # Same external code: an update, listing each changed value as saved and as in the file.
    chain_b = {"id": str(chains["B"].pk), "name": "Chain B"}
    assert rows["VAL-B-03"]["action"] == "update"
    assert rows["VAL-B-03"]["update_of_gym_id"] == str(same_code.pk)
    assert rows["VAL-B-03"]["changes"] == [
        {"field": "name", "old": "Closed Gym", "new": "Gym B03"},
        {"field": "address", "old": "", "new": "Test Street B03, 1"},
        {"field": "is_active", "old": False, "new": True},
        {"field": "chain", "old": None, "new": chain_b},
    ]
    assert rows["VAL-B-03"]["conflicts"] == [] and rows["VAL-B-03"]["errors"] == {}
    assert rows["VAL-D-01"]["changes"] == [
        {"field": "chain", "old": None, "new": {"id": str(chains["D"].pk), "name": "Chain D"}}
    ]
    assert rows["VAL-D-01"]["update_of_gym_id"] == str(only_chain.pk)
    # Gyms of other cities are never involved.
    assert rows["VAL-C-01"]["action"] == "create" and rows["VAL-C-01"]["conflicts"] == []
    assert rows["VAL-C-01"]["update_of_gym_id"] is None and rows["VAL-C-01"]["changes"] == []
    assert database_snapshot() == before


def test_preview_reports_row_errors_and_chain_warnings_together(admin, city, chains):
    content = csv_bytes(
        row("Fine", chain="chain a", external_code="X1"),
        row("x" * 121, chain="Chain Z"),
        row("Dup", external_code="X1"),
        row("Short") + ",extra",
        row("Flag", is_active="maybe", chain="\tChain B\t"),
    )
    response = post(admin, form(city, content))
    assert response.status_code == 200
    rows = response.json()["rows"]
    assert [(r["line"], r["action"]) for r in rows] == [
        (2, "create"),
        (3, "error"),
        (4, "error"),
        (5, "error"),
        (6, "error"),
    ]
    assert rows[0]["gym"]["chain"]["name"] == "Chain A"
    assert rows[1]["errors"] == {
        "name": ["Ensure this value has at most 120 characters (it has 121)."]
    }
    assert rows[1]["warnings"] == [
        "Chain 'Chain Z' does not match an existing chain; the gym will be independent."
    ]
    assert rows[2]["errors"] == {
        "non_field_errors": ["Same external code as line 2, with different values."]
    }
    assert rows[3]["gym"] is None
    assert rows[3]["errors"] == {"non_field_errors": ["Expected 6 values, found 7."]}
    assert rows[4]["errors"] == {"is_active": ["Use true or false."]}
    assert rows[4]["gym"]["chain"]["name"] == "Chain B"
    summary = response.json()["summary"]
    assert (summary["to_create"], summary["invalid"], summary["rows_with_warnings"]) == (1, 4, 1)


# Permissions


@pytest.mark.parametrize("account", ACCOUNTS)
def test_only_staff_allowed_to_add_gyms_may_preview(city, account):
    factory, _, may_add_gym = ACCOUNTS[account]
    user = factory()
    assert admin_allows_add(user, Gym) is may_add_gym, "expectation differs from the admin"
    before = database_snapshot()

    with read_only_database():
        response = post(client_for(user), form(city))

    if may_add_gym:
        assert response.status_code == 200, response.json()
        assert response.json()["summary"]["total_rows"] == 60
    else:
        assert response.status_code == (401 if user is None else 403)
        assert set(response.json()["errors"]) == {"detail"}
        assert "rows" not in response.json()
    assert database_snapshot() == before


def test_preview_with_a_real_bearer_login(city, chains):
    User.objects.create_superuser("admin@example.com", PASSWORD, email_verified_at=timezone.now())
    client = APIClient()
    login = client.post(
        "/api/v1/auth/login/", {"email": "admin@example.com", "password": PASSWORD}, format="json"
    )
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")
    before = database_snapshot()
    with read_only_database():
        response = post(client, form(city))
    assert response.status_code == 200
    assert database_snapshot() == before
    client.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")
    assert post(client, form(city)).status_code == 401


def test_browser_session_needs_the_csrf_token(city, chains):
    User.objects.create_superuser("admin@example.com", PASSWORD, email_verified_at=timezone.now())
    browser = APIClient(enforce_csrf_checks=True)
    browser.get("/api/v1/auth/csrf/")

    def csrf():
        return {"HTTP_X_CSRFTOKEN": browser.cookies[settings.CSRF_COOKIE_NAME].value}

    login = browser.post(
        "/api/v1/auth/session/",
        {"email": "admin@example.com", "password": PASSWORD},
        format="json",
        **csrf(),
    )
    assert login.status_code == 201
    assert post(browser, form(city)).status_code == 403
    response = post(browser, form(city), **csrf())
    assert response.status_code == 200
    assert response.json()["summary"]["to_create"] == 60


@pytest.mark.parametrize("method", ["get", "put", "patch", "delete"])
def test_only_post_is_allowed(method):
    superuser = client_for(User.objects.create_superuser("root@example.com", PASSWORD))
    assert getattr(superuser, method)(URL).status_code == 405
    assert getattr(APIClient(), method)(URL).status_code == 401


# Upload validation


@pytest.mark.parametrize(
    ("changes", "errors", "import_attempt"),
    [
        # Malformed requests never reach the import: nothing is recorded, even with dry_run off.
        ({"file": None}, {"file": ["No file was submitted."]}, False),
        ({"city_id": None}, {"city_id": ["This field is required."]}, False),
        ({"dry_run": "maybe"}, {"dry_run": ["Must be a valid boolean."]}, False),
        ({"city_id": "not-a-uuid"}, {"city_id": ["Must be a valid UUID."]}, False),
        (
            {"file": "external_code,name\r\nX,Gym\r\n"},  # text, not an uploaded file
            {"file": ["The submitted data was not a file. Check the encoding type on the form."]},
            False,
        ),
        # Failed imports: recorded unless it was a preview.
        ({"city_id": str(uuid.uuid4())}, {"city_id": ["Choose an existing city."]}, True),
        ({"file": b""}, {"file": ["The file is empty."]}, True),
        ({"file": csv_bytes()}, {"file": ["The file has no gym rows."]}, True),
        (
            {"file": csv_bytes(row("Café")).replace("é".encode(), b"\xe9")},
            {"file": ["The file must be UTF-8 encoded."]},
            True,
        ),
        (
            {"file": csv_bytes('X1,"Open quote,,,,true')},
            {"file": ["Line 2: the CSV is malformed (unexpected end of data)."]},
            True,
        ),
        (
            {"file": csv_bytes(row(), header="name,chain")},
            {
                "file": [
                    "Line 1: expected the columns external_code, name, address, postal_code, "
                    "chain, is_active; missing columns: external_code, address, postal_code, "
                    "is_active"
                ]
            },
            True,
        ),
    ],
)
@pytest.mark.parametrize("dry_run", ["true", None], ids=["preview", "import"])
def test_invalid_uploads_are_rejected(admin, city, changes, errors, import_attempt, dry_run):
    if isinstance(changes.get("file"), bytes):
        changes = changes | {"file": upload(changes["file"])}  # a fresh file for every run
    before = database_snapshot()
    with database_guard(GYM_IMPORT_INSERT):
        response = post(admin, form(city, **({"dry_run": dry_run} | changes)))
    assert response.status_code == 400
    assert response.json() == {"errors": errors}
    assert database_snapshot() == before
    recorded = import_attempt and dry_run is None
    assert GymImport.objects.filter(result="FAILED").count() == int(recorded)
    assert GymImport.objects.count() == int(recorded)


def test_all_field_problems_are_reported_at_once(admin):
    response = post(admin, {"dry_run": "maybe"})
    assert response.status_code == 400
    assert set(response.json()["errors"]) == {"file", "city_id", "dry_run"}


@pytest.mark.parametrize("dry_run", ["true", "True", "1", "on"])
def test_dry_run_accepts_form_truthy_values(admin, city, dry_run):
    assert post(admin, form(city, dry_run=dry_run)).status_code == 200


def test_file_name_and_content_type_are_not_trusted_or_required(admin, city):
    file = SimpleUploadedFile("export.txt", SAMPLE.read_bytes(), content_type="application/pdf")
    assert post(admin, form(city, file=file)).status_code == 200


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        ('{"city_id": "x", "dry_run": true, "file": "x"}', "application/json"),
        ("city_id=x&dry_run=true&file=x", "application/x-www-form-urlencoded"),
        ("external_code,name\r\n", "text/csv"),
    ],
)
def test_only_multipart_bodies_are_accepted(admin, body, content_type):
    response = admin.post(URL, body, content_type=content_type)
    assert response.status_code == 415
    assert set(response.json()["errors"]) == {"detail"}


# Limits


def test_file_size_limit(admin, city):
    at_limit = csv_bytes(row("Gym"))
    at_limit += b"\n" * (MAX_FILE_BYTES - len(at_limit))  # blank lines are skipped
    assert len(at_limit) == MAX_FILE_BYTES
    assert post(admin, form(city, at_limit)).status_code == 200
    response = post(admin, form(city, at_limit + b" "))
    assert response.status_code == 400
    assert response.json() == {
        "errors": {"file": [f"The file is larger than {MAX_FILE_BYTES} bytes."]}
    }


def test_row_limit(admin, city):
    lines = [row(f"Gym {n}") for n in range(MAX_ROWS)]
    response = post(admin, form(city, csv_bytes(*lines)))
    assert response.status_code == 200
    assert response.json()["summary"]["to_create"] == MAX_ROWS
    response = post(admin, form(city, csv_bytes(*lines, row("One more"))))
    assert response.status_code == 400
    assert response.json() == {"errors": {"file": [f"The file has more than {MAX_ROWS} gym rows."]}}


@pytest.mark.parametrize("authenticated", [True, False])
def test_oversized_request_is_refused_before_reading_the_body(city, authenticated, monkeypatch):
    monkeypatch.setattr(views, "GYM_IMPORT_MAX_REQUEST_BYTES", 1000)
    client = client_for(User.objects.create_superuser("a@example.com", PASSWORD))
    if not authenticated:
        client = APIClient()
    # The body is never parsed: the serializer and the CSV service do not run.
    monkeypatch.setattr(
        views.GymImportView, "get_serializer", lambda *a, **k: pytest.fail("body read")
    )
    response = post(client, form(city))
    assert response.status_code == 413
    assert response.json() == {"errors": {"detail": "The request body is too large."}}


def test_request_size_limit_leaves_room_for_a_file_at_the_limit():
    assert views.GYM_IMPORT_MAX_REQUEST_BYTES == MAX_FILE_BYTES + 64 * 1024


def test_oversized_request_with_the_real_limit(admin, city):
    huge = b"x" * (views.GYM_IMPORT_MAX_REQUEST_BYTES + 1)
    response = post(admin, form(city, huge))
    assert response.status_code == 413


# Import


def writes_in(statements):
    return [sql for sql in statements if not sql.startswith(READ_ONLY_SQL)]


@pytest.mark.parametrize("dry_run", [None, "false", "False", "0"])
def test_import_saves_the_gyms_and_returns_only_the_count(admin, city, chains, dry_run):
    digest = hashlib.sha256(SAMPLE.read_bytes()).hexdigest()
    with database_guard(GYM_INSERT, GYM_IMPORT_INSERT) as statements:
        response = post(admin, form(city, dry_run=dry_run))

    assert response.status_code == 200, response.json()
    assert response.json() == {"applied": 60}
    writes = writes_in(statements)
    assert any(sql.startswith(GYM_INSERT) for sql in writes)
    assert [sql for sql in writes if not sql.startswith(GYM_INSERT)] == [
        sql for sql in writes if sql.startswith(GYM_IMPORT_INSERT)
    ]
    assert GymImport.objects.get().result == "SUCCEEDED"
    gyms = Gym.objects.filter(city=city)
    assert gyms.count() == 60
    assert gyms.filter(chain__isnull=False).count() == 39
    assert set(gyms.filter(is_active=False).values_list("external_code", flat=True)) == {
        "VAL-B-18",
        "VAL-C-08",
        "VAL-C-09",
    }
    # Unknown chain names became independent gyms; no chain was created.
    assert gyms.get(external_code="VAL-B-01").chain is None
    assert gyms.get(external_code="VAL-A-04").chain == chains["A"]
    assert GymChain.objects.count() == 4
    assert hashlib.sha256(SAMPLE.read_bytes()).hexdigest() == digest


def test_uploading_the_same_file_again_applies_nothing(admin, city, chains):
    assert post(admin, form(city, dry_run=None)).json() == {"applied": 60}
    before = database_snapshot()

    with database_guard(GYM_IMPORT_INSERT):
        again = post(admin, form(city, dry_run=None))

    assert again.status_code == 200
    assert again.json() == {"applied": 0}
    assert database_snapshot() == before
    # The preview shows why: every row is identical to a gym already saved.
    preview = post(admin, form(city)).json()
    assert preview["summary"]["duplicates"] == 60 and preview["summary"]["to_create"] == 0
    saved_ids = {str(pk) for pk in Gym.objects.values_list("pk", flat=True)}
    assert {r["duplicate_of_gym_id"] for r in preview["rows"]} == saved_ids
    assert {r["action"] for r in preview["rows"]} == {"duplicate"}


def test_file_with_new_and_already_saved_rows_applies_only_the_new_ones(admin, city):
    first = csv_bytes(row("One", external_code="X1"))
    assert post(admin, form(city, first, dry_run=None)).json() == {"applied": 1}
    both = csv_bytes(row("One", external_code="X1"), row("Two", external_code="X2"))
    assert post(admin, form(city, both, dry_run=None)).json() == {"applied": 1}
    assert sorted(Gym.objects.values_list("name", flat=True)) == ["One", "Two"]


def test_any_invalid_row_rejects_the_import_and_lists_the_errors(admin, city, chains):
    Gym.objects.create(city=city, name="Saved", external_code="X9")
    content = csv_bytes(
        row("Fine", chain="Chain A"),
        row("x" * 121, chain="Unknown"),
        row("Saved"),  # the saved gym, without its external code
        row("Only warned", chain="Unknown"),
    )
    before = database_snapshot()
    with database_guard(GYM_IMPORT_INSERT):
        response = post(admin, form(city, content, dry_run=None))
    assert response.status_code == 400
    assert response.json() == {
        "errors": {
            "file": ["2 rows have errors; nothing was saved."],
            "rows": [
                {
                    "line": 3,
                    "errors": {
                        "name": ["Ensure this value has at most 120 characters (it has 121)."]
                    },
                },
                {
                    "line": 4,
                    "errors": {
                        "non_field_errors": ["Constraint “gym_city_location_unique” is violated."]
                    },
                },
            ],
        }
    }
    assert database_snapshot() == before


def test_single_invalid_row_message(admin, city):
    response = post(admin, form(city, csv_bytes(row("")), dry_run=None))
    assert response.json()["errors"]["file"] == ["1 row has errors; nothing was saved."]


def test_unknown_chains_alone_do_not_block_the_import(admin, city):
    content = csv_bytes(row("One", chain="Nobody"), row("Two", chain="Chain\tZ"))
    assert post(admin, form(city, content, dry_run=None)).json() == {"applied": 2}
    assert not Gym.objects.filter(chain__isnull=False).exists()
    assert not GymChain.objects.exists()


@pytest.mark.parametrize("account", ACCOUNTS)
def test_only_staff_allowed_to_add_gyms_may_import(city, account):
    factory, _, may_add_gym = ACCOUNTS[account]
    user = factory()
    response = post(client_for(user), form(city, dry_run=None))
    if may_add_gym:
        assert response.json() == {"applied": 60}
        assert Gym.objects.count() == 60
    else:
        assert response.status_code == (401 if user is None else 403)
        assert not Gym.objects.exists()


def test_changes_made_after_the_first_check_are_caught_at_commit(admin, city, monkeypatch):
    original = csv_import._validate_records
    calls = []

    def validate_records(*args, **kwargs):
        result = original(*args, **kwargs)
        if not calls:  # another admin saves a clashing gym before the write transaction
            Gym.objects.create(city=city, name="Two")
        calls.append(1)
        return result

    monkeypatch.setattr(csv_import, "_validate_records", validate_records)
    content = csv_bytes(row("One", external_code="X1"), row("Two", external_code="X2"))
    response = post(admin, form(city, content, dry_run=None))
    assert response.status_code == 400
    assert [r["line"] for r in response.json()["errors"]["rows"]] == [3]
    assert list(Gym.objects.values_list("name", flat=True)) == ["Two"]


def test_conflict_at_insert_time_is_a_400(admin, city):
    Gym.objects.create(city=city, name="One")
    # As if another request saved it after the recheck: only the database notices.
    with patch.object(csv_import._SavedGyms, "conflicts", return_value=([], [])):
        response = post(admin, form(city, csv_bytes(row("One", external_code="X1")), dry_run=None))
    assert response.status_code == 400
    assert response.json() == {"errors": {"non_field_errors": [CONFLICT_MESSAGE]}}
    assert Gym.objects.count() == 1


# Updates


def test_mixed_import_keeps_ids_dates_and_memberships(admin, city, chains):
    member = make_user("member@example.com")
    saved = Gym.objects.create(
        city=city,
        chain=chains["C"],
        name="Old Name",
        address="Old Street",
        postal_code="1",
        external_code="VAL-A-01",
    )
    membership = GymMembership.objects.create(user=member, gym=saved)
    response = post(admin, form(city, dry_run=None))
    assert response.json() == {"applied": 60}  # 59 created + 1 updated
    updated = Gym.objects.get(external_code="VAL-A-01")
    assert (updated.pk, updated.created_at) == (saved.pk, saved.created_at)
    assert updated.updated_at > saved.updated_at
    saved.refresh_from_db()
    assert (saved.name, saved.address, saved.postal_code, saved.chain) == (
        "Gym A01",
        "Test Street A01, 1",
        "",  # cleared: the sample has no postal codes
        chains["A"],
    )
    assert GymMembership.objects.get(pk=membership.pk).gym_id == saved.pk
    assert Gym.objects.filter(city=city).count() == 60


def test_repeated_uploads_of_an_edited_file(admin, city, chains):
    assert post(admin, form(city, dry_run=None)).json() == {"applied": 60}
    original_ids = set(Gym.objects.values_list("pk", flat=True))
    # Normalize line endings before editing the sample.
    edited = SAMPLE.read_bytes().replace(b"\r\n", b"\n")
    for old, new in [
        (b"Gym D05,", b"Gym D05 Renamed,"),  # name
        (b'"Test Street A05, 1",,', b",,"),  # address cleared
        (b",,Chain Z,", b",,Chain A,"),  # unknown chain now matches
        (b",,Chain D,true\nVAL-D-10", b",,,false\nVAL-D-10"),  # independent and inactive
    ]:
        assert edited.count(old) == 1
        edited = edited.replace(old, new)
    edited += b"VAL-E-01,Gym E01,,,Chain A,true\n"  # a new gym

    preview = post(admin, form(city, edited)).json()
    assert (preview["summary"]["to_update"], preview["summary"]["to_create"]) == (4, 1)
    assert {
        r["gym"]["external_code"]: [c["field"] for c in r["changes"]]
        for r in preview["rows"]
        if r["action"] == "update"
    } == {
        "VAL-D-05": ["name"],
        "VAL-A-05": ["address"],
        "VAL-B-01": ["chain"],
        "VAL-D-09": ["is_active", "chain"],
    }
    assert post(admin, form(city, edited, dry_run=None)).json() == {"applied": 5}
    assert original_ids < set(Gym.objects.values_list("pk", flat=True))  # nothing replaced
    d09 = Gym.objects.get(external_code="VAL-D-09")
    assert (d09.chain, d09.is_active) == (None, False)

    before = database_snapshot()
    with database_guard(GYM_IMPORT_INSERT):
        assert post(admin, form(city, edited, dry_run=None)).json() == {"applied": 0}
    assert database_snapshot() == before


def saved_pair_and_clashing_file(city):
    Gym.objects.create(city=city, name="First", external_code="X1")
    Gym.objects.create(city=city, name="Taken")
    return csv_bytes(
        row("Brand new", external_code="X9"),
        row("Taken", external_code="X1"),  # the database refuses this update
    )


def test_failed_update_returns_400_and_saves_nothing(admin, city):
    content = saved_pair_and_clashing_file(city)
    before = database_snapshot()
    with patch.object(csv_import._SavedGyms, "conflicts", return_value=([], [])):
        response = post(admin, form(city, content, dry_run=None))
    assert response.status_code == 400
    assert response.json() == {"errors": {"non_field_errors": [CONFLICT_MESSAGE]}}
    assert database_snapshot() == before


def test_unexpected_failure_during_updates_returns_500_and_saves_nothing(admin, city):
    content = saved_pair_and_clashing_file(city).replace(b"Taken,", b"Renamed,")
    before = database_snapshot()
    with patch.object(QuerySet, "bulk_update", side_effect=RuntimeError("disk full")):
        response = post(admin, form(city, content, dry_run=None))
    assert response.status_code == 500
    assert response.json() == {"errors": {"detail": "Internal server error."}}
    assert database_snapshot() == before
