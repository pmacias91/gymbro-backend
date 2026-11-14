from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.db import close_old_connections, connections
from django.test import RequestFactory, override_settings
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient

from apps.accounts.email_delivery import deliver_next_auth_email
from apps.accounts.email_flows import EmailFlowError, complete_registration, email_code_cipher
from apps.accounts.models import AuthEmail, AuthRateBucket, AuthSession, EmailChallenge, User
from apps.accounts.sessions import create_auth_session

pytestmark = pytest.mark.django_db
ROOT = "/api/v1/auth/"
PASSWORD = "TestPassword123!"


@pytest.fixture
def client():
    return APIClient()


def start(client, email="user@example.com", flow="register"):
    response = client.post(ROOT + flow + "/start/", {"email": email}, format="json")
    assert response.status_code == 202, response.data
    challenge = EmailChallenge.objects.get(pk=response.data["challenge_id"])
    message = AuthEmail.objects.filter(challenge=challenge).latest("created_at")
    code = email_code_cipher().decrypt(message.encrypted_code.encode()).decode()
    return response.data, code


def prove(client, email="user@example.com", flow="register"):
    challenge, code = start(client, email, flow)
    response = client.post(
        ROOT + flow + "/verify/", {"challenge_id": challenge["challenge_id"], "code": code}
    )
    assert response.status_code == 200, response.data
    return response.data


def test_registration_creates_only_after_mailbox_proof_and_password(client):
    challenge, code = start(client, "  USER2@Example.COM ")
    assert not User.objects.exists() and not AuthSession.objects.exists()
    stored = EmailChallenge.objects.get()
    assert stored.email == "user2@example.com"
    assert stored.code_digest != code and code not in AuthEmail.objects.get().encrypted_code
    proof = client.post(
        ROOT + "register/verify/", {"challenge_id": challenge["challenge_id"], "code": code}
    )
    assert proof.data["action"] == "CREATE_PASSWORD"
    assert proof.data["grant_expires_at"]
    assert not User.objects.exists()
    response = client.post(
        ROOT + "register/complete/", {"grant": proof.data["grant"], "password": PASSWORD}
    )
    assert response.status_code == 201, response.data
    user = User.objects.get()
    assert user.check_password(PASSWORD) and user.email_verified_at
    assert not user.is_staff and not user.is_superuser
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
    assert client.get("/api/v1/users/me/").data["id"] == str(user.pk)
    assert settings.AUTH_ACCESS_COOKIE not in response.cookies


def test_password_failure_keeps_grant_usable(client):
    grant = prove(client)["grant"]
    bad = client.post(ROOT + "register/complete/", {"grant": grant, "password": "short"})
    assert bad.status_code == 400 and bad.data["errors"]["code"] == "password_invalid"
    assert not User.objects.exists()
    assert (
        client.post(ROOT + "register/complete/", {"grant": grant, "password": PASSWORD}).status_code
        == 201
    )


def test_wrong_attempts_commit_and_remain_locked_after_resend(client):
    challenge, code = start(client)
    payload = {
        "challenge_id": challenge["challenge_id"],
        "code": "000000" if code != "000000" else "111111",
    }
    for _ in range(5):
        response = client.post(ROOT + "register/verify/", payload)
        assert response.status_code == 400
    stored = EmailChallenge.objects.get()
    assert stored.attempts == 5
    assert response.data["errors"]["code"] == "verification_locked"
    assert (
        client.post(ROOT + "register/resend/", {"challenge_id": stored.pk}).data["errors"]["code"]
        == "verification_locked"
    )
    assert client.post(ROOT + "register/verify/", {**payload, "code": code}).status_code == 400


