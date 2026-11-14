from django.conf import settings
from django.db import transaction
from django.middleware.csrf import get_token, rotate_token
from django.utils import timezone
from django.utils.decorators import method_decorator
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import generics, status
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from apps.accounts.choices import TransportChoices
from common.openapi import error_responses

from .authentication import CsrfAuthentication, JWTAuthentication
from .cookies import clear_auth_cookies, no_store, set_auth_cookies
from .installations import browser_installation_id, set_installation_cookie
from .models import AuthSession
from .openapi import (
    BrowserSessionSerializer,
    CsrfTokenSerializer,
    SessionRefreshResponseSerializer,
    TokenPairSerializer,
)
from .serializers import (
    AuthSessionSerializer,
    CredentialsSerializer,
    NativeCredentialsSerializer,
    RefreshInputSerializer,
    UserSerializer,
)
from .services import authenticate_user, login_user
from .sessions import (
    create_auth_session,
    refresh_auth_session,
    revoke_auth_session,
    revoke_other_auth_sessions,
    revoke_owned_auth_session,
    session_metadata,
)

SESSION_ID_HEADER = OpenApiParameter(
    "X-Session-ID",
    OpenApiTypes.UUID,
    OpenApiParameter.HEADER,
    description="Session ID the browser expects; a mismatch means the account changed.",
)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class PublicAuthView(generics.GenericAPIView):
    # Services own their transactions, including revocations followed by a 401.
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]

    def get_authenticate_header(self, request):
        return "Bearer"

    def finalize_response(self, request, response, *args, **kwargs):
        return no_store(super().finalize_response(request, response, *args, **kwargs))


class RegisterView(PublicAuthView):
    """Tell legacy clients to begin registration by verifying the email address."""

    serializer_class = CredentialsSerializer
    throttle_scope = "register"

    @extend_schema(
        summary="Legacy registration (replaced)",
        description="Always returns 410. Start with `POST /api/v1/auth/register/start/`.",
        deprecated=True,
        request=CredentialsSerializer,
        responses=error_responses(410),
    )
    def post(self, request):
        return Response(
            {
                "errors": {
                    "code": "verification_required",
                    "detail": "Start with email verification.",
                }
            },
            status=status.HTTP_410_GONE,
        )


