import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms.models import Gym, UserGym
from apps.gyms.tests.factories import make_gym, make_user_gym
from apps.location.models import City, Country

pytestmark = pytest.mark.django_db

URL = "/api/v1/users/me/gyms/"


@pytest.fixture
def saved_gyms():
    country = Country.objects.create(name="Spain", iso_code="ES")
    city = City.objects.create(country=country, name="Café Town")
    gyms = {name: make_gym(city=city, name=name) for name in ("A", "B", "C", "D")}
    user = User.objects.create_user(
        "user@example.com", "TestPassword123!", email_verified_at=timezone.now()
    )
    make_user_gym(user=user, gym=gyms["A"], access_type="DAY_PASS")
    make_user_gym(user=user, gym=gyms["B"], access_type="MEMBERSHIP")
    make_user_gym(user=user, gym=gyms["C"])
    client = APIClient()
    client.force_authenticate(user)
    return client, user, gyms


def snapshot(user):
    """Every stored detail of the user's list, read back from SQLite."""
    return {
        m.gym.name: (m.pk, m.access_type, m.created_at, m.updated_at)
        for m in UserGym.objects.filter(user=user).select_related("gym")
    }


def entry(gym, **extra):
    return {"gym_id": str(gym.pk), **extra}


def test_put_adds_removes_and_keeps_saved_entries(saved_gyms):
    client, user, gyms = saved_gyms
    UserGym.objects.filter(user=user, gym=gyms["B"]).update(
        updated_at=timezone.now() - timedelta(seconds=1)
    )
    before = snapshot(user)
    response = client.put(
        URL,
        {
            "gyms": [
                entry(gyms["A"]),  # kept, access type omitted: stays DAY_PASS
                entry(gyms["B"], access_type="DAY_PASS"),  # kept, access type changed
                entry(gyms["D"], access_type="MEMBERSHIP"),  # new entry with an explicit type
            ]
        },  # C is left out: removed
        format="json",
    )
    assert response.status_code == 200, response.data
    after = snapshot(user)
    assert set(after) == {"A", "B", "D"}
    assert after["A"] == before["A"]
    assert after["B"][:3] == (before["B"][0], "DAY_PASS", before["B"][2])
    assert after["B"][3] > before["B"][3]
    assert after["D"][1] == "MEMBERSHIP"
    # The response is the resulting list, in the same shape as GET.
    assert response.json() == client.get(URL).json()


def test_put_with_the_same_list_changes_nothing(saved_gyms):
    client, user, gyms = saved_gyms
    before = snapshot(user)
    listed = client.get(URL).json()
    resent = [entry_row["gym"]["id"] for entry_row in listed]
    # Resend exactly what GET returned, with and without the current access types.
    for gyms_payload in (
        [{"gym_id": row["gym"]["id"], "access_type": row["access_type"]} for row in listed],
        [{"gym_id": gym_id} for gym_id in resent],
    ):
        response = client.put(URL, {"gyms": gyms_payload}, format="json")
        assert response.status_code == 200, response.data
        assert response.json() == listed
        assert snapshot(user) == before


def test_put_keeps_saved_gyms_that_were_deactivated(saved_gyms):
    client, user, gyms = saved_gyms
    Gym.objects.filter(pk=gyms["A"].pk).update(is_active=False)
    before = snapshot(user)
    response = client.put(
        URL, {"gyms": [entry(gyms["A"]), entry(gyms["B"]), entry(gyms["C"])]}, format="json"
    )
    assert response.status_code == 200, response.data
    assert snapshot(user) == before
    # A deactivated gym that is not already saved cannot be added.
    Gym.objects.filter(pk=gyms["D"].pk).update(is_active=False)
    assert (
        client.put(
            URL, {"gyms": [entry(gyms["D"], access_type="MEMBERSHIP")]}, format="json"
        ).status_code
        == 400
    )
    assert snapshot(user) == before


def test_put_empty_list_clears_and_missing_list_is_rejected(saved_gyms):
    client, user, gyms = saved_gyms
    before = snapshot(user)
    for body in ({}, {"gyms": None}, {"gyms": "A"}, [entry(gyms["A"])]):
        response = client.put(URL, body, format="json")
        assert response.status_code == 400, body
        assert snapshot(user) == before
    assert "gyms" in client.put(URL, {}, format="json").data["errors"]
    response = client.put(URL, {"gyms": []}, format="json")
    assert response.status_code == 200
    assert response.json() == []
    assert snapshot(user) == {}


@pytest.mark.parametrize(
    "bad_entry",
    [
        {"gym_id": str(uuid.uuid4())},
        {"gym_id": "invalid"},
        {"access_type": "MEMBERSHIP"},
        {"gym_id": "D", "access_type": "VIP"},
        {"gym_id": "A"},  # duplicate of the valid A entry below
    ],
)
def test_put_with_any_invalid_entry_keeps_previous_list(saved_gyms, bad_entry):
    client, user, gyms = saved_gyms
    other = User.objects.create_user("user2@example.com", "TestPassword123!")
    make_user_gym(user=other, gym=gyms["D"])
    before, others_before = snapshot(user), snapshot(other)
    if bad_entry.get("gym_id") in gyms:
        bad_entry = {**bad_entry, "gym_id": str(gyms[bad_entry["gym_id"]].pk)}
    response = client.put(
        URL,
        {
            "gyms": [
                entry(gyms["A"], access_type="MEMBERSHIP"),
                entry(gyms["D"], access_type="MEMBERSHIP"),
                bad_entry,
            ]
        },
        format="json",
    )
    assert response.status_code == 400
    assert "gyms" in response.data["errors"]
    assert snapshot(user) == before
    assert snapshot(other) == others_before


def test_put_rolls_back_when_saving_fails(saved_gyms):
    client, user, gyms = saved_gyms
    before = snapshot(user)
    payload = {
        "gyms": [
            entry(gyms["A"], access_type="MEMBERSHIP"),
            entry(gyms["D"], access_type="MEMBERSHIP"),
        ]
    }  # Changes A, removes B and C, then fails while adding D.
    with patch.object(UserGym.objects, "bulk_create", side_effect=DatabaseError("disk full")):
        response = client.put(URL, payload, format="json")
    assert response.status_code == 500
    assert "disk full" not in response.content.decode()
    assert snapshot(user) == before


def test_put_requires_authentication_and_only_touches_own_list(saved_gyms):
    client, user, gyms = saved_gyms
    other = User.objects.create_user("user2@example.com", "TestPassword123!")
    make_user_gym(user=other, gym=gyms["A"], access_type="MEMBERSHIP")
    others_before = snapshot(other)
    assert APIClient().put(URL, {"gyms": []}, format="json").status_code == 401
    before = snapshot(user)
    # A is saved by both users: each user's list is resolved and replaced independently.
    response = client.put(
        URL, {"gyms": [entry(gyms["A"]), entry(gyms["D"], access_type="MEMBERSHIP")]}, format="json"
    )
    assert response.status_code == 200, response.data
    after = snapshot(user)
    assert set(after) == {"A", "D"}
    assert after["A"] == before["A"]
    assert snapshot(other) == others_before
