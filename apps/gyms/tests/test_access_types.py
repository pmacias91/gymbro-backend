import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms.models import Gym, GymMembership
from apps.location.models import City, Country

pytestmark = pytest.mark.django_db


@pytest.fixture
def access_setup():
    country = Country.objects.create(name="Spain", iso_code="ES")
    city = City.objects.create(country=country, name="Café Town")
    gym = Gym.objects.create(city=city, name="Café Gym")
    other_gym = Gym.objects.create(city=city, name="Corner Gym")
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
    # Optional on add: clients that only send the gym keep working.
    unspecified = save_gym(client, other_gym)
    assert unspecified.status_code == 201, unspecified.data
    assert unspecified.data["access_type"] == ""
    listed = {
        row["gym"]["id"]: row["access_type"] for row in client.get("/api/v1/users/me/gyms/").data
    }
    assert listed == {str(gym.pk): "DAY_PASS", str(other_gym.pk): ""}
    invalid = save_gym(client, Gym.objects.create(city=gym.city, name="New"), access_type="VIP")
    assert invalid.status_code == 400
    assert "access_type" in invalid.data["errors"]
    assert GymMembership.objects.filter(user=user).count() == 2


def test_access_type_can_be_changed_only_by_its_owner(access_setup):
    client, user, gym, other_gym = access_setup
    saved = save_gym(client, gym, access_type="DAY_PASS").data
    url = f"/api/v1/users/me/gyms/{saved['id']}/"

    changed = client.patch(url, {"access_type": "MEMBERSHIP"}, format="json")
    assert changed.status_code == 200, changed.data
    assert changed.data == {**saved, "access_type": "MEMBERSHIP"}
    assert client.get("/api/v1/users/me/gyms/").data[0]["access_type"] == "MEMBERSHIP"
    # The saved gym itself cannot be swapped through this endpoint.
    moved = client.patch(url, {"gym_id": str(other_gym.pk), "access_type": ""}, format="json")
    assert moved.status_code == 200, moved.data
    membership = GymMembership.objects.get(pk=saved["id"])
    assert (membership.gym_id, membership.access_type) == (gym.pk, "")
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
        GymMembership.objects.filter(pk=membership.pk).update(access_type="VIP")


def test_admin_shows_filters_and_exports_access_type(access_setup):
    _, user, gym, other_gym = access_setup
    day_pass = GymMembership.objects.create(user=user, gym=gym, access_type="DAY_PASS")
    GymMembership.objects.create(user=user, gym=other_gym)
    client = Client()
    client.force_login(User.objects.create_superuser("admin@example.com", "TestPassword123!"))
    changelist = client.get("/admin/gyms/gymmembership/")
    assert changelist.status_code == 200
    assert len(changelist.context["cl"].queryset) == 2
    filtered = client.get("/admin/gyms/gymmembership/", {"access_type__exact": "DAY_PASS"})
    assert list(filtered.context["cl"].queryset) == [day_pass]
    detail = client.get(f"/admin/gyms/gymmembership/{day_pass.pk}/change/")
    assert detail.status_code == 200
    assert "Day pass" in detail.content.decode()
    export = client.post(
        "/admin/gyms/gymmembership/",
        {"action": "export_csv", "_selected_action": [str(day_pass.pk)]},
    )
    header, row = export.content.decode("utf-8-sig").splitlines()
    assert "Access type" in header.split(",")
    assert "DAY_PASS" in row.split(",")


@pytest.mark.django_db(transaction=True)
def test_migration_keeps_existing_saved_gyms_unspecified():
    before = [("gyms", "0002_gymchain")]
    executor = MigrationExecutor(connection)
    try:
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        country = old.get_model("location", "Country").objects.create(name="Spain", iso_code="ES")
        city = old.get_model("location", "City").objects.create(country=country, name="Town")
        gym = old.get_model("gyms", "Gym").objects.create(city=city, name="Old Gym")
        user = old.get_model("accounts", "User").objects.create(email="old@example.com")
        saved = old.get_model("gyms", "GymMembership").objects.create(user=user, gym=gym)
        executor = MigrationExecutor(connection)
        executor.migrate([("gyms", "0003_membership_access_type")])
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
    membership = GymMembership.objects.get(pk=saved.pk)
    assert (membership.user_id, membership.gym_id, membership.access_type) == (
        user.pk,
        gym.pk,
        "",
    )
    assert membership.created_at == saved.created_at