class LoginView(PublicAuthView):
    serializer_class = NativeCredentialsSerializer
    throttle_scope = "login"

    @extend_schema(
        summary="Sign in a native client",
        description="Send the returned access token as `Authorization: Bearer <access>`.",
        request=NativeCredentialsSerializer,
        responses={200: TokenPairSerializer, **error_responses(400, 401, 403, 429)},
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(login_user(request=request, **serializer.validated_data))


class RefreshView(PublicAuthView):
    serializer_class = RefreshInputSerializer
    throttle_scope = "refresh"

    @extend_schema(
        summary="Rotate a native token pair",
        description="The refresh token is single-use: store the new pair.",
        request=RefreshInputSerializer,
        responses={200: TokenPairSerializer, **error_responses(400, 401, 429)},
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        issued = refresh_auth_session(
            raw_refresh=serializer.validated_data["refresh"],
            transport=TransportChoices.BEARER,
            request=request,
        )
        return Response(issued.token_pair())


class LogoutView(PublicAuthView):
    serializer_class = RefreshInputSerializer
    throttle_scope = "logout"

    @extend_schema(
        summary="Sign out a native client",
        request=RefreshInputSerializer,
        responses={204: None, **error_responses(400, 401, 429)},
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        revoke_auth_session(
            raw_refresh=serializer.validated_data["refresh"], transport=TransportChoices.BEARER
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema_view(
    get=extend_schema(
        summary="My profile", responses={200: UserSerializer, **error_responses(401)}
    ),
    patch=extend_schema(
        summary="Update my profile",
        responses={200: UserSerializer, **error_responses(400, 401)},
    ),
)
class MeView(generics.RetrieveUpdateAPIView):
    http_method_names = ["get", "patch", "head", "options"]
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user


class CsrfView(PublicAuthView):
    authentication_classes = [CsrfAuthentication]

    @extend_schema(
        summary="Get a CSRF token",
        description="Also sets the CSRF and browser installation cookies.",
        responses={200: CsrfTokenSerializer},
    )
    def get(self, request):
        return set_installation_cookie(
            Response({"csrf_token": get_token(request)}), browser_installation_id(request)
        )


class SessionView(PublicAuthView):
    """Current JWT session: inspect, create or revoke using HTTP resource methods."""

    authentication_classes = [CsrfAuthentication]
    serializer_class = CredentialsSerializer
    http_method_names = ["get", "post", "delete", "head", "options"]

    def get_authenticators(self):
        if self.request.method in ("GET", "HEAD"):
            return [JWTAuthentication()]
        return super().get_authenticators()

    def get_throttles(self):
        self.throttle_scope = {"POST": "login", "DELETE": "logout"}.get(self.request.method)
        return super().get_throttles()

    @extend_schema(
        summary="Current browser session",
        description="`user` and `session` are null when signed out.",
        responses={200: BrowserSessionSerializer, **error_responses(401)},
    )
    def get(self, request):
        has_refresh = bool(request.COOKIES.get(settings.AUTH_REFRESH_COOKIE))
        if not request.user.is_authenticated and not has_refresh:
            return Response({"user": None, "session": None, "csrf_token": get_token(request)})
        if (
            not request.user.is_authenticated
            or not has_refresh
            or request.auth_session.transport != TransportChoices.COOKIE
        ):
            raise AuthenticationFailed("JWT session needs authentication or renewal.")
        return Response(
            {
                "user": UserSerializer(request.user).data,
                "session": session_metadata(request.auth_session, request.auth["exp"]),
                "csrf_token": get_token(request),
            }
        )

    @extend_schema(
        summary="Sign in a browser",
        description="Sets HttpOnly access and refresh cookies and rotates the CSRF token.",
        request=CredentialsSerializer,
        responses={201: BrowserSessionSerializer, **error_responses(400, 401, 403, 429)},
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = authenticate_user(request=request, **serializer.validated_data)
        installation_id = browser_installation_id(request)
        issued = create_auth_session(
            user=user,
            transport=TransportChoices.COOKIE,
            request=request,
            installation_id=installation_id,
            previous_refresh=request.COOKIES.get(settings.AUTH_REFRESH_COOKIE),
            previous_access=request.COOKIES.get(settings.AUTH_ACCESS_COOKIE),
        )
        rotate_token(request)
        response = Response(
            {
                "user": UserSerializer(user).data,
                "session": issued.metadata(),
                "csrf_token": get_token(request),
            },
            status=status.HTTP_201_CREATED,
        )
        response["Location"] = request.path
        return set_installation_cookie(set_auth_cookies(response, issued), installation_id)

    @extend_schema(
        summary="Sign out a browser",
        description="Revokes the session in the cookies and clears them.",
        parameters=[SESSION_ID_HEADER],
        responses={204: None, **error_responses(403, 429)},
    )
    def delete(self, request):
        revoke_auth_session(
            transport=TransportChoices.COOKIE,
            raw_refresh=request.COOKIES.get(settings.AUTH_REFRESH_COOKIE),
            raw_access=request.COOKIES.get(settings.AUTH_ACCESS_COOKIE),
            expected_id=request.headers.get("X-Session-ID"),
            allow_anonymous=True,
        )
        return clear_auth_cookies(Response(status=status.HTTP_204_NO_CONTENT))


class SessionRefreshView(PublicAuthView):
    authentication_classes = [CsrfAuthentication]
    throttle_scope = "refresh"

    @extend_schema(
        summary="Refresh a browser session",
        description="Uses the refresh cookie; sets new cookies.",
        request=None,
        parameters=[SESSION_ID_HEADER],
        responses={200: SessionRefreshResponseSerializer, **error_responses(401, 403, 429)},
    )
    def post(self, request):
        issued = refresh_auth_session(
            transport=TransportChoices.COOKIE,
            raw_refresh=request.COOKIES.get(settings.AUTH_REFRESH_COOKIE),
            expected_id=request.headers.get("X-Session-ID"),
            request=request,
        )
        return set_auth_cookies(Response({"session": issued.metadata()}), issued)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class AuthSessionListView(generics.GenericAPIView):
    serializer_class = AuthSessionSerializer
    http_method_names = ["get", "delete", "head", "options"]

    @extend_schema(
        summary="List active sessions",
        responses={200: AuthSessionSerializer(many=True), **error_responses(401)},
    )
    def get(self, request):
        sessions = AuthSession.objects.filter(
            user=request.user, revoked_at__isnull=True, expires_at__gt=timezone.now()
        ).order_by("-created_at", "-id")
        return Response(self.get_serializer(sessions, many=True).data)

    @extend_schema(
        summary="Sign out all other sessions",
        operation_id="auth_sessions_revoke_others",
        responses={204: None, **error_responses(401)},
    )
    def delete(self, request):
        revoke_other_auth_sessions(user=request.user, current_session=request.auth_session)
        return Response(status=status.HTTP_204_NO_CONTENT)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class AuthSessionDetailView(generics.GenericAPIView):
    serializer_class = AuthSessionSerializer
    http_method_names = ["delete", "options"]

    @extend_schema(
        summary="Sign out one session",
        operation_id="auth_sessions_revoke",
        responses={204: None, **error_responses(401, 404)},
    )
    def delete(self, request, session_id):
        revoke_owned_auth_session(user=request.user, session_id=session_id)
        response = Response(status=status.HTTP_204_NO_CONTENT)
        if (
            session_id == request.auth_session.pk
            and request.auth_session.transport == TransportChoices.COOKIE
        ):
            return clear_auth_cookies(response)
        return response
