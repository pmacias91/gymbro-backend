"""Native session families, cross-transport isolation and concurrent requests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, connection, connections
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken, UntypedToken

from apps.accounts.choices import TransportChoices
from apps.accounts.models import AuthSession, User

pytestmark = pytest.mark.django_db
ROOT = "/api/v1/auth/"
ME = "/api/v1/users/me/"
PASSWORD = "TestPassword123!"


@pytest.fixture(autouse=True)
def clear_throttles():
    cache.clear()


@pytest.fixture
def user():
    return User.objects.create_user("user@example.com", PASSWORD, email_verified_at=timezone.now())


def token_login(user, client=None):
    client = client or APIClient(enforce_csrf_checks=True)
    response = client.post(
        ROOT + "login/",
        {"email": user.email, "password": PASSWORD, "transport": "COOKIE"},
        format="json",
    )
    assert response.status_code == 200
    assert set(response.data) == {"access", "refresh"}
    assert not response.cookies
    return client, response.data


def cookie_login(user):
    client = APIClient(enforce_csrf_checks=True)
    client.get(ROOT + "csrf/")
    response = client.post(
        ROOT + "session/",
        {"email": user.email, "password": PASSWORD, "transport": "BEARER"},
        format="json",
        HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
    )
    assert response.status_code == 201
    return client, response.data


def bearer_get(tokens):
    client = APIClient(enforce_csrf_checks=True)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    return client.get(ME)


def cookie_mutation(client, path, method="post"):
    return getattr(client, method)(
        ROOT + path,
        {},
        format="json",
        HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
    )


def test_each_login_creates_an_independent_family_and_tracks_the_issued_refresh(user):
    client, first = token_login(user)
    _, second = token_login(user)
    first_claims = UntypedToken(first["refresh"])
    second_claims = UntypedToken(second["refresh"])
    assert first_claims["sid"] != second_claims["sid"]
    for tokens, claims in ((first, first_claims), (second, second_claims)):
        session = AuthSession.objects.get(pk=claims["sid"])
        assert session.user_id == user.pk
        assert session.transport == TransportChoices.BEARER
        assert session.installation_id is None
        assert session.revoked_at is None
        assert str(session.pk) == AccessToken(tokens["access"])["sid"]
        assert OutstandingToken.objects.get(jti=claims["jti"]).token == tokens["refresh"]
        assert bearer_get(tokens).status_code == 200
    # A row in the common registry never logs a browser in by itself.
    assert client.get(ROOT + "session/").data["user"] is None
    assert client.get(ME).status_code == 401


def test_mobile_login_with_existing_cookies_does_not_replace_the_web_session(user):
    browser, snapshot = cookie_login(user)
    _, tokens = token_login(user, browser)
    assert browser.get(ROOT + "session/").data["session"]["id"] == snapshot["session"]["id"]
    assert UntypedToken(tokens["refresh"])["sid"] != snapshot["session"]["id"]
    assert AuthSession.objects.get(pk=snapshot["session"]["id"]).transport == "COOKIE"


def test_logout_using_a_rotated_refresh_revokes_all_descendants_and_is_idempotent(user):
    client, tokens = token_login(user)
    rotated = client.post(ROOT + "refresh/", {"refresh": tokens["refresh"]}).data
    assert client.post(ROOT + "logout/", {"refresh": tokens["refresh"]}).status_code == 204
    session = AuthSession.objects.get(pk=UntypedToken(tokens["refresh"])["sid"])
    revoked_at = session.revoked_at
    assert revoked_at is not None
    assert bearer_get(tokens).status_code == bearer_get(rotated).status_code == 401
    assert client.post(ROOT + "refresh/", {"refresh": rotated["refresh"]}).status_code == 401
    assert client.post(ROOT + "logout/", {"refresh": tokens["refresh"]}).status_code == 204
    session.refresh_from_db()
    assert session.revoked_at == revoked_at


@pytest.mark.parametrize("logout_transport", ["COOKIE", "BEARER"])
def test_revocation_is_scoped_to_one_login_across_web_and_mobile(user, logout_transport):
    browser, snapshot = cookie_login(user)
    client, first = token_login(user)
    _, second = token_login(user)
    if logout_transport == "COOKIE":
        assert cookie_mutation(browser, "session/", "delete").status_code == 204
        assert bearer_get(first).status_code == 200
    else:
        assert client.post(ROOT + "logout/", {"refresh": first["refresh"]}).status_code == 204
        assert bearer_get(first).status_code == 401
        assert browser.get(ROOT + "session/").data["session"]["id"] == snapshot["session"]["id"]
    assert bearer_get(second).status_code == 200
    assert AuthSession.objects.filter(user=user, revoked_at__isnull=True).count() == 2


def test_cookie_tokens_cannot_use_bearer_endpoints_or_bearer_authentication(user):
    browser, snapshot = cookie_login(user)
    tokens = {
        "access": browser.cookies[settings.AUTH_ACCESS_COOKIE].value,
        "refresh": browser.cookies[settings.AUTH_REFRESH_COOKIE].value,
    }
    client = APIClient()
    assert bearer_get(tokens).status_code == 401
    for route in ("refresh/", "logout/"):
        assert client.post(ROOT + route, {"refresh": tokens["refresh"]}).status_code == 401
    assert AuthSession.objects.get(pk=snapshot["session"]["id"]).revoked_at is None
    assert browser.get(ME).status_code == 200


def test_bearer_tokens_cannot_be_used_as_cookies_or_revoke_a_cookie_session(user):
    client, tokens = token_login(user)
    browser, _ = cookie_login(user)
    browser.cookies[settings.AUTH_ACCESS_COOKIE] = tokens["access"]
    browser.cookies[settings.AUTH_REFRESH_COOKIE] = tokens["refresh"]
    assert browser.get(ME).status_code == 401
    for route, method in (("session/refresh/", "post"), ("session/", "delete")):
        response = cookie_mutation(browser, route, method)
        assert response.status_code == 401
        assert not response.cookies
    assert bearer_get(tokens).status_code == 200
    assert AuthSession.objects.filter(revoked_at__isnull=True).count() == 2
    assert client.get(ROOT + "session/").data["user"] is None


def test_legacy_untracked_bearer_tokens_require_a_new_login(user):
    refresh = RefreshToken.for_user(user)
    client = APIClient()
    assert bearer_get({"access": str(refresh.access_token)}).status_code == 401
    for route in ("refresh/", "logout/"):
        assert client.post(ROOT + route, {"refresh": str(refresh)}).status_code == 401
    assert not AuthSession.objects.exists()


@pytest.mark.parametrize("claim,value", [("sid", None), ("sid", "bad")])
def test_malformed_signed_family_claims_are_rejected_without_revoking_another_session(
    user, claim, value
):
    client, tokens = token_login(user)
    token = UntypedToken(tokens["refresh"])
    token[claim] = value
    for route in ("refresh/", "logout/"):
        assert client.post(ROOT + route, {"refresh": str(token)}).status_code == 401
    assert AuthSession.objects.get(user=user).revoked_at is None
    assert bearer_get(tokens).status_code == 200


def test_a_token_cannot_select_another_users_session(user):
    client, tokens = token_login(user)
    other = User.objects.create_user(
        "user2@example.com", PASSWORD, email_verified_at=timezone.now()
    )
    token = UntypedToken(tokens["refresh"])
    token["user_id"] = str(other.pk)
    for route in ("refresh/", "logout/"):
        assert client.post(ROOT + route, {"refresh": str(token)}).status_code == 401
    assert AuthSession.objects.get(user=user).revoked_at is None


def test_expired_registry_entry_rejects_access_and_refresh(user):
    client, tokens = token_login(user)
    AuthSession.objects.filter(user=user).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert bearer_get(tokens).status_code == 401
    assert client.post(ROOT + "refresh/", {"refresh": tokens["refresh"]}).status_code == 401


@pytest.mark.django_db(transaction=True)
def test_replay_revocation_survives_a_401_with_atomic_requests_enabled(user):
    browser, _ = cookie_login(user)
    client, tokens = token_login(user)
    _, other_device = token_login(user)
    with patch.dict(connection.settings_dict, {"ATOMIC_REQUESTS": True}):
        rotated = client.post(ROOT + "refresh/", {"refresh": tokens["refresh"]})
        assert rotated.status_code == 200
        assert client.post(ROOT + "refresh/", {"refresh": tokens["refresh"]}).status_code == 401
    session_id = UntypedToken(tokens["refresh"])["sid"]
    assert AuthSession.objects.get(pk=session_id).revoked_at is not None
    assert bearer_get(rotated.data).status_code == 401
    assert bearer_get(other_device).status_code == 200
    assert browser.get(ME).status_code == 200


@pytest.mark.django_db(transaction=True)
def test_concurrent_native_refresh_and_logout_cannot_leave_a_live_descendant(user):
    _, tokens = token_login(user)
    barrier = Barrier(2)

    def operation(route):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            response = APIClient().post(ROOT + route, {"refresh": tokens["refresh"]})
            return response.status_code, response.data
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshed, revoked = list(pool.map(operation, ["refresh/", "logout/"]))
    assert revoked[0] == 204
    assert refreshed[0] in (200, 401)
    assert AuthSession.objects.get(user=user).revoked_at is not None
    assert bearer_get(tokens).status_code == 401
    if refreshed[0] == 200:
        assert bearer_get(refreshed[1]).status_code == 401
