import hashlib
import uuid
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection
from django.db.models.query import QuerySet
from django.test import Client

from apps.accounts.models import User
from apps.gyms import csv_import
from apps.gyms.models import Gym, GymChain, GymImport
from apps.location.models import City, Country
from common.serializers import CONFLICT_MESSAGE

from .csv_helpers import SAMPLE, csv_bytes, database_snapshot, row
from .test_catalogue_writes import PASSWORD, client_for, make_user
from .test_gym_import_api import form, post

pytestmark = pytest.mark.django_db

SAMPLE_SHA256 = hashlib.sha256(SAMPLE.read_bytes()).hexdigest()
ADMIN_URL = "/admin/gyms/gymimport/"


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
def importer():
    return make_user("importer@example.com", is_staff=True, perms=("add_gym",))


def import_(client, city, content=None, **changes):
    return post(client, form(city, content, **({"dry_run": None} | changes)))


# What is recorded


def test_successful_import_is_recorded_with_its_counts(importer, city, chains):
    response = import_(client_for(importer), city)
    assert response.json() == {"applied": 60}

    record = GymImport.objects.get()
    assert record.result == "SUCCEEDED"
    assert (record.user, record.user_email) == (importer, "importer@example.com")
    assert (record.city, record.city_name) == (city, "Test City 1")
    assert (record.file_name, record.file_size, record.file_sha256) == (
        "gyms.csv",
        len(SAMPLE.read_bytes()),
        SAMPLE_SHA256,
    )
    counts = ("total_rows", "created_count", "updated_count", "duplicate_count", "invalid_count")
    assert [getattr(record, name) for name in counts] == [60, 60, 0, 0, 0]
    assert record.errors == []
    assert len(record.warnings) == 15
    assert record.warnings[0] == {
        "line": 7,
        "message": "Chain 'Chain Z' does not match an existing chain; the gym will be independent.",
    }
    assert {
        "line": 18,
        "message": (
            "Chain 'Chain B\\nAnnex' does not match an existing chain; the gym will be independent."
        ),
    } in record.warnings


def test_repeated_upload_is_recorded_as_a_success_with_nothing_applied(importer, city, chains):
    client = client_for(importer)
    import_(client, city)
    assert import_(client, city).json() == {"applied": 0}
    latest = GymImport.objects.order_by("-created_at").first()
    assert (latest.result, latest.created_count, latest.duplicate_count) == ("SUCCEEDED", 0, 60)
    assert GymImport.objects.count() == 2


def test_success_record_is_saved_in_the_import_transaction(importer, city, monkeypatch):
    original = GymImport.save
    seen = []

    def save(record, *args, **kwargs):
        seen.append((record.result, len(connection.atomic_blocks), Gym.objects.count()))
        return original(record, *args, **kwargs)

    monkeypatch.setattr(GymImport, "save", save)
    baseline = len(connection.atomic_blocks)
    import_(client_for(importer), city, csv_bytes(row("One"), row("Two")))
    # Saved inside the write transaction, after the gyms it describes.
    assert seen == [("SUCCEEDED", baseline + 1, 2)]


def test_gym_changes_are_rolled_back_if_their_history_cannot_be_saved(importer, city):
    original = GymImport.save

    def save(record, *args, **kwargs):
        if record.result == "SUCCEEDED":
            raise DatabaseError("disk full")
        return original(record, *args, **kwargs)

    with patch.object(GymImport, "save", save):
        response = import_(client_for(importer), city, csv_bytes(row("One")))
    assert response.status_code == 500
    assert not Gym.objects.exists()
    [record] = GymImport.objects.all()
    assert record.result == "FAILED"
    assert record.created_count == 0


def test_failed_import_is_recorded_after_the_rollback(importer, city, chains):
    Gym.objects.create(city=city, name="Saved", external_code="X1")
    before = database_snapshot()
    content = csv_bytes(
        row("Fine", chain="Chain A"),
        row("x" * 121, chain="Unknown"),
        row("Saved"),  # the saved gym without its external code
    )
    upload = SimpleUploadedFile("Bad <gyms>.csv", content, content_type="text/csv")
    response = import_(client_for(importer), city, file=upload)

    assert response.status_code == 400
    assert database_snapshot() == before  # no gym saved or changed
    record = GymImport.objects.get()
    assert record.result == "FAILED"
    assert (record.user, record.city, record.file_name) == (importer, city, "Bad <gyms>.csv")
    assert record.file_sha256 == hashlib.sha256(content).hexdigest()
    counts = ("total_rows", "created_count", "updated_count", "duplicate_count", "invalid_count")
    assert [getattr(record, name) for name in counts] == [3, 0, 0, 0, 2]
    assert record.errors == [
        {
            "line": 3,
            "field": "name",
            "message": "Ensure this value has at most 120 characters (it has 121).",
        },
        {
            "line": 4,
            "field": None,
            "message": "Constraint “gym_city_location_unique” is violated.",
        },
    ]
    assert record.warnings == [
        {
            "line": 3,
            "message": "Chain 'Unknown' does not match an existing chain; the gym will be "
            "independent.",
        }
    ]


