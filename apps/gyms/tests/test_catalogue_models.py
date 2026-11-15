import csv
import io
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms.csv_import import (
    COLUMNS,
    OPTIONAL_COLUMNS,
    GymCsvRowsInvalid,
    import_gym_csv,
    validate_gym_csv,
)
from apps.gyms.models import Gym, GymImport, UserGym
from apps.gyms.tests.factories import make_chain, make_gym
from apps.location.models import City, Country

pytestmark = pytest.mark.django_db


@pytest.fixture
def city():
    return City.objects.create(
        country=Country.objects.create(iso_code="ES", name="Spain"), name="city-a"
    )


def gym_csv(**values):
    content = io.StringIO(newline="")
    writer = csv.DictWriter(content, fieldnames=[*COLUMNS, *OPTIONAL_COLUMNS])
    writer.writeheader()
    writer.writerow(
        {
            "slug": "city-a-gym-one",
            "name": "Gym One",
            "address": "1 Test Street",
            "postal_code": "00001",
            "chain_slug": "",
            "is_active": "true",
            "website_url": "https://gym-one.example.com",
            "latitude": "",
            "longitude": "",
            **values,
        }
    )
    return io.BytesIO(content.getvalue().encode())


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [
        ("90.000001", "0"),
        ("-90.000001", "0"),
        ("0", "180.000001"),
        ("0", "-180.000001"),
        ("10", None),
        (None, "20"),
    ],
)
def test_coordinate_constraints_apply_in_validation_and_in_sql(city, latitude, longitude):
    gym = Gym(
        city=city,
        name="Gym",
        slug="gym",
        address="1 Street",
        latitude=latitude,
        longitude=longitude,
    )
    with pytest.raises(ValidationError):
        gym.full_clean()
    with pytest.raises(IntegrityError), transaction.atomic():
        gym.save()
    assert not Gym.objects.exists()


@pytest.mark.parametrize(
    ("latitude", "longitude"), [(None, None), ("-90", "-180"), ("90", "180"), ("0", "0")]
)
def test_optional_coordinates_and_inclusive_bounds_are_valid(city, latitude, longitude):
    gym = Gym(
        city=city,
        name="Gym",
        slug="gym",
        address="1 Street",
        latitude=latitude,
        longitude=longitude,
    )
    gym.full_clean()
    gym.save()
    gym.refresh_from_db()
    assert gym.latitude == (Decimal(latitude) if latitude is not None else None)
    assert gym.longitude == (Decimal(longitude) if longitude is not None else None)


def test_slugs_are_global_while_chain_names_may_repeat(city):
    first = make_chain(name="Chain A", slug="chain-a")
    second = make_chain(name="Chain A", slug="chain-b")
    assert first.pk != second.pk
    with pytest.raises(IntegrityError), transaction.atomic():
        make_chain(name="Another", slug="chain-a")
    make_gym(city=city, slug="gym-one")
    other_city = City.objects.create(country=city.country, name="city-b")
    with pytest.raises(IntegrityError), transaction.atomic():
        make_gym(city=other_city, slug="gym-one")


def test_api_accepts_the_extended_catalogue_fields_and_validates_them(city):
    client = APIClient()
    client.force_authenticate(
        User.objects.create_superuser("admin@example.com", "TestPassword123!")
    )
    chain = client.post(
        "/api/v1/gym-chains/",
        {
            "name": "Chain A",
            "slug": "chain-a",
            "website_url": "https://chain-a.example.com",
            "is_active": True,
        },
        format="json",
    )
    assert chain.status_code == 201, chain.data
    data = {
        "city": str(city.pk),
        "chain": chain.data["id"],
        "name": "Gym One",
        "slug": "gym-one",
        "address": "1 Test Street",
        "website_url": "https://gym-one.example.com",
        "latitude": "12.345678",
        "longitude": "-98.765432",
    }
    created = client.post("/api/v1/gyms/", data, format="json")
    assert created.status_code == 201, created.data
    assert created.data["latitude"] == "12.345678"
    assert created.data["longitude"] == "-98.765432"
    assert created.data["website_url"] == data["website_url"]
    invalid = client.post(
        "/api/v1/gyms/", {**data, "slug": "other", "longitude": None}, format="json"
    )
    assert invalid.status_code == 400
    assert "gym_coordinate_pair" in str(invalid.data)
    required = client.post(
        "/api/v1/gyms/", {"city": str(city.pk), "name": "Missing"}, format="json"
    )
    assert required.status_code == 400
    assert {"slug", "address"} <= set(required.data["errors"])