def test_resend_replaces_code_without_resetting_attempts_or_extending_expiry(client):
    challenge, code = start(client)
    identifier = challenge["challenge_id"]
    early = client.post(ROOT + "register/resend/", {"challenge_id": identifier})
    assert early.status_code == 429 and early["Retry-After"]
    EmailChallenge.objects.filter(pk=identifier).update(
        resend_at=timezone.now() - timedelta(seconds=1), attempts=2
    )
    AuthRateBucket.objects.filter(key__startswith="send-cooldown:").update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    with patch(
        "apps.accounts.email_flows.secrets.randbelow",
        return_value=123456 if code != "123456" else 654321,
    ):
        resent = client.post(ROOT + "register/resend/", {"challenge_id": identifier})
    assert resent.status_code == 202
    stored = EmailChallenge.objects.get()
    assert stored.attempts == 2 and stored.expires_at.isoformat() == challenge["expires_at"]
    bad = client.post(ROOT + "register/verify/", {"challenge_id": identifier, "code": code})
    assert bad.status_code == 400
    new_code = (
        email_code_cipher()
        .decrypt(AuthEmail.objects.latest("created_at").encrypted_code.encode())
        .decode()
    )
    assert (
        client.post(
            ROOT + "register/verify/", {"challenge_id": identifier, "code": new_code}
        ).status_code
        == 200
    )


def test_code_and_grant_are_single_use_and_purpose_bound(client):
    challenge, code = start(client)
    payload = {"challenge_id": challenge["challenge_id"], "code": code}
    assert client.post(ROOT + "password/reset/verify/", payload).status_code == 400
    proof = client.post(ROOT + "register/verify/", payload).data
    assert client.post(ROOT + "register/verify/", payload).status_code == 400
    assert (
        client.post(
            ROOT + "password/reset/complete/", {"grant": proof["grant"], "password": PASSWORD}
        ).status_code
        == 400
    )
    assert (
        client.post(
            ROOT + "register/complete/", {"grant": proof["grant"], "password": PASSWORD}
        ).status_code
        == 201
    )
    assert (
        client.post(
            ROOT + "register/complete/", {"grant": proof["grant"], "password": PASSWORD}
        ).status_code
        == 400
    )
    assert User.objects.count() == AuthSession.objects.count() == 1


def test_expired_code_and_grant_are_rejected(client):
    challenge, code = start(client)
    EmailChallenge.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    response = client.post(
        ROOT + "register/verify/", {"challenge_id": challenge["challenge_id"], "code": code}
    )
    assert response.data["errors"]["code"] == "challenge_expired"
    grant = prove(client, "user3@example.com")["grant"]
    EmailChallenge.objects.filter(email="user3@example.com").update(
        grant_expires_at=timezone.now() - timedelta(seconds=1)
    )
    response = client.post(ROOT + "register/complete/", {"grant": grant, "password": PASSWORD})
    assert response.data["errors"]["code"] == "grant_expired"


def test_existing_verified_account_proof_never_overwrites_password_or_logs_in(client):
    user = User.objects.create_user("user@example.com", PASSWORD, email_verified_at=timezone.now())
    proof = prove(client)
    assert proof == {"email": user.email, "action": "SIGN_IN"}
    user.refresh_from_db()
    assert user.check_password(PASSWORD)
    assert not AuthSession.objects.exists()


def test_mailbox_owner_claims_unverified_account_with_new_password_and_revokes_legacy_sessions(
    client,
):
    user = User.objects.create_user("user@example.com", PASSWORD)
    old_family = AuthSession.objects.create(
        user=user, transport="BEARER", expires_at=timezone.now() + timedelta(days=1)
    )
    response = client.post(ROOT + "login/", {"email": user.email, "password": PASSWORD})
    assert response.status_code == 403
    assert response.data["errors"]["code"] == "email_verification_required"
    proof = prove(client)
    assert proof["action"] == "CREATE_PASSWORD"
    user.refresh_from_db()
    assert user.email_verified_at is None and user.check_password(PASSWORD)
    replacement = "OtherTestPassword123!"
    response = client.post(
        ROOT + "register/complete/", {"grant": proof["grant"], "password": replacement}
    )
    assert response.status_code == 201
    user.refresh_from_db()
    old_family.refresh_from_db()
    assert User.objects.count() == 1 and user.email_verified_at
    assert user.check_password(replacement) and not user.check_password(PASSWORD)
    assert old_family.revoked_at
    assert (
        client.post(ROOT + "login/", {"email": user.email, "password": PASSWORD}).status_code == 401
    )
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
    assert client.get("/api/v1/users/me/").data["id"] == str(user.pk)


