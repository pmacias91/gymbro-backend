"""Authentication schema and documentation-only response serializers."""

from django.conf import settings
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.openapi import AutoSchema as BaseAutoSchema
from drf_spectacular.plumbing import build_bearer_security_scheme_object
from rest_framework import serializers
from rest_framework.permissions import SAFE_METHODS

from .authentication import CsrfAuthentication
from .serializers import UserSerializer


def _csrf_scheme():
    header = settings.CSRF_HEADER_NAME.removeprefix("HTTP_").replace("_", "-")
    return {
        "type": "apiKey",
        "in": "header",
        # Django accepts the header case-insensitively; show its conventional spelling.
        "name": "X-CSRFToken" if header == "X-CSRFTOKEN" else header,
        "description": "Value of `csrf_token` from `GET /api/v1/auth/csrf/`.",
    }


class AutoSchema(BaseAutoSchema):
    def get_auth(self):
        auths = super().get_auth()
        # AllowAny must not bypass CSRF on unsafe requests.
        if self.method not in SAFE_METHODS and any(
            isinstance(authenticator, CsrfAuthentication)
            for authenticator in self.view.get_authenticators()
        ):
            auths = [requirement for requirement in auths if requirement]
        return auths


class JWTAuthenticationScheme(OpenApiAuthenticationExtension):
    """Bearer header for native clients, or the browser access cookie (plus CSRF to write)."""

    target_class = "apps.accounts.authentication.JWTAuthentication"
    name = ["jwtAuth", "cookieAuth", "csrfToken"]

    def get_security_requirement(self, auto_schema):
        cookie = {"cookieAuth": []}
        if auto_schema.method not in SAFE_METHODS:
            cookie["csrfToken"] = []
        return [{"jwtAuth": []}, cookie]

    def get_security_definition(self, auto_schema):
        return [
            build_bearer_security_scheme_object(
                header_name="HTTP_AUTHORIZATION", token_prefix="Bearer", bearer_format="JWT"
            ),
            {
                "type": "apiKey",
                "in": "cookie",
                "name": settings.AUTH_ACCESS_COOKIE,
                "description": "Set by the browser session endpoints.",
            },
            _csrf_scheme(),
        ]


class CsrfAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = "apps.accounts.authentication.CsrfAuthentication"
    # Reuse csrfToken, owned by JWTAuthenticationScheme.
    name = []

    def get_security_requirement(self, auto_schema):
        if auto_schema.method in SAFE_METHODS:
            return None
        return {"csrfToken": []}

    def get_security_definition(self, auto_schema):
        return []


class TokenPairSerializer(serializers.Serializer):
    access = serializers.CharField(help_text="Short-lived JWT for the Authorization header.")
    refresh = serializers.CharField(help_text="Single-use JWT for /auth/refresh/.")


class SessionMetadataSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Send as X-Session-ID to detect account changes.")
    access_expires_at = serializers.IntegerField(help_text="Milliseconds since the epoch.")
    refresh_expires_at = serializers.IntegerField(help_text="Milliseconds since the epoch.")


class BrowserSessionSerializer(serializers.Serializer):
    user = UserSerializer(allow_null=True)
    session = SessionMetadataSerializer(allow_null=True)
    csrf_token = serializers.CharField()


class SessionRefreshResponseSerializer(serializers.Serializer):
    session = SessionMetadataSerializer()


class CsrfTokenSerializer(serializers.Serializer):
    csrf_token = serializers.CharField()


class EmailChallengeResponseSerializer(serializers.Serializer):
    challenge_id = serializers.UUIDField()
    expires_at = serializers.DateTimeField()
    resend_at = serializers.DateTimeField()
    server_time = serializers.DateTimeField()


class EmailVerificationResponseSerializer(serializers.Serializer):
    email = serializers.EmailField()
    action = serializers.ChoiceField(
        choices=["SIGN_IN", "CREATE_PASSWORD"],
        required=False,
        help_text="Registration only: sign in (already registered) or create a password.",
    )
    grant = serializers.CharField(
        required=False, help_text="Send to the matching /complete/ endpoint."
    )
    grant_expires_at = serializers.DateTimeField(required=False)
