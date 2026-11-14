"""Device metadata and user-controlled revocation across browser/native sessions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, connection, connections
from django.test import RequestFactory, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import UntypedToken

from apps.accounts.models import AuthSession, User
from apps.accounts.session_devices import client_ip, touch_auth_session

pytestmark = pytest.mark.django_db
ROOT = "/api/v1/auth/"
ME = "/api/v1/users/me/"
PASSWORD = "TestPassword123!"
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36"
)


@pytest.fixture(autouse=True)
def clear_throttles():
    cache.clear()


@pytest.fixture
def user():
    # Fixtures belong to pytest's disposable database, never the local application database.
    return User.objects.create_user("user@example.com", PASSWORD, email_verified_at=timezone.now())


def web_login(user, **headers):
    client = APIClient(enforce_csrf_checks=True)
    client.get(ROOT + "csrf/")
    response = client.post(
        ROOT + "session/",
        {"email": user.email, "password": PASSWORD, "client_type": "ANDROID"},
        format="json",
        HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
        **headers,
    )
    assert response.status_code == 201
    return client, response.data["session"]["id"]


def native_login(user, client_type=None, **headers):
    client = APIClient(enforce_csrf_checks=True)
    data = {"email": user.email, "password": PASSWORD}
    if client_type is not None:
        data["client_type"] = client_type
    response = client.post(ROOT + "login/", data, format="json", **headers)
    assert response.status_code == 200
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
    return client, response.data, UntypedToken(response.data["refresh"])["sid"]


def csrf_delete(client, path):
    return client.delete(
        ROOT + path,
        HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
    )


def test_web_and_android_sessions_capture_metadata_and_list_current_session(user):
    browser, web_id = web_login(
        user,
        HTTP_USER_AGENT=DESKTOP_UA,
        REMOTE_ADDR="192.0.2.10",
        HTTP_X_FORWARDED_FOR="203.0.113.99",
    )
    mobile, _, mobile_id = native_login(
        user, "ANDROID", HTTP_USER_AGENT=ANDROID_UA, REMOTE_ADDR="198.51.100.20"
    )
    web = AuthSession.objects.get(pk=web_id)
    android = AuthSession.objects.get(pk=mobile_id)
    assert web.client_type == "WEB"  # Cookie transport cannot be relabeled by the payload.
    assert web.device_type == "DESKTOP"
    assert web.browser == "Chrome" and web.os == "Windows"
    assert web.user_agent == DESKTOP_UA
    assert web.created_ip == web.last_ip == "192.0.2.10"
    assert web.last_seen_at is not None
    assert android.client_type == "ANDROID" and android.device_type == "MOBILE"
    assert android.os == "Android"
    assert android.created_ip == android.last_ip == "198.51.100.20"

    for client, current_id in ((browser, web_id), (mobile, mobile_id)):
        response = client.get(ROOT + "sessions/")
        assert response.status_code == 200
        assert response["Cache-Control"] == "no-store"
        assert {entry["id"] for entry in response.data} == {web_id, mobile_id}
        assert [entry["id"] for entry in response.data if entry["is_current"]] == [current_id]
        for entry in response.data:
            assert {"transport", "client_type", "last_seen_at", "expires_at"} <= entry.keys()
            assert not {"access", "refresh", "token", "user", "user_id"} & entry.keys()


def test_active_list_hides_other_users_expired_and_revoked_sessions(user):
    browser, current_id = web_login(user)
    _, _, revoked_id = native_login(user)
    _, _, expired_id = native_login(user)
    other = User.objects.create_user(
        "user2@example.com", PASSWORD, email_verified_at=timezone.now()
    )
    _, _, other_id = native_login(other)
    AuthSession.objects.filter(pk=revoked_id).update(revoked_at=timezone.now())
    AuthSession.objects.filter(pk=expired_id).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    response = browser.get(ROOT + "sessions/")
    assert response.status_code == 200
    assert [entry["id"] for entry in response.data] == [current_id]
    assert csrf_delete(browser, f"sessions/{other_id}/").status_code == 404
    assert AuthSession.objects.get(pk=other_id).revoked_at is None


def test_remote_revocation_rejects_native_access_and_refresh_without_logging_out_web(user):
    browser, web_id = web_login(user)
    mobile, tokens, mobile_id = native_login(user, "ANDROID")
    assert browser.delete(ROOT + f"sessions/{mobile_id}/").status_code == 403
    assert AuthSession.objects.get(pk=mobile_id).revoked_at is None
    assert csrf_delete(browser, f"sessions/{mobile_id}/").status_code == 204
    assert csrf_delete(browser, f"sessions/{mobile_id}/").status_code == 204
    assert mobile.get(ME).status_code == 401
    assert mobile.post(ROOT + "refresh/", {"refresh": tokens["refresh"]}).status_code == 401
    assert browser.get(ME).status_code == 200
    assert AuthSession.objects.get(pk=web_id).revoked_at is None


def test_revoke_other_sessions_preserves_mobile_and_leaves_other_users_untouched(user):
    browser, web_id = web_login(user)
    mobile, _, mobile_id = native_login(user, "IOS")
    other = User.objects.create_user(
        "user3@example.com", PASSWORD, email_verified_at=timezone.now()
    )
    _, _, other_id = native_login(other)
    assert mobile.delete(ROOT + "sessions/").status_code == 204
    assert mobile.delete(ROOT + "sessions/").status_code == 204
    assert browser.get(ME).status_code == 401
    assert mobile.get(ME).status_code == 200
    assert AuthSession.objects.get(pk=web_id).revoked_at is not None
    assert AuthSession.objects.get(pk=mobile_id).revoked_at is None
    assert AuthSession.objects.get(pk=other_id).revoked_at is None


@pytest.mark.parametrize("method,path", [("get", "sessions/"), ("delete", "sessions/")])
def test_session_management_requires_authentication(method, path):
    assert getattr(APIClient(), method)(ROOT + path).status_code == 401


def test_last_seen_and_ip_are_updated_only_after_the_activity_interval(user):
    mobile, _, session_id = native_login(user, REMOTE_ADDR="192.0.2.1")
    session = AuthSession.objects.get(pk=session_id)
    initial_seen = session.last_seen_at
    assert mobile.get(ME, REMOTE_ADDR="192.0.2.2").status_code == 200
    session.refresh_from_db()
    assert session.last_seen_at == initial_seen
    assert session.last_ip == "192.0.2.1"

    old_seen = timezone.now() - timedelta(minutes=6)
    AuthSession.objects.filter(pk=session_id).update(last_seen_at=old_seen)
    assert mobile.get(ME, REMOTE_ADDR="192.0.2.2").status_code == 200
    session.refresh_from_db()
    assert session.last_seen_at > old_seen
    assert session.last_ip == "192.0.2.2"
    assert session.created_ip == "192.0.2.1"


@override_settings(AUTH_TRUSTED_PROXY_CIDRS=["10.0.0.0/8", "2001:db8:1::/48"])
@pytest.mark.parametrize(
    "peer,forwarded,expected",
    [
        ("10.0.0.1", "203.0.113.250, 198.51.100.20, 10.0.0.2", "198.51.100.20"),
        ("198.51.100.20", "203.0.113.250", "198.51.100.20"),
        ("10.0.0.1", "", "10.0.0.1"),
        ("10.0.0.1", "invalid, 10.0.0.2", None),
        ("2001:db8:1::1", "2001:db8:2::20", "2001:db8:2::20"),
    ],
)
def test_client_ip_obeys_proxy_trust_and_ignores_untrusted_forwarded_prefixes(
    peer, forwarded, expected
):
    request = RequestFactory().get("/", REMOTE_ADDR=peer, HTTP_X_FORWARDED_FOR=forwarded)
    assert client_ip(request) == expected


def test_native_login_cannot_declare_itself_a_web_session(user):
    client = APIClient(enforce_csrf_checks=True)
    response = client.post(
        ROOT + "login/",
        {"email": user.email, "password": PASSWORD, "client_type": "WEB"},
        format="json",
    )
    assert response.status_code == 400
    assert not AuthSession.objects.filter(user=user).exists()


def test_revoking_current_web_session_clears_cookies_and_invalidates_saved_credentials(user):
    browser, session_id = web_login(user)
    stale_browser = APIClient(enforce_csrf_checks=True)
    stale_browser.cookies.update(browser.cookies)
    response = csrf_delete(browser, f"sessions/{session_id}/")
    assert response.status_code == 204
    for cookie in (settings.AUTH_ACCESS_COOKIE, settings.AUTH_REFRESH_COOKIE):
        assert response.cookies[cookie]["max-age"] == 0
        assert not response.cookies[cookie].value
    assert stale_browser.get(ME).status_code == 401
    refresh = stale_browser.post(
        ROOT + "session/refresh/",
        {},
        format="json",
        HTTP_X_CSRFTOKEN=stale_browser.cookies[settings.CSRF_COOKIE_NAME].value,
    )
    assert refresh.status_code == 401


@pytest.mark.django_db(transaction=True)
def test_simultaneous_revoke_others_does_not_hold_activity_locks_under_atomic_requests(user):
    first, _, first_id = native_login(user, "ANDROID")
    second, _, second_id = native_login(user, "IOS")
    old_seen = timezone.now() - timedelta(minutes=6)
    AuthSession.objects.filter(pk__in=[first_id, second_id]).update(last_seen_at=old_seen)
    authenticated = Barrier(2)

    def record_activity_then_wait(session, request):
        # Detect activity-update deadlocks caused by ATOMIC_REQUESTS.
        assert not connection.in_atomic_block
        touch_auth_session(session, request)
        assert connection.get_autocommit()
        authenticated.wait(timeout=10)

    def revoke_others(client):
        close_old_connections()
        try:
            return client.delete(ROOT + "sessions/").status_code
        finally:
            connections.close_all()

    # Connection wrappers in both threads inherit this same database settings dict.
    with (
        patch.dict(connection.settings_dict, {"ATOMIC_REQUESTS": True}),
        patch(
            "apps.accounts.authentication.touch_auth_session",
            side_effect=record_activity_then_wait,
        ),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        responses = list(pool.map(revoke_others, [first, second]))

    assert responses == [204, 204]
    assert (
        AuthSession.objects.filter(pk__in=[first_id, second_id], revoked_at__isnull=False).count()
        == 2
    )