@pytest.mark.parametrize("change", ["verified", "password", "recreated"])
def test_pending_account_claim_cannot_overwrite_changed_or_replaced_user(client, change):
    user = User.objects.create_user("user@example.com", PASSWORD)
    proof = prove(client)
    if change == "verified":
        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified_at"])
    elif change == "password":
        user.set_password("UpdatedTestPassword123!")
        user.save(update_fields=["password"])
    else:
        user.delete()
        user = User.objects.create_user("user@example.com", PASSWORD)
    original_password = user.password
    response = client.post(
        ROOT + "register/complete/",
        {"grant": proof["grant"], "password": "OtherTestPassword123!"},
    )
    assert response.status_code in {400, 409}
    user.refresh_from_db()
    assert user.password == original_password and not AuthSession.objects.exists()


def test_browser_completion_requires_csrf_and_returns_cookie_session():
    client = APIClient(enforce_csrf_checks=True)
    grant = prove(client)["grant"]
    payload = {"grant": grant, "password": PASSWORD}
    assert client.post(ROOT + "session/register/complete/", payload).status_code == 403
    client.get(ROOT + "csrf/")
    response = client.post(
        ROOT + "session/register/complete/",
        payload,
        HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
    )
    assert response.status_code == 201 and response.data["user"]["email_verified_at"]
    assert not {"access", "refresh"}.intersection(response.data)
    assert response.cookies[settings.AUTH_REFRESH_COOKIE]["httponly"]
    assert response.data["csrf_token"]


def test_reset_unknown_destination_is_indistinguishable_and_does_not_send(client):
    response = client.post(ROOT + "password/reset/start/", {"email": "user4@example.com"})
    assert response.status_code == 202
    assert set(response.data) == {"challenge_id", "expires_at", "resend_at", "server_time"}
    assert not AuthEmail.objects.exists()
    assert not User.objects.exists()


@override_settings(AUTH_EMAIL_RESEND_SECONDS=0)
def test_password_reset_revokes_every_family_and_other_proven_grants(client):
    user = User.objects.create_user("user@example.com", PASSWORD, email_verified_at=timezone.now())
    tokens = client.post(ROOT + "login/", {"email": user.email, "password": PASSWORD}).data
    client.post(ROOT + "login/", {"email": user.email, "password": PASSWORD})
    first = prove(client, flow="password/reset")["grant"]
    second = prove(client, flow="password/reset")["grant"]
    replacement = "ChangedTestPassword123!"
    response = client.post(
        ROOT + "password/reset/complete/", {"grant": first, "password": replacement}
    )
    assert response.status_code == 204
    user.refresh_from_db()
    assert user.check_password(replacement)
    assert not AuthSession.objects.filter(revoked_at__isnull=True).exists()
    assert client.post(ROOT + "refresh/", {"refresh": tokens["refresh"]}).status_code == 401
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    assert client.get("/api/v1/users/me/").status_code == 401
    assert (
        client.post(
            ROOT + "password/reset/complete/", {"grant": second, "password": replacement}
        ).status_code
        == 400
    )


@pytest.mark.parametrize("change", ["password", "deleted"])
def test_login_cannot_issue_a_session_after_credentials_change_or_account_deletion(change):
    authenticated_user = User.objects.create_user(
        "user5@example.com", PASSWORD, email_verified_at=timezone.now()
    )
    # Authentication finished before the concurrent change committed.
    updated = User.objects.get(pk=authenticated_user.pk)
    if change == "deleted":
        updated.delete()
    else:
        updated.set_password("ChangedTestPassword123!")
        updated.save(update_fields=["password"])
    with pytest.raises(AuthenticationFailed):
        create_auth_session(user=authenticated_user, transport="BEARER")
    assert not AuthSession.objects.exists()


