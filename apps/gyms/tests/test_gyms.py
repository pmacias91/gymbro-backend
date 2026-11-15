import uuid

import pytest
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms.models import UserGym
from apps.gyms.tests.factories import make_gym, make_user_gym
from apps.location.models import City, Country

pytestmark = pytest.mark.django_db


@pytest.fixture
def gym_setup():
    country = Country.objects.create(name="Spain", iso_code="ES")
    city = City.objects.create(country=country, name="Café Town", province="Test Province")
    gym = make_gym(city=city, name="Café Gym", address="1 Test Street")
    return country, city, gym


@pytest.fixture
def member_client(gym_setup):
    user = User.objects.create_user(
        "user@example.com", "TestPassword123!", email_verified_at=timezone.now()
    )
    client = APIClient()
    client.force_authenticate(user)
    return client, user


def test_gym_identity_constraints_and_protection(gym_setup):
    country, city, gym = gym_setup
    assert gym.city == city
    make_gym(city=city, name=gym.name, address="2 Another Street")
    with pytest.raises(IntegrityError), transaction.atomic():
        make_gym(city=city, name="CAFÉ GYM", address="1 TEST STREET")
    gym.slug = "test-code"
    gym.save()
    with pytest.raises(IntegrityError), transaction.atomic():
        make_gym(city=city, name="Other", slug="test-code")
    user = User.objects.create_user("member@example.com", "TestPassword123!")
    make_user_gym(user=user, gym=gym)
    with pytest.raises(IntegrityError), transaction.atomic():
        make_user_gym(user=user, gym=gym)
    with pytest.raises(ProtectedError):
        gym.delete()
    with pytest.raises(ProtectedError):
        city.delete()
    # Removing the account removes its memberships and frees the gym for deletion.
    user.delete()
    gym.delete()


def test_gym_endpoints_filters_and_visibility(gym_setup):
    country, city, gym = gym_setup
    other_city = City.objects.create(country=country, name="Other Town")
    make_gym(city=other_city, name="Other Gym", address="2 Other Road")
    make_gym(city=city, name="Closed Gym", is_active=False)
    client = APIClient()
    result = client.get("/api/v1/gyms/", {"city_id": city.pk, "search": "Caf"})
    assert result.status_code == 200
    assert result.data["count"] == 1
    assert result.data["results"][0]["id"] == str(gym.pk)
    assert client.get("/api/v1/gyms/", {"country_id": country.pk}).data["count"] == 2
    assert client.get("/api/v1/gyms/", {"search": "Test Street"}).data["count"] == 1
    assert client.get("/api/v1/gyms/", {"city_id": uuid.uuid4()}).data["count"] == 0
    assert client.get("/api/v1/gyms/", {"city_id": "invalid"}).status_code == 400
    assert client.get("/api/v1/gyms/").status_code == 200
    assert client.post("/api/v1/gyms/", {}).status_code in (401, 405)
    country.is_active = False
    country.save()
    assert client.get("/api/v1/gyms/").data["count"] == 0


def test_membership_lifecycle_and_domain_ownership(gym_setup, member_client):
    country, city, gym = gym_setup
    client, user = member_client
    assert APIClient().get("/api/v1/users/me/gyms/").status_code == 401
    created = client.post(
        "/api/v1/users/me/gyms/",
        {"gym_id": str(gym.pk), "access_type": "MEMBERSHIP"},
        format="json",
    )
    assert created.status_code == 201, created.data
    assert created.data["gym"]["id"] == str(gym.pk)
    duplicate = client.post(
        "/api/v1/users/me/gyms/",
        {"gym_id": str(gym.pk), "access_type": "MEMBERSHIP"},
        format="json",
    )
    assert duplicate.status_code == 400
    assert "gym_id" in duplicate.data["errors"]
    inactive = make_gym(city=city, name="Closed Gym", is_active=False)
    assert (
        client.post(
            "/api/v1/users/me/gyms/",
            {"gym_id": str(inactive.pk), "access_type": "MEMBERSHIP"},
            format="json",
        ).status_code
        == 400
    )
    listed = client.get("/api/v1/users/me/gyms/")
    assert [row["id"] for row in listed.data] == [created.data["id"]]
    # Other accounts can neither see nor remove this membership.
    other = APIClient()
    other.force_authenticate(User.objects.create_user("user2@example.com", "TestPassword123!"))
    assert other.get("/api/v1/users/me/gyms/").data == []
    assert other.delete(f"/api/v1/users/me/gyms/{created.data['id']}/").status_code == 404
    # Leaving works even after the gym is deactivated.
    gym.is_active = False
    gym.save()
    assert client.delete(f"/api/v1/users/me/gyms/{created.data['id']}/").status_code == 204
    assert client.get("/api/v1/users/me/gyms/").data == []
    assert not UserGym.objects.filter(user=user).exists()
