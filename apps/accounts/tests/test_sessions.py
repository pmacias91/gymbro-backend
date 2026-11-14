from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import AuthSession, User

pytestmark = pytest.mark.django_db
PASSWORD = "TestPassword123!"
ROOT = "/api/v1/auth/"


@pytest.fixture(autouse=True)
def clear_throttles():
    cache.clear()


@pytest.fixture
def user():
    return User.objects.create_user("user@example.com", PASSWORD, email_verified_at=timezone.now())


@pytest.fixture
def browser():
    client = APIClient(enforce_csrf_checks=True)
    assert client.get(ROOT + "csrf/").status_code == 200
    return client


def session_request(browser, path, data=None, **headers):
    route = "session/refresh/" if path == "refresh" else "session/"
    method = browser.delete if path == "logout" else browser.post
    return method(
        ROOT + route,
        data or {},
        format="json",
        HTTP_X_CSRFTOKEN=browser.cookies[settings.CSRF_COOKIE_NAME].value,
        **headers,
    )


def login(browser, user):
    return session_request(browser, "login", {"email": user.email, "password": PASSWORD})


def test_anonymous_bootstrap_prepares_csrf_without_auth_cookies(browser):
    response = browser.get(ROOT + "session/")
    assert response.status_code == 200
    assert response.data["user"] is None and response.data["session"] is None
    assert response.data["csrf_token"]
    assert response["Cache-Control"] == "no-store"
    assert settings.AUTH_ACCESS_COOKIE not in response.cookies


@pytest.mark.parametrize(
    "method,path", [("post", "session/"), ("post", "session/refresh/"), ("delete", "session/")]
)
def test_session_mutations_require_csrf_even_before_login(browser, method, path):
    response = getattr(browser, method)(ROOT + path, {}, format="json")
    assert response.status_code == 403


def test_login_uses_httponly_host_only_scoped_cookies_and_no_json_jwt(browser, user):
    previous_csrf = browser.cookies[settings.CSRF_COOKIE_NAME].value
    response = login(browser, user)
    assert response.status_code == 201
    assert set(response.data) == {"user", "session", "csrf_token"}
    assert response.data["user"]["id"] == str(user.pk)
    assert AuthSession.objects.filter(pk=response.data["session"]["id"], user=user).exists()
    assert "access" not in response.data and "refresh" not in response.data
    for name, path in (
        (settings.AUTH_ACCESS_COOKIE, settings.AUTH_ACCESS_COOKIE_PATH),
        (settings.AUTH_REFRESH_COOKIE, settings.AUTH_REFRESH_COOKIE_PATH),
    ):
        cookie = response.cookies[name]
        assert cookie["httponly"]
        assert cookie["samesite"] == "Lax"
        assert cookie["path"] == path
        assert not cookie["domain"]
        assert cookie["max-age"] > 0
    assert browser.cookies[settings.CSRF_COOKIE_NAME].value != previous_csrf
    assert response["Cache-Control"] == "no-store"


@override_settings(AUTH_COOKIE_SECURE=True, CSRF_COOKIE_SECURE=True)
def test_secure_cookie_flags_are_applied(browser, user):
    response = login(browser, user)
    assert response.cookies[settings.AUTH_ACCESS_COOKIE]["secure"]
    assert response.cookies[settings.AUTH_REFRESH_COOKIE]["secure"]
    assert response.cookies[settings.CSRF_COOKIE_NAME]["secure"]


def test_same_browser_cookies_authorize_another_tab_and_csrf_protect_writes(browser, user):
    login(browser, user)
    other_tab = APIClient(enforce_csrf_checks=True)
    other_tab.cookies.update(browser.cookies)
    assert other_tab.get(ROOT + "session/").data["user"]["id"] == str(user.pk)
    response = other_tab.get("/api/v1/users/me/")
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    assert other_tab.patch("/api/v1/users/me/", {"gender": "OTHER"}).status_code == 403
    response = other_tab.patch(
        "/api/v1/users/me/",
        {"gender": "OTHER"},
        format="json",
        HTTP_X_CSRFTOKEN=other_tab.cookies[settings.CSRF_COOKIE_NAME].value,
    )
    assert response.status_code == 200 and response.data["gender"] == "OTHER"


def test_cross_origin_login_and_cookie_writes_are_rejected(browser, user):
    assert (
        session_request(
            browser,
            "login",
            {"email": user.email, "password": PASSWORD},
            HTTP_ORIGIN="https://attacker.example",
        ).status_code
        == 403
    )
    login(browser, user)
    response = browser.patch(
        "/api/v1/users/me/",
        {"gender": "OTHER"},
        format="json",
        HTTP_X_CSRFTOKEN=browser.cookies[settings.CSRF_COOKIE_NAME].value,
        HTTP_ORIGIN="https://attacker.example",
    )
    assert response.status_code == 403