def test_failure_inside_the_write_transaction_keeps_its_record(importer, city, monkeypatch):
    original = csv_import._validate_records
    calls = []

    def validate_records(*args, **kwargs):
        calls.append(1)
        result = original(*args, **kwargs)
        if len(calls) == 1:  # saved by someone else just before the write transaction
            Gym.objects.create(city=city, name="Two")
        return result

    monkeypatch.setattr(csv_import, "_validate_records", validate_records)
    response = import_(
        client_for(importer), city, csv_bytes(row("One"), row("Two", external_code="X2"))
    )
    assert response.status_code == 400
    assert list(Gym.objects.values_list("name", flat=True)) == ["Two"]  # "One" rolled back
    record = GymImport.objects.get()
    assert (record.result, record.invalid_count, record.created_count) == ("FAILED", 1, 0)
    assert [(e["line"], e["field"]) for e in record.errors] == [(3, None)]


def test_database_conflict_at_commit_is_recorded(importer, city):
    Gym.objects.create(city=city, name="One")
    with patch.object(csv_import._SavedGyms, "conflicts", return_value=([], [])):
        response = import_(client_for(importer), city, csv_bytes(row("One", external_code="X1")))
    assert response.status_code == 400
    record = GymImport.objects.get()
    assert record.result == "FAILED"
    assert record.errors == [{"line": None, "field": None, "message": CONFLICT_MESSAGE}]
    assert Gym.objects.count() == 1


def test_unexpected_error_is_recorded_without_its_message(importer, city):
    Gym.objects.create(city=city, name="First", external_code="X1")
    content = csv_bytes(row("New"), row("Renamed", external_code="X1"))
    with patch.object(QuerySet, "bulk_update", side_effect=RuntimeError("secret SQL detail")):
        response = import_(client_for(importer), city, content)
    assert response.status_code == 500
    record = GymImport.objects.get()
    assert record.result == "FAILED"
    assert record.errors == [
        {
            "line": None,
            "field": None,
            "message": "Unexpected error (RuntimeError); nothing was saved.",
        }
    ]
    assert "secret" not in str(record.errors)
    assert list(Gym.objects.values_list("name", flat=True)) == ["First"]


def test_unknown_city_is_recorded_without_a_city(importer, city):
    response = import_(client_for(importer), city, city_id=str(uuid.uuid4()))
    assert response.status_code == 400
    record = GymImport.objects.get()
    assert (record.result, record.city, record.city_name) == ("FAILED", None, "")
    assert record.errors == [{"line": None, "field": "city", "message": "Choose an existing city."}]
    assert record.file_sha256 == SAMPLE_SHA256


def test_oversized_file_is_recorded_with_the_hash_of_the_whole_file(importer, city):
    content = csv_bytes(row("Gym")) + b"\n" * csv_import.MAX_FILE_BYTES
    response = import_(client_for(importer), city, content)
    assert response.status_code == 400
    record = GymImport.objects.get()
    assert (record.file_size, record.file_sha256) == (
        len(content),
        hashlib.sha256(content).hexdigest(),
    )


def test_previews_are_not_recorded(importer, city):
    client = client_for(importer)
    assert post(client, form(city)).status_code == 200
    assert post(client, form(city, csv_bytes(row("")))).status_code == 200  # invalid rows
    assert post(client, form(city, b"")).status_code == 400  # unreadable file
    assert not GymImport.objects.exists()


@pytest.mark.parametrize(
    "user",
    [
        lambda: None,
        lambda: make_user("member@example.com"),
        lambda: make_user("staff@example.com", is_staff=True),
        lambda: make_user("viewer@example.com", is_staff=True, perms=("view_gymimport",)),
    ],
    ids=["anonymous", "member", "staff without add_gym", "history viewer"],
)
def test_unauthorized_requests_are_not_recorded(city, user):
    response = import_(client_for(user()), city)
    assert response.status_code in (401, 403)
    assert not GymImport.objects.exists()
    assert not Gym.objects.exists()


def test_history_survives_deleting_the_uploader_and_the_city(importer, city):
    import_(client_for(importer), city, b"")  # failed: no gyms keep the city
    importer.delete()
    city.delete()
    record = GymImport.objects.get()
    assert (record.user, record.user_email) == (None, "importer@example.com")
    assert (record.city, record.city_name) == (None, "Test City 1")


