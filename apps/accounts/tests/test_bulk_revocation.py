"""Bulk revocation must work without an SQL parameter per stored session."""

import secrets
import sqlite3
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.admin.models import CHANGE, LogEntry
from django.db import connection
from django.test import RequestFactory
from django.utils import timezone

from apps.accounts.email_flows import complete_password_reset, hash_email_flow_secret
from apps.accounts.models import AuthSession, EmailChallenge, User
from apps.accounts.sessions import revoke_other_auth_sessions

pytestmark = pytest.mark.django_db


@pytest.fixture
def session_history():
    now = timezone.now()
    user = User.objects.create_user("user@example.com", email_verified_at=now)
    other = User.objects.create_user("user2@example.com", email_verified_at=now)
    current = AuthSession.objects.create(
        user=user, transport="BEARER", expires_at=now + timedelta(days=1)
    )
    other_session = AuthSession.objects.create(
        user=other, transport="BEARER", expires_at=now + timedelta(days=1)
    )
    revoked = AuthSession.objects.create(
        user=user,
        transport="BEARER",
        expires_at=now + timedelta(days=1),
        revoked_at=now,
        revocation_reason="LOGOUT",
    )
    AuthSession.objects.bulk_create(
        [
            AuthSession(user=user, transport="BEARER", expires_at=now + timedelta(days=1))
            for _ in range(80)
        ]
    )
    return user, current, other_session, revoked


@pytest.fixture
def limited_parameters(session_history):
    """Exercise large histories cheaply using SQLite's actual parameter limit."""
    database = connection.connection
    previous = database.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 64)
    try:
        yield session_history
    finally:
        database.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)


def test_revoke_others_handles_history_larger_than_the_sql_parameter_limit(limited_parameters):
    user, current, other, revoked = limited_parameters
    revoke_other_auth_sessions(user=user, current_session=current)
    assert list(
        AuthSession.objects.filter(user=user, revoked_at__isnull=True).values_list("pk", flat=True)
    ) == [current.pk]
    assert AuthSession.objects.filter(user=user, revocation_reason="OTHER_SESSIONS").count() == 80
    other.refresh_from_db()
    revoked.refresh_from_db()
    assert other.revoked_at is None
    assert revoked.revocation_reason == "LOGOUT"


def test_password_reset_revokes_large_history_without_changing_other_users(limited_parameters):
    user, _, other, revoked = limited_parameters
    grant = secrets.token_urlsafe(32)
    now = timezone.now()
    challenge = EmailChallenge.objects.create(
        email=user.email,
        purpose="RESET",
        code_digest="",
        expires_at=now + timedelta(minutes=10),
        resend_at=now,
        verified_at=now,
        grant_digest=hash_email_flow_secret(grant, purpose="grant"),
        grant_expires_at=now + timedelta(minutes=10),
        subject_id=user.pk,
        credential_digest=hash_email_flow_secret(user.password, purpose="credential"),
    )
    complete_password_reset(
        request=RequestFactory().post("/", REMOTE_ADDR="127.0.0.1"),
        grant=grant,
        password="UpdatedTestPassword123!",
    )
    assert not AuthSession.objects.filter(user=user, revoked_at__isnull=True).exists()
    assert AuthSession.objects.filter(user=user, revocation_reason="PASSWORD_RESET").count() == 81
    user.refresh_from_db()
    challenge.refresh_from_db()
    other.refresh_from_db()
    revoked.refresh_from_db()
    assert user.check_password("UpdatedTestPassword123!")
    assert challenge.consumed_at is not None
    assert other.revoked_at is None
    assert revoked.revocation_reason == "LOGOUT"


def test_admin_bulk_revocation_preserves_an_audit_entry_per_session(limited_parameters):
    user, _, other, revoked = limited_parameters
    operator = User.objects.create_superuser("admin@example.com")
    request = RequestFactory().post("/admin/accounts/authsession/")
    request.user = operator
    session_admin = admin.site._registry[AuthSession]
    with patch.object(session_admin, "message_user") as message:
        session_admin.revoke_sessions(request, AuthSession.objects.filter(user=user))
    assert not AuthSession.objects.filter(user=user, revoked_at__isnull=True).exists()
    assert AuthSession.objects.filter(user=user, revocation_reason="ADMIN").count() == 81
    assert LogEntry.objects.filter(user=operator, action_flag=CHANGE).count() == 81
    assert message.call_args.args[1] == "Revoked 81 active session(s)."
    other.refresh_from_db()
    revoked.refresh_from_db()
    assert other.revoked_at is None
    assert revoked.revocation_reason == "LOGOUT"