def test_refresh_rotates_cookies_preserves_identity_and_rejects_replay(browser, user):
    identity = login(browser, user).data["session"]["id"]
    previous = browser.cookies[settings.AUTH_REFRESH_COOKIE].value
    response = session_request(browser, "refresh", HTTP_X_SESSION_ID=identity)
    assert response.status_code == 200
    assert set(response.data) == {"session"}
    assert response.data["session"]["id"] == identity
    assert browser.cookies[settings.AUTH_REFRESH_COOKIE].value != previous
    browser.cookies[settings.AUTH_REFRESH_COOKIE] = previous
    rejected = session_request(browser, "refresh")
    assert rejected.status_code == 401
    # A stale response must not erase cookies a concurrent tab just rotated.
    assert settings.AUTH_ACCESS_COOKIE not in rejected.cookies
    assert settings.AUTH_REFRESH_COOKIE not in rejected.cookies


def test_logout_revokes_access_immediately_for_all_tabs_and_is_idempotent(browser, user):
    login(browser, user)
    old_tab = APIClient(enforce_csrf_checks=True)
    old_tab.cookies.update(browser.cookies)
    assert session_request(browser, "logout").status_code == 204
    assert not AuthSession.objects.filter(revoked_at__isnull=True).exists()
    assert old_tab.get("/api/v1/users/me/").status_code == 401
    assert session_request(old_tab, "refresh").status_code == 401
    assert session_request(browser, "logout").status_code == 204


def test_logout_with_missing_refresh_cookie_still_revokes_the_access_identity(browser, user):
    login(browser, user)
    old_tab = APIClient(enforce_csrf_checks=True)
    old_tab.cookies.update(browser.cookies)
    del browser.cookies[settings.AUTH_REFRESH_COOKIE]
    assert session_request(browser, "logout").status_code == 204
    assert old_tab.get("/api/v1/users/me/").status_code == 401
    assert session_request(old_tab, "refresh").status_code == 401


@pytest.mark.django_db(transaction=True)
def test_concurrent_browser_refresh_and_logout_always_revoke_the_whole_identity(browser, user):
    login(browser, user)
    cookies = browser.cookies.copy()
    barrier = Barrier(2)

    def operation(endpoint):
        close_old_connections()
        try:
            tab = APIClient(enforce_csrf_checks=True)
            tab.cookies.update(cookies)
            barrier.wait(timeout=10)
            return session_request(tab, endpoint).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshed, logged_out = list(pool.map(operation, ["refresh", "logout"]))
    assert logged_out == 204
    assert refreshed in (200, 401)
    assert not AuthSession.objects.filter(revoked_at__isnull=True).exists()
    assert browser.get("/api/v1/users/me/").status_code == 401
    assert session_request(browser, "refresh").status_code == 401


def test_changing_account_revokes_previous_session_and_rejects_old_tab_actions(browser, user):
    old = login(browser, user).data["session"]["id"]
    other = User.objects.create_user(
        "user2@example.com", PASSWORD, email_verified_at=timezone.now()
    )
    new = login(browser, other).data["session"]["id"]
    assert old != new
    assert AuthSession.objects.get(pk=old).revoked_at is not None
    response = browser.patch(
        "/api/v1/users/me/",
        {"gender": "OTHER"},
        format="json",
        HTTP_X_SESSION_ID=old,
        HTTP_X_CSRFTOKEN=browser.cookies[settings.CSRF_COOKIE_NAME].value,
    )
    assert response.status_code == 401
    assert response.data["errors"]["code"] == "session_changed"
    other.refresh_from_db()
    assert other.gender == ""
    assert session_request(browser, "logout", HTTP_X_SESSION_ID=old).status_code == 401
    assert AuthSession.objects.filter(pk=new).exists()
    assert browser.get(ROOT + "session/").data["user"]["id"] == str(other.pk)


def test_explicit_bearer_selects_the_native_identity_without_csrf_or_cookie_fallback(browser, user):
    login(browser, user)
    other = User.objects.create_user(
        "user3@example.com", PASSWORD, email_verified_at=timezone.now()
    )
    native = APIClient(enforce_csrf_checks=True)
    tokens = native.post(ROOT + "login/", {"email": other.email, "password": PASSWORD}).data
    browser.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    response = browser.patch("/api/v1/users/me/", {"gender": "OTHER"}, format="json")
    assert response.status_code == 200
    assert response.data["id"] == str(other.pk)
    user.refresh_from_db()
    assert user.gender == ""
    browser.credentials(HTTP_AUTHORIZATION="Bearer invalid")
    assert browser.get("/api/v1/users/me/").status_code == 401
