from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import IntegrityError, close_old_connections, connections, transaction
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient

from apps.accounts.choices import TransportChoices
from apps.accounts.models import AuthSession, User
from apps.accounts.sessions import refresh_auth_session

pytestmark = pytest.mark.django_db
PASSWORD = "TestPassword123!"


@pytest.fixture(autouse=True)
def clear_throttle_cache():
    cache.clear()


@pytest.fixture
def client():
    return APIClient()


@pytest.fixture
def user():
    return User.objects.create_user("user@example.com", PASSWORD, email_verified_at=timezone.now())


def login(client):
    return client.post("/api/v1/auth/login/", {"email": "USER@Example.com", "password": PASSWORD})


def test_legacy_registration_cannot_bypass_email_verification(client):
    response = client.post(
        "/api/v1/auth/register/",
        {"email": "User@Example.COM", "password": PASSWORD, "is_staff": True},
    )
    assert response.status_code == 410
    assert not User.objects.exists()


def test_invalid_registration_does_not_create_an_account(client):
    response = client.post("/api/v1/auth/register/start/", {"email": "invalid"})
    assert response.status_code == 400
    assert "errors" in response.data
    assert not User.objects.exists()


def test_email_uniqueness_is_case_insensitive(user):
    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.bulk_create([User(email="USER@EXAMPLE.COM")])


@pytest.mark.parametrize(
    "gender, expected_status",
    [("NON_BINARY", 200), ("PREFER_NOT_TO_SAY", 200), ("INVALID", 400)],
)
def test_profile_accepts_new_gender_choices_and_rejects_unknown_values(
    client, user, gender, expected_status
):
    client.force_authenticate(user)
    response = client.patch("/api/v1/users/me/", {"gender": gender}, format="json")
    assert response.status_code == expected_status
    user.refresh_from_db()
    assert user.gender == (gender if expected_status == 200 else "")
    assert client.get("/api/v1/users/me/").data["gender"] == user.gender


def test_malformed_access_identity_is_rejected_without_server_error(client, user):
    from rest_framework_simplejwt.tokens import RefreshToken

    token = RefreshToken.for_user(user).access_token
    token["user_id"] = "invalid-uuid"
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    response = client.get("/api/v1/users/me/")
    assert response.status_code == 401
    assert response["Cache-Control"] == "no-store"


def test_wrong_unknown_and_inactive_login_have_same_error(client, user):
    responses = [
        client.post("/api/v1/auth/login/", {"email": email, "password": "wrong"})
        for email in (user.email, "user2@example.com")
    ]
    user.is_active = False
    user.save()
    responses.append(login(client))
    assert all(r.status_code == 401 for r in responses)
    assert responses[0].data == responses[1].data == responses[2].data


@pytest.mark.parametrize("deactivate", [True, False])
def test_inactive_and_password_changed_users_lose_access_and_refresh(client, user, deactivate):
    tokens = login(client).data
    if deactivate:
        user.is_active = False
    else:
        user.set_password("NewTestPassword123!")
    user.save()
    assert client.post("/api/v1/auth/refresh/", {"refresh": tokens["refresh"]}).status_code == 401
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    assert client.get("/api/v1/users/me/").status_code == 401


def test_rate_limits(client):
    responses = [
        client.post("/api/v1/auth/login/", {"email": "user3@example.com", "password": "wrong"})
        for _ in range(11)
    ]
    assert responses[-1].status_code == 429
    assert "Retry-After" in responses[-1]


@pytest.mark.django_db(transaction=True)
def test_concurrent_refresh_has_only_one_winner(client, user):
    raw = login(client).data["refresh"]
    barrier = Barrier(2)

    def refresh():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            refresh_auth_session(raw_refresh=raw, transport=TransportChoices.BEARER)
            return "ok"
        except AuthenticationFailed:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: refresh(), range(2)))
    assert sorted(results) == ["ok", "rejected"]
    # The second use is a replay: even the first response loses its family.
    assert AuthSession.objects.get(user=user).revoked_at is not None


def test_health_and_readiness(client):
    from django.db import OperationalError

    assert client.get("/health/").json() == {"status": "ok"}
    assert client.get("/health/ready/").status_code == 200
    with patch("common.health.connection.cursor", side_effect=OperationalError("secret")):
        response = client.get("/health/ready/")
    assert response.status_code == 503
    assert "secret" not in response.content.decode()


def test_superuser_and_admin_forms():
    from apps.accounts.admin import CreateUserForm

    user = User.objects.create_superuser("admin@example.com", PASSWORD)
    assert user.is_staff and user.is_superuser and user.has_perm("accounts.change_user")
    form = CreateUserForm(
        data={"email": "user4@example.com", "password1": PASSWORD, "password2": PASSWORD}
    )
    assert form.is_valid(), form.errors
    assert form.save().check_password(PASSWORD)
