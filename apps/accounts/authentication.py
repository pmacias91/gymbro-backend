from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, SessionAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication as BaseJWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken

from apps.accounts.choices import TransportChoices

from .models import AuthSession
from .session_devices import touch_auth_session


class CsrfAuthentication(BaseAuthentication):
    """Public browser auth still needs CSRF, including login and logout."""

    def authenticate(self, request):
        SessionAuthentication().enforce_csrf(request)
        return None


class JWTAuthentication(BaseJWTAuthentication):
    def get_user(self, validated_token):
        try:
            return super().get_user(validated_token)
        except (ValidationError, ValueError, TypeError):
            # A signed token with an invalid UUID is still an authentication error.
            raise InvalidToken("Token contained no valid user identification.") from None

    def authenticate(self, request):
        header = self.get_header(request)
        if header is not None:
            # Preserve the explicit Bearer transport used by non-browser clients.
            result = super().authenticate(request)
            transport = TransportChoices.BEARER
        else:
            raw = request.COOKIES.get(settings.AUTH_ACCESS_COOKIE)
            if not raw:
                return None
            SessionAuthentication().enforce_csrf(request)
            validated = self.get_validated_token(raw)
            if not validated.get("sid"):
                raise AuthenticationFailed("Invalid browser session.")
            result = (self.get_user(validated), validated)
            transport = TransportChoices.COOKIE
        if result:
            if result[0].email_verified_at is None:
                raise AuthenticationFailed("Email verification is required.")
            sid = result[1].get("sid")
            if not sid:
                raise AuthenticationFailed("A valid session identity is required.")
            try:
                session = AuthSession.objects.filter(
                    pk=sid,
                    user=result[0],
                    transport=transport,
                    revoked_at__isnull=True,
                    expires_at__gt=timezone.now(),
                ).first()
            except (ValidationError, ValueError, TypeError):
                session = None
            if not session:
                raise AuthenticationFailed("Invalid or revoked authentication session.")
            request.auth_session = session
            expected = request.headers.get("X-Session-ID")
            if expected and expected != str(sid):
                raise AuthenticationFailed(
                    {"code": "session_changed", "detail": "The browser account has changed."}
                )
            touch_auth_session(session, request)
        return result