# Django admin


def browser_for(user):
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def history(importer, city, chains):
    client = client_for(importer)
    import_(client, city)
    import_(client, city, csv_bytes(row("<script>alert(1)</script>", chain="<b>Nope</b>"), row("")))
    return GymImport.objects.get(result="SUCCEEDED"), GymImport.objects.get(result="FAILED")


@pytest.mark.parametrize(
    ("user", "status"),
    [
        (lambda: make_user("member@example.com"), 302),  # not staff: sent to the admin login
        (lambda: make_user("staff@example.com", is_staff=True), 403),
        (lambda: make_user("gyms@example.com", is_staff=True, perms=("add_gym",)), 403),
        (lambda: make_user("v@example.com", is_staff=True, perms=("view_gymimport",)), 200),
        (lambda: make_user("g@example.com", is_staff=True, group_perms=("view_gymimport",)), 200),
        (lambda: User.objects.create_superuser("root@example.com", PASSWORD), 200),
    ],
    ids=["member", "staff", "importer", "viewer", "viewer by group", "superuser"],
)
def test_history_follows_the_admin_view_permission(history, user, status):
    success, failure = history
    browser = browser_for(user())
    assert browser.get(ADMIN_URL).status_code == status
    assert browser.get(f"{ADMIN_URL}{failure.pk}/change/").status_code == status


def test_history_is_read_only_even_for_superusers(history):
    success, _ = history
    browser = browser_for(User.objects.create_superuser("root@example.com", PASSWORD))
    before = list(GymImport.objects.values())
    assert browser.get(f"{ADMIN_URL}add/").status_code == 403
    assert browser.post(f"{ADMIN_URL}add/", {"result": "SUCCEEDED"}).status_code == 403
    assert browser.get(f"{ADMIN_URL}{success.pk}/delete/").status_code == 403
    assert browser.post(f"{ADMIN_URL}{success.pk}/delete/", {"post": "yes"}).status_code == 403
    page = browser.get(f"{ADMIN_URL}{success.pk}/change/")
    assert page.status_code == 200
    assert 'name="_save"' not in page.content.decode()
    assert (
        browser.post(f"{ADMIN_URL}{success.pk}/change/", {"file_name": "changed.csv"}).status_code
        == 403
    )
    changelist = browser.get(ADMIN_URL).content.decode()
    assert "delete_selected" not in changelist
    assert list(GymImport.objects.values()) == before


def test_history_pages_show_the_import_details_escaped(history, importer):
    success, failure = history
    browser = browser_for(User.objects.create_superuser("root@example.com", PASSWORD))
    changelist = browser.get(ADMIN_URL).content.decode()
    assert "importer@example.com" in changelist
    assert "60 / 0 / 0 / 0" in changelist and "0 / 0 / 0 / 1" in changelist
    assert "Succeeded" in changelist and "Failed" in changelist

    detail = browser.get(f"{ADMIN_URL}{failure.pk}/change/").content.decode()
    assert failure.file_sha256 in detail and "Test City 1" in detail
    assert "This field cannot be blank." in detail
    # Values from the uploaded file are shown as text, never as markup.
    assert "<b>Nope</b>" not in detail and "&lt;b&gt;Nope&lt;/b&gt;" in detail
    assert "<script>" not in detail

    success_page = browser.get(f"{ADMIN_URL}{success.pk}/change/").content.decode()
    assert "Chain &#x27;Chain Z&#x27; does not match" in success_page


def test_history_can_be_searched_filtered_and_exported(history):
    success, failure = history
    browser = browser_for(User.objects.create_superuser("root@example.com", PASSWORD))
    by_hash = browser.get(ADMIN_URL, {"q": SAMPLE_SHA256}).context["cl"].result_list
    assert list(by_hash) == [success]
    failed = browser.get(ADMIN_URL, {"result__exact": "FAILED"}).context["cl"].result_list
    assert list(failed) == [failure]
    export = browser.post(
        ADMIN_URL, {"action": "export_csv", "_selected_action": [success.pk, failure.pk]}
    )
    assert export.status_code == 200
    lines = export.content.decode("utf-8-sig").splitlines()
    assert lines[0].startswith("Import ID,Imported at (UTC),Result,Uploader,City")
    assert len(lines) == 3


def test_history_viewers_need_add_gym_to_import(city):
    viewer = make_user("viewer@example.com", is_staff=True, perms=("view_gymimport",))
    assert viewer.has_perm("gyms.view_gymimport") and not viewer.has_perm("gyms.add_gym")
    assert post(client_for(viewer), form(city, dry_run=None)).status_code == 403
