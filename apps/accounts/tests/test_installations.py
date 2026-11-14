"""Installation replacement, account isolation, metadata and concurrent requests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier
from uuid import uuid4

import pytest
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, close_old_connections, connections, transaction
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import UntypedToken

from apps.accounts.models import AuthSession, User
from apps.accounts.sessions import create_auth_session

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


def login(user, installation_id=None, **kwargs):
    body = {"email": user.email, "password": PASSWORD, "client_type": "IOS", **kwargs}
    if installation_id is not None:
        body["installation_id"] = str(installation_id)
    response = APIClient().post(ROOT + "login/", body, format="json")
    assert response.status_code == 200, response.data
    return response.data, AuthSession.objects.get(pk=UntypedToken(response.data["refresh"])["sid"])


def access(tokens):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    return client


def test_new_login_replaces_only_its_installation_and_revokes_all_descendants(user):
    identifier = uuid4()
    first, old = login(user, identifier)
    rotated = APIClient().post(ROOT + "refresh/", {"refresh": first["refresh"]}).data
    separate, _ = login(user, uuid4())
    current, new = login(user, identifier, client_type="ANDROID")
    old.refresh_from_db()
    assert old.revoked_at and old.revocation_reason == "REPLACED"
    assert old.pk != new.pk and old.installation_id == new.installation_id
    assert new.client_type == "ANDROID"
    assert AuthSession.objects.values("installation_id").distinct().count() == 2
    for tokens in (first, rotated):
        assert access(tokens).get(ME).status_code == 401
        assert (
            APIClient().post(ROOT + "refresh/", {"refresh": tokens["refresh"]}).status_code == 401
        )
    assert access(separate).get(ME).status_code == 200
    response = access(current).get(ROOT + "sessions/")
    assert response.status_code == 200 and len(response.data) == 2
    assert [row["id"] for row in response.data if row["is_current"]] == [str(new.pk)]


def test_logout_is_permanent_and_installation_survives_new_login(user):
    identifier = uuid4()
    tokens, old = login(user, identifier)
    assert APIClient().post(ROOT + "logout/", {"refresh": tokens["refresh"]}).status_code == 204
    old.refresh_from_db()
    revoked_at = old.revoked_at
    _, new = login(user, identifier)
    old.refresh_from_db()
    assert new.installation_id == old.installation_id and new.pk != old.pk
    assert old.revocation_reason == "LOGOUT" and old.revoked_at == revoked_at
    assert access(tokens).get(ME).status_code == 401


def test_installation_identifier_is_scoped_to_user_and_transport(user):
    identifier = uuid4()
    first, old = login(user, identifier)
    other = User.objects.create_user(
        "user2@example.com", PASSWORD, email_verified_at=timezone.now()
    )
    second, new = login(other, identifier)
    assert old.installation_id == new.installation_id == identifier
    assert access(first).get(ME).status_code == access(second).get(ME).status_code == 200
    web = create_auth_session(user=user, transport="COOKIE", installation_id=identifier)
    assert web.session.installation_id == old.installation_id
    assert access(first).get(ME).status_code == 200


def test_wrong_credentials_do_not_replace_existing_installation(user):
    identifier = uuid4()
    tokens, session = login(user, identifier)
    response = APIClient().post(
        ROOT + "login/",
        {
            "email": user.email,
            "password": "wrong",
            "client_type": "IOS",
            "installation_id": str(identifier),
        },
    )
    assert response.status_code == 401
    session.refresh_from_db()
    assert session.revoked_at is None and AuthSession.objects.count() == 1
    assert access(tokens).get(ME).status_code == 200


def test_invalid_time_zone_never_creates_a_session(user):
    response = APIClient().post(
        ROOT + "login/",
        {
            "email": user.email,
            "password": PASSWORD,
            "client_type": "IOS",
            "device": {"time_zone": "not/a/timezone"},
        },
        format="json",
    )
    assert response.status_code == 400
    assert not AuthSession.objects.exists()


def test_native_metadata_and_server_network_snapshots_are_persisted_and_listed(user):
    device = {
        "device_model": "iPhone 17",
        "device_brand": "Apple",
        "device_type": "MOBILE",
        "os_version": "26.0",
        "app_version": "1.2.3",
        "app_build": "42",
        "time_zone": "Europe/Madrid",
        "locale": "es-ES",
        "is_emulator": False,
    }
    tokens, session = login(user, uuid4(), device=device)
    initial_ip = session.created_ip
    for field, value in device.items():
        assert getattr(session, field) == value
    assert session.os == "iOS"
    assert session.last_ip == initial_ip
    response = access(tokens).get(ROOT + "sessions/")
    row = response.data[0]
    assert row["device_label"] == "iPhone 17" and row["is_current"]
    assert row["installation_id"] == str(session.installation_id)
    assert "identifier" not in row and "access" not in row and "refresh" not in row
    response = APIClient().post(
        ROOT + "refresh/", {"refresh": tokens["refresh"]}, REMOTE_ADDR="8.8.8.8"
    )
    assert response.status_code == 200
    session.refresh_from_db()
    assert session.created_ip == initial_ip
    assert session.created_ip != session.last_ip and session.last_ip == "8.8.8.8"
    assert session.last_refreshed_at and AuthSession.objects.count() == 1


def test_browser_identity_survives_logout_and_invalid_cookie_gets_fresh_identity(user):
    browser = APIClient(enforce_csrf_checks=True)
    browser.get(ROOT + "csrf/")

    def csrf():
        return {"HTTP_X_CSRFTOKEN": browser.cookies[settings.CSRF_COOKIE_NAME].value}

    credentials = {"email": user.email, "password": PASSWORD}
    first = browser.post(ROOT + "session/", credentials, **csrf())
    assert first.status_code == 201
    installation_cookie = browser.cookies[settings.AUTH_INSTALLATION_COOKIE].value
    old = AuthSession.objects.get(pk=first.data["session"]["id"])
    assert browser.delete(ROOT + "session/", **csrf()).status_code == 204
    assert browser.cookies[settings.AUTH_INSTALLATION_COOKIE].value == installation_cookie
    second = browser.post(ROOT + "session/", credentials, **csrf())
    new = AuthSession.objects.get(pk=second.data["session"]["id"])
    assert old.installation_id == new.installation_id
    browser.cookies[settings.AUTH_INSTALLATION_COOKIE] = "forged"
    browser.get(ROOT + "csrf/")
    third = browser.post(ROOT + "session/", credentials, **csrf())
    assert (
        AuthSession.objects.get(pk=third.data["session"]["id"]).installation_id
        != new.installation_id
    )


def test_database_prevents_two_unrevoked_families_for_one_installation(user):
    _, session = login(user, uuid4())
    with pytest.raises(IntegrityError), transaction.atomic():
        AuthSession.objects.create(
            user=user,
            installation_id=session.installation_id,
            transport="BEARER",
            expires_at=timezone.now() + timedelta(days=1),
        )


def test_retention_keeps_recent_expired_sessions_but_removes_old_history(user):
    tokens, session = login(user)
    APIClient().post(ROOT + "logout/", {"refresh": tokens["refresh"]})
    now = timezone.now()
    recent = AuthSession.objects.create(
        user=user, transport="COOKIE", expires_at=now - timedelta(days=1)
    )
    old = AuthSession.objects.create(
        user=user, transport="COOKIE", expires_at=now - timedelta(days=31)
    )
    call_command("clear_expired_auth_sessions", stdout=StringIO())
    assert AuthSession.objects.filter(pk=recent.pk).exists()
    assert not AuthSession.objects.filter(pk=old.pk).exists()
    assert AuthSession.objects.get(pk=session.pk).revoked_at is not None


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_logins_create_one_live_family_for_the_installation(user):
    barrier = Barrier(2)
    identifier = uuid4()

    def issue(_):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return create_auth_session(
                user=user, transport="BEARER", client_type="IOS", installation_id=identifier
            ).token_pair()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        tokens = list(pool.map(issue, range(2)))
    assert AuthSession.objects.values("installation_id").distinct().count() == 1
    assert AuthSession.objects.count() == 2
    assert AuthSession.objects.filter(revoked_at__isnull=True).count() == 1
    assert sorted(access(pair).get(ME).status_code for pair in tokens) == [200, 401]


@pytest.mark.django_db(transaction=True)
def test_login_racing_refresh_always_leaves_old_family_unusable(user):
    identifier = uuid4()
    tokens, old = login(user, identifier)
    barrier = Barrier(2)

    def run(action):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            if action == "login":
                return create_auth_session(
                    user=user, transport="BEARER", client_type="IOS", installation_id=identifier
                ).token_pair()
            return APIClient().post(ROOT + "refresh/", {"refresh": tokens["refresh"]})
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        current, refresh = list(pool.map(run, ["login", "refresh"]))
    assert refresh.status_code in (200, 401)
    if refresh.status_code == 200:
        assert access(refresh.data).get(ME).status_code == 401
    assert access(current).get(ME).status_code == 200
    assert access(tokens).get(ME).status_code == 401
    old.refresh_from_db()
    assert old.revocation_reason == "REPLACED"


@pytest.mark.django_db(transaction=True)
def test_simultaneous_account_switches_preserve_both_new_sessions(user):
    other = User.objects.create_user(
        "user3@example.com", PASSWORD, email_verified_at=timezone.now()
    )
    identifier = uuid4()
    first = create_auth_session(user=user, transport="COOKIE", installation_id=identifier)
    second = create_auth_session(user=other, transport="COOKIE", installation_id=identifier)
    barrier = Barrier(2)

    def switch(args):
        account, previous = args
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return create_auth_session(
                user=account,
                transport="COOKIE",
                installation_id=identifier,
                previous_refresh=str(previous.refresh),
            ).session.pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        current = list(pool.map(switch, [(user, second), (other, first)]))
    assert AuthSession.objects.filter(pk__in=current, revoked_at__isnull=True).count() == 2
    assert (
        AuthSession.objects.filter(
            pk__in=[first.session.pk, second.session.pk], revoked_at__isnull=False
        ).count()
        == 2
    )