def test_csv_round_trips_urls_coordinates_and_chain_slugs_without_rewriting(city):
    chain = make_chain(name="Shared name", slug="chain-one")
    make_chain(name="Shared name", slug="chain-two")
    values = {"chain_slug": "chain-one", "latitude": "12.345678", "longitude": "-98.765432"}
    result = import_gym_csv(gym_csv(**values), city=city)
    gym = Gym.objects.get()
    assert result.applied == 1 and gym.chain == chain
    assert (gym.latitude, gym.longitude) == (Decimal("12.345678"), Decimal("-98.765432"))
    assert gym.website_url == "https://gym-one.example.com"
    before = list(Gym.objects.values())
    assert import_gym_csv(gym_csv(**values), city=city).applied == 0
    assert list(Gym.objects.values()) == before
    assert GymImport.objects.count() == 2


def test_import_cannot_move_a_slug_owned_by_another_city(city):
    other_city = City.objects.create(country=city.country, name="city-b")
    gym = make_gym(city=other_city, slug="city-a-gym-one", name="Existing")
    with pytest.raises(GymCsvRowsInvalid):
        import_gym_csv(gym_csv(), city=city)
    gym.refresh_from_db()
    assert gym.city_id == other_city.pk and gym.name == "Existing"
    assert Gym.objects.count() == 1
    assert GymImport.objects.get().result == "FAILED"


@pytest.mark.parametrize(
    ("latitude", "longitude"), [("10", ""), ("91", "0"), ("NaN", "0"), ("0.0000001", "0")]
)
def test_csv_rejects_invalid_coordinates_without_writes(city, latitude, longitude):
    result = validate_gym_csv(gym_csv(latitude=latitude, longitude=longitude), city=city)
    assert len(result.invalid_rows) == 1
    assert not Gym.objects.exists()


@pytest.mark.parametrize("latitude", ["wrong", "NaN", "91"])
def test_invalid_coordinates_are_serializable_in_api_previews(city, latitude):
    from django.core.files.uploadedfile import SimpleUploadedFile

    client = APIClient()
    client.force_authenticate(
        User.objects.create_superuser("admin@example.com", "TestPassword123!")
    )
    response = client.post(
        "/api/v1/gyms/import/",
        {
            "city_id": str(city.pk),
            "dry_run": "true",
            "file": SimpleUploadedFile(
                "gyms.csv",
                gym_csv(latitude=latitude, longitude="0").read(),
                content_type="text/csv",
            ),
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    row = response.data["rows"][0]
    assert row["action"] == "error" and "latitude" in row["errors"]
    assert row["gym"]["latitude"] is None
    assert not Gym.objects.exists() and not GymImport.objects.exists()


@pytest.mark.parametrize("access_type", ["", "VIP"])
def test_user_gym_requires_a_valid_access_type_in_sql(city, access_type):
    user = User.objects.create_user("user@example.com", "TestPassword123!")
    gym = make_gym(city=city)
    with pytest.raises(IntegrityError), transaction.atomic():
        UserGym.objects.create(user=user, gym=gym, access_type=access_type)


def test_new_user_gyms_require_access_type_and_existing_entries_can_keep_it(city):
    user = User.objects.create_user("user@example.com", "TestPassword123!")
    first, second = make_gym(city=city), make_gym(city=city)
    client = APIClient()
    client.force_authenticate(user)
    url = "/api/v1/users/me/gyms/"
    assert client.post(url, {"gym_id": str(first.pk)}, format="json").status_code == 400
    assert (
        client.post(url, {"gym_id": str(first.pk), "access_type": ""}, format="json").status_code
        == 400
    )
    saved = client.post(url, {"gym_id": str(first.pk), "access_type": "DAY_PASS"}, format="json")
    assert saved.status_code == 201, saved.data
    assert user.user_gyms.get().pk == first.user_gyms.get().pk
    assert client.put(url, {"gyms": [{"gym_id": str(first.pk)}]}, format="json").status_code == 200
    assert client.put(url, {"gyms": [{"gym_id": str(second.pk)}]}, format="json").status_code == 400
    assert user.user_gyms.get().access_type == "DAY_PASS"


def test_inactive_chains_hide_gyms_and_prevent_new_joins(city):
    chain = make_chain(name="Hidden", is_active=False)
    gym = make_gym(city=city, chain=chain)
    client = APIClient()
    assert client.get("/api/v1/gym-chains/").data["count"] == 0
    assert client.get("/api/v1/gyms/").data["count"] == 0
    client.force_authenticate(User.objects.create_user("user@example.com", "TestPassword123!"))
    assert (
        client.post(
            "/api/v1/users/me/gyms/",
            {"gym_id": str(gym.pk), "access_type": "MEMBERSHIP"},
            format="json",
        ).status_code
        == 400
    )
