import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms.models import UserGym
from apps.gyms.tests.factories import make_gym, make_user_gym
from apps.location.models import City, Country

pytestmark = pytest.mark.django_db


@pytest.fixture
def access_setup():
    country = Country.objects.create(name="Spain", iso_code="ES")
    city = City.objects.create(country=country, name="Café Town")
    gym = make_gym(city=city, name="Café Gym")
    other_gym = make_gym(city=city, name="Corner Gym")
    user = User.objects.create_user(
        "user@example.com", "TestPassword123!", email_verified_at=timezone.now()
    )
    client = APIClient()
    client.force_authenticate(user)
    return client, user, gym, other_gym


def save_gym(client, gym, **extra):
    return client.post("/api/v1/users/me/gyms/", {"gym_id": str(gym.pk), **extra}, format="json")


def test_access_type_is_set_on_add_and_shown_in_saved_list(access_setup):
    client, user, gym, other_gym = access_setup
    day_pass = save_gym(client, gym, access_type="DAY_PASS")
    assert day_pass.status_code == 201, day_pass.data
    assert day_pass.data["access_type"] == "DAY_PASS"
    # New entries require an explicit valid access type.
    unspecified = save_gym(client, other_gym)
    assert unspecified.status_code == 400
    unspecified = save_gym(client, other_gym, access_type="MEMBERSHIP")
    assert unspecified.status_code == 201, unspecified.data
    assert unspecified.data["access_type"] == "MEMBERSHIP"
    listed = {
        row["gym"]["id"]: row["access_type"] for row in client.get("/api/v1/users/me/gyms/").data
    }
    assert listed == {str(gym.pk): "DAY_PASS", str(other_gym.pk): "MEMBERSHIP"}
    invalid = save_gym(client, make_gym(city=gym.city, name="New"), access_type="VIP")
    assert invalid.status_code == 400
    assert "access_type" in invalid.data["errors"]
    assert UserGym.objects.filter(user=user).count() == 2


def test_access_type_can_be_changed_only_by_its_owner(access_setup):
    client, user, gym, other_gym = access_setup
    saved = save_gym(client, gym, access_type="DAY_PASS").data
    url = f"/api/v1/users/me/gyms/{saved['id']}/"

    changed = client.patch(url, {"access_type": "MEMBERSHIP"}, format="json")
    assert changed.status_code == 200, changed.data
    assert changed.data == {**saved, "access_type": "MEMBERSHIP"}
    assert client.get("/api/v1/users/me/gyms/").data[0]["access_type"] == "MEMBERSHIP"
    # The saved gym itself cannot be swapped through this endpoint.
    moved = client.patch(
        url, {"gym_id": str(other_gym.pk), "access_type": "DAY_PASS"}, format="json"
    )
    assert moved.status_code == 200, moved.data
    membership = UserGym.objects.get(pk=saved["id"])
    assert (membership.gym_id, membership.access_type) == (gym.pk, "DAY_PASS")
    assert membership.updated_at > membership.created_at

    assert client.patch(url, {"access_type": "VIP"}, format="json").status_code == 400
    assert client.put(url, {"access_type": "MEMBERSHIP"}, format="json").status_code == 405
    gym.is_active = False
    gym.save()
    assert client.patch(url, {"access_type": "DAY_PASS"}, format="json").status_code == 200

    other = APIClient()
    other.force_authenticate(User.objects.create_user("user2@example.com", "TestPassword123!"))
    assert other.patch(url, {"access_type": "MEMBERSHIP"}, format="json").status_code == 404
    assert APIClient().patch(url, {"access_type": "MEMBERSHIP"}, format="json").status_code == 401
    membership.refresh_from_db()
    assert membership.access_type == "DAY_PASS"
    with pytest.raises(IntegrityError), transaction.atomic():
        UserGym.objects.filter(pk=membership.pk).update(access_type="VIP")


def test_admin_shows_filters_and_exports_access_type(access_setup):
    _, user, gym, other_gym = access_setup
    day_pass = make_user_gym(user=user, gym=gym, access_type="DAY_PASS")
    make_user_gym(user=user, gym=other_gym)
    client = Client()
    client.force_login(User.objects.create_superuser("admin@example.com", "TestPassword123!"))
    changelist = client.get("/admin/gyms/usergym/")
    assert changelist.status_code == 200
    assert len(changelist.context["cl"].queryset) == 2
    filtered = client.get("/admin/gyms/usergym/", {"access_type__exact": "DAY_PASS"})
    assert list(filtered.context["cl"].queryset) == [day_pass]
    detail = client.get(f"/admin/gyms/usergym/{day_pass.pk}/change/")
    assert detail.status_code == 200
    assert "Day pass" in detail.content.decode()
    export = client.post(
        "/admin/gyms/usergym/",
        {"action": "export_csv", "_selected_action": [str(day_pass.pk)]},
    )
    header, row = export.content.decode("utf-8-sig").splitlines()
    assert "Access type" in header.split(",")
    assert "DAY_PASS" in row.split(",")


@pytest.mark.django_db(transaction=True)
def test_initial_migration_builds_the_new_models_from_zero():
    executor = MigrationExecutor(connection)
    assert executor.loader.graph.leaf_nodes("gyms") == [("gyms", "0001_initial")]
    try:
        executor.migrate([("gyms", None)])
        assert "gyms_usergym" not in connection.introspection.table_names()
        executor = MigrationExecutor(connection)
        executor.migrate([("gyms", "0001_initial")])
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
    tables = connection.introspection.table_names()
    assert "gyms_usergym" in tables and "gyms_gymmembership" not in tables
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, "gyms_gym")
    assert {
        "gym_location_unique",
        "gym_coordinate_pair",
        "gym_latitude_range",
        "gym_longitude_range",
        "gym_city_chain_active",
    } <= set(constraints)
