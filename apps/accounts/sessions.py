"""JWT families shared by cookie and Bearer clients, independent of HTTP views."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken, UntypedToken
from rest_framework_simplejwt.utils import get_md5_hash_password

from .choices import ClientTypeChoices, RevocationReasonChoices, TransportChoices
from .models import AuthSession, User
from .session_devices import device_metadata, touch_auth_session

INVALID_TOKEN = "Invalid, expired or revoked session token."


@dataclass(frozen=True)
class SessionTokens:
    session: AuthSession
    access: AccessToken
    refresh: RefreshToken

    def metadata(self):
        return session_metadata(self.session, self.access["exp"])

    def token_pair(self):
        return {"access": str(self.access), "refresh": str(self.refresh)}


def session_metadata(session, access_exp):
    return {
        "id": str(session.pk),
        "access_expires_at": int(access_exp) * 1000,
        "refresh_expires_at": int(session.expires_at.timestamp()) * 1000,
    }


def session_claims(raw, *, token_type="refresh"):
    """Verify signature and expiry before using claims; ignore blacklist for logout."""
    try:
        if not raw:
            raise TokenError(INVALID_TOKEN)
        claims = UntypedToken(raw)
        if claims.get("token_type") != token_type:
            raise TokenError(INVALID_TOKEN)
        for name in ("sid", api_settings.USER_ID_CLAIM):
            value = claims.get(name)
            if not isinstance(value, str):
                raise TokenError(INVALID_TOKEN)
            UUID(value)
        if (
            not isinstance(claims.get(api_settings.JTI_CLAIM), str)
            or not claims[api_settings.JTI_CLAIM]
        ):
            raise TokenError(INVALID_TOKEN)
        return claims
    except (TokenError, ValueError, TypeError, KeyError):
        raise AuthenticationFailed(INVALID_TOKEN) from None


def check_session_identity(expected_id, actual_id):
    if expected_id and expected_id != str(actual_id):
        raise AuthenticationFailed(
            {"code": "session_changed", "detail": "The authenticated session has changed."}
        )


def _get_session(claims, transport):
    # Read the family and user inside the caller's serialized write transaction.
    session = AuthSession.objects.select_related("user").filter(pk=claims["sid"]).first()
    if session and (
        session.transport != transport
        or session.user_id != UUID(claims[api_settings.USER_ID_CLAIM])
    ):
        raise AuthenticationFailed(INVALID_TOKEN)
    return session


def _mark_revoked(session, reason=RevocationReasonChoices.LOGOUT):
    if session and session.revoked_at is None:
        session.revoked_at = timezone.now()
        session.revocation_reason = reason
        session.save(update_fields=["revoked_at", "revocation_reason"])


@transaction.atomic
def create_auth_session(
    *,
    user,
    transport,
    request=None,
    client_type=ClientTypeChoices.UNKNOWN,
    previous_refresh=None,
    previous_access=None,
    installation_id=None,
    device=None,
):
    """Serialize session creation, installation replacement and credential checks."""
    if transport not in TransportChoices.values:
        raise ValueError("Unsupported authentication transport.")
    # Recheck credentials under the write lock to prevent password-reset races.
    current = User.objects.filter(pk=user.pk).first()
    if (
        not current
        or not current.is_active
        or current.email_verified_at is None
        or current.password != user.password
    ):
        raise AuthenticationFailed("Unable to authenticate with the provided credentials.")
    if transport == TransportChoices.COOKIE:
        client_type = ClientTypeChoices.WEB
    elif client_type not in {
        ClientTypeChoices.ANDROID,
        ClientTypeChoices.IOS,
        ClientTypeChoices.UNKNOWN,
    }:
        raise ValueError("Unsupported native client type.")
    if installation_id is not None:
        installation_id = UUID(str(installation_id))
    # Collect prior installation and browser sessions before replacing them.
    previous_ids = (
        set(
            AuthSession.objects.filter(
                user=user,
                transport=transport,
                installation_id=installation_id,
                revoked_at__isnull=True,
            ).values_list("pk", flat=True)
        )
        if installation_id is not None
        else set()
    )
    for raw, token_type in ((previous_refresh, "refresh"), (previous_access, "access")):
        try:
            previous_ids.add(UUID(session_claims(raw, token_type=token_type)["sid"]))
            break
        except AuthenticationFailed:
            continue
    previous_sessions = (
        list(AuthSession.objects.filter(pk__in=previous_ids).order_by("pk")) if previous_ids else []
    )
    for session in previous_sessions:
        if (
            installation_id is not None
            and session.user_id == user.pk
            and session.transport == transport
            and session.installation_id == installation_id
        ):
            _mark_revoked(session, RevocationReasonChoices.REPLACED)
    # Revoke previous sessions before issuing the new tokens.
    if previous_refresh or previous_access:
        revoke_auth_session(
            transport=transport,
            raw_refresh=previous_refresh,
            raw_access=previous_access,
            allow_anonymous=True,
            reason=RevocationReasonChoices.REPLACED,
        )
    refresh = RefreshToken.for_user(user)
    session = AuthSession.objects.create(
        user=user,
        transport=transport,
        client_type=client_type,
        installation_id=installation_id,
        **(
            device_metadata(request, client_type=client_type, device=device)
            if request is not None
            else {}
        ),
        expires_at=datetime.fromtimestamp(refresh["exp"], tz=UTC),
    )
    refresh["sid"] = str(session.pk)
    # for_user() persists before our sid is attached: retain the actual issued JWT.
    OutstandingToken.objects.filter(jti=refresh[api_settings.JTI_CLAIM]).update(token=str(refresh))
    return SessionTokens(session, refresh.access_token, refresh)


def refresh_auth_session(*, raw_refresh, transport, expected_id=None, request=None):
    claims = session_claims(raw_refresh)
    check_session_identity(expected_id, claims["sid"])
    issued = None
    with transaction.atomic():
        session = _get_session(claims, transport)
        if not session or session.revoked_at or session.expires_at <= timezone.now():
            raise AuthenticationFailed(INVALID_TOKEN)
        user = session.user
        if (
            not user.is_active
            or user.email_verified_at is None
            or (
                api_settings.CHECK_REVOKE_TOKEN
                and claims.get(api_settings.REVOKE_TOKEN_CLAIM)
                != get_md5_hash_password(user.password)
            )
        ):
            raise AuthenticationFailed(INVALID_TOKEN)
        # Check consumption inside the same write transaction as refresh and logout.
        if BlacklistedToken.objects.filter(token__jti=claims[api_settings.JTI_CLAIM]).exists():
            if transport == TransportChoices.BEARER:
                _mark_revoked(session, RevocationReasonChoices.REFRESH_REUSE)
            # Cookie duplicates can be legitimate races in browsers without Web Locks.
        else:
            try:
                serializer = TokenRefreshSerializer(data={"refresh": raw_refresh})
                serializer.is_valid(raise_exception=True)
                refresh = RefreshToken(serializer.validated_data["refresh"])
                access = AccessToken(serializer.validated_data["access"])
            except (TokenError, KeyError, TypeError, ValueError):
                raise AuthenticationFailed(INVALID_TOKEN) from None
            session.expires_at = datetime.fromtimestamp(refresh["exp"], tz=UTC)
            session.last_refreshed_at = timezone.now()
            session.save(update_fields=["expires_at", "last_refreshed_at"])
            if request is not None:
                touch_auth_session(session, request, force=True)
            issued = SessionTokens(session, access, refresh)
    # A replay rejection must not roll back the revocation committed above.
    if issued is None:
        raise AuthenticationFailed(INVALID_TOKEN)
    return issued


@transaction.atomic
def revoke_auth_session(
    *,
    transport,
    raw_refresh=None,
    raw_access=None,
    expected_id=None,
    allow_anonymous=False,
    reason=RevocationReasonChoices.LOGOUT,
):
    try:
        claims = session_claims(raw_refresh)
    except AuthenticationFailed:
        try:
            claims = session_claims(raw_access, token_type="access")
        except AuthenticationFailed:
            if allow_anonymous:
                return
            raise
    check_session_identity(expected_id, claims["sid"])
    # Signed, unexpired rotated tokens can still revoke their family idempotently.
    # Mobile logout still requires a token.
    _mark_revoked(_get_session(claims, transport), reason)


@transaction.atomic
def revoke_owned_auth_session(*, user, session_id):
    session = get_object_or_404(AuthSession.objects, pk=session_id, user=user)
    _mark_revoked(session, RevocationReasonChoices.REMOTE)


@transaction.atomic
def revoke_other_auth_sessions(*, user, current_session):
    """Revoke other live sessions without loading their identifiers into memory."""
    sessions = AuthSession.objects.filter(
        user=user, revoked_at__isnull=True, expires_at__gt=timezone.now()
    ).exclude(pk=current_session.pk)
    sessions.update(
        revoked_at=timezone.now(), revocation_reason=RevocationReasonChoices.OTHER_SESSIONS
    )
