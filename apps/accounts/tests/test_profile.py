from datetime import date
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.accounts.services import update_user_profile
from apps.location.models import City, Country

pytestmark = pytest.mark.django_db


@pytest.fixture
def profile_setup():
    user = User.objects.create_user(
        "user@example.com", "TestPassword123!", email_verified_at=timezone.now()
    )
    country = Country.objects.create(name="Spain", iso_code="ES")
    city = City.objects.create(name="Café Town", country=country)
    client = APIClient()
    client.force_authenticate(user)
    return client, user, city


def test_profile_is_saved_and_restored(profile_setup):
    client, user, city = profile_setup
    assert client.get("/api/v1/users/me/").data["is_profile_complete"] is False
    response = client.patch(
        "/api/v1/users/me/",
        {
            "first_name": "  Alex  ",
            "date_of_birth": "1998-06-15",
            "gender": "NON_BINARY",
            "city_id": str(city.pk),
            "experience_level": "",
            "is_profile_complete": False,
            "email": "user2@example.com",
            "is_staff": True,
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    assert response.data["is_profile_complete"] is True
    assert response.data["city"]["id"] == str(city.pk)
    user.refresh_from_db()
    assert (
        user.first_name,
        user.date_of_birth,
        user.gender,
        user.city_id,
        user.experience_level,
    ) == (
        "Alex",
        date(1998, 6, 15),
        "NON_BINARY",
        city.pk,
        "",
    )
    assert user.email == "user@example.com" and not user.is_staff
    # A fresh authenticated request must derive the same completed state from SQLite.
    client.force_authenticate(User.objects.get(pk=user.pk))
    assert client.get("/api/v1/users/me/").data == response.data


def test_profile_cannot_be_completed_by_a_client_flag_or_anonymous_request(profile_setup):
    client, user, _ = profile_setup
    assert (
        client.patch("/api/v1/users/me/", {"is_profile_complete": True}, format="json").data[
            "is_profile_complete"
        ]
        is False
    )
    client.force_authenticate(None)
    assert client.patch("/api/v1/users/me/", {"first_name": "Other"}).status_code == 401
    user.refresh_from_db()
    assert user.first_name == ""


def test_profile_validates_age_and_does_not_partially_save_invalid_input(profile_setup):
    client, user, _ = profile_setup
    with patch("apps.accounts.serializers.timezone.localdate", return_value=date(2026, 11, 5)):
        response = client.patch(
            "/api/v1/users/me/",
            {"first_name": "Not saved", "date_of_birth": "2008-11-06"},
            format="json",
        )
        assert response.status_code == 400
        user.refresh_from_db()
        assert user.first_name == "" and user.date_of_birth is None
        assert (
            client.patch(
                "/api/v1/users/me/", {"date_of_birth": "2008-11-05"}, format="json"
            ).status_code
            == 200
        )


def test_profile_rejects_inactive_city_and_invalid_experience(profile_setup):
    client, user, city = profile_setup
    city.country.is_active = False
    city.country.save(update_fields=["is_active"])
    response = client.patch(
        "/api/v1/users/me/", {"city_id": str(city.pk), "experience_level": "UNKNOWN"}, format="json"
    )
    assert response.status_code == 400
    assert set(response.data["errors"]) == {"city_id", "experience_level"}
    user.refresh_from_db()
    assert user.city_id is None and user.experience_level == ""


def test_profile_update_preserves_changes_made_since_authentication(profile_setup):
    _, user, _ = profile_setup
    User.objects.filter(pk=user.pk).update(is_active=False, gender="WOMAN")
    update_user_profile(user=user, changes={"first_name": "Alex"})
    user.refresh_from_db()
    assert user.first_name == "Alex" and user.gender == "WOMAN" and not user.is_active