@override_settings(AUTH_EMAIL_SEND_PER_EMAIL_HOUR=2, AUTH_EMAIL_RESEND_SECONDS=0)
def test_durable_destination_budget_survives_new_challenges_and_cache_clear(client):
    from django.core.cache import cache

    for _ in range(2):
        start(client)
        cache.clear()
    response = client.post(ROOT + "register/start/", {"email": "USER@example.com"})
    assert response.status_code == 429
    assert response.data["errors"]["code"] == "rate_limited" and response["Retry-After"]
    assert AuthRateBucket.objects.exists() and not User.objects.exists()


def test_new_challenge_cannot_bypass_destination_cooldown(client):
    start(client)
    response = client.post(ROOT + "register/start/", {"email": "user@example.com"})
    assert response.status_code == 429 and int(response["Retry-After"]) <= 60
    assert EmailChallenge.objects.count() == AuthEmail.objects.count() == 1


@override_settings(AUTH_EMAIL_SEND_PER_IP_HOUR=1)
def test_blocked_ip_cannot_materialize_budgets_for_unlimited_destinations(client):
    start(client)
    count = AuthRateBucket.objects.count()
    for destination in ("user6@example.com", "user7@example.com"):
        assert client.post(ROOT + "register/start/", {"email": destination}).status_code == 429
        assert AuthRateBucket.objects.count() == count
    assert EmailChallenge.objects.count() == 1


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_outbox_retries_failed_delivery_after_the_wait(client):
    start(client)
    with patch(
        "apps.accounts.email_delivery.EmailMultiAlternatives.send", side_effect=OSError("private")
    ):
        assert deliver_next_auth_email()
    message = AuthEmail.objects.get()
    assert message.attempts == 1 and message.delivered_at is None and message.encrypted_code
    assert not deliver_next_auth_email()
    AuthEmail.objects.update(available_at=timezone.now() - timedelta(seconds=1))
    assert deliver_next_auth_email()
    message.refresh_from_db()
    assert message.delivered_at and not message.encrypted_code


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_outbox_recovers_expired_reservation_and_does_not_send_an_active_one_twice(client):
    start(client)
    AuthEmail.objects.update(lease_until=timezone.now() - timedelta(seconds=1))

    def send_while_another_worker_checks_the_queue(*args, **kwargs):
        assert not deliver_next_auth_email()
        return 1

    with patch(
        "apps.accounts.email_delivery.EmailMultiAlternatives.send",
        side_effect=send_while_another_worker_checks_the_queue,
    ) as send:
        assert deliver_next_auth_email()
    assert send.call_count == 1
    message = AuthEmail.objects.get()
    assert message.delivered_at and not message.encrypted_code and not message.lease_until


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
@pytest.mark.django_db(transaction=True)
def test_worker_drains_mail_and_removes_expired_records_without_a_scheduler(client):
    _, code = start(client)
    start(client, "user8@example.com")
    EmailChallenge.objects.filter(email="user8@example.com").update(
        expires_at=timezone.now() - timedelta(days=2)
    )
    AuthRateBucket.objects.create(
        key="expired-budget", expires_at=timezone.now() - timedelta(seconds=1)
    )
    call_command("deliver_auth_emails", once=True)
    assert list(EmailChallenge.objects.values_list("email", flat=True)) == ["user@example.com"]
    assert not AuthRateBucket.objects.filter(pk="expired-budget").exists()
    assert len(mail.outbox) == 1 and AuthEmail.objects.get().delivered_at
    assert code in mail.outbox[0].body
    assert mail.outbox[0].alternatives[0].mimetype == "text/html"
    assert not AuthEmail.objects.get().encrypted_code
    assert not deliver_next_auth_email()


@pytest.mark.django_db(transaction=True)
def test_concurrent_completion_has_one_winner():
    client = APIClient()
    grant = prove(client)["grant"]
    barrier = Barrier(2)

    def complete():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            request = RequestFactory().post("/", REMOTE_ADDR="127.0.0.1")
            complete_registration(request=request, grant=grant, password=PASSWORD)
            return "ok"
        except EmailFlowError:
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: complete(), range(2)))
    assert sorted(results) == ["ok", "rejected"]
    assert User.objects.count() == AuthSession.objects.count() == 1
