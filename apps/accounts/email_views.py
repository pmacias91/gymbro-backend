from django.conf import settings
from django.middleware.csrf import get_token, rotate_token
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.response import Response

from common.openapi import error_responses

from .authentication import CsrfAuthentication
from .choices import EmailChallengePurposeChoices, TransportChoices
from .cookies import set_auth_cookies
from .email_flows import (
    complete_password_reset,
    complete_registration,
    resend_email_challenge,
    start_email_challenge,
    verify_email_challenge,
)
from .installations import browser_installation_id, set_installation_cookie
from .openapi import (
    BrowserSessionSerializer,
    EmailChallengeResponseSerializer,
    EmailVerificationResponseSerializer,
    TokenPairSerializer,
)
from .serializers import (
    EmailChallengeReferenceSerializer,
    EmailChallengeStartSerializer,
    EmailChallengeVerificationSerializer,
    NativeRegistrationCompletionSerializer,
    PasswordSetupSerializer,
    UserSerializer,
)
from .views import PublicAuthView


class EmailFlowView(PublicAuthView):
    # Use shared database rate limits instead of per-process DRF throttling.
    throttle_classes = []
    purpose = EmailChallengePurposeChoices.REGISTER

    def validate_request_data(self, request, serializer_class):
        """Validate the request body before running the email service."""
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def finalize_response(self, request, response, *args, **kwargs):
        """Expose the rate-limit delay in JSON and the Retry-After header."""
        response = super().finalize_response(request, response, *args, **kwargs)
        errors = response.data.get("errors", {}) if isinstance(response.data, dict) else {}
        if response.status_code == 429 and isinstance(errors, dict) and errors.get("retry_after"):
            errors["retry_after"] = int(str(errors["retry_after"]))
            response["Retry-After"] = str(errors["retry_after"])
        return response


class EmailChallengeStartView(EmailFlowView):
    @extend_schema(
        summary="Email a verification code",
        description=(
            "For registration or password reset, depending on the path. The response is the "
            "same whether or not an account exists."
        ),
        request=EmailChallengeStartSerializer,
        responses={202: EmailChallengeResponseSerializer, **error_responses(400, 429)},
    )
    def post(self, request):
        data = start_email_challenge(
            request=request,
            purpose=self.purpose,
            **self.validate_request_data(request, EmailChallengeStartSerializer),
        )
        return Response(data, status=status.HTTP_202_ACCEPTED)


class EmailChallengeResendView(EmailFlowView):
    @extend_schema(
        summary="Resend the verification code",
        request=EmailChallengeReferenceSerializer,
        responses={202: EmailChallengeResponseSerializer, **error_responses(400, 429)},
    )
    def post(self, request):
        data = resend_email_challenge(
            request=request,
            purpose=self.purpose,
            **self.validate_request_data(request, EmailChallengeReferenceSerializer),
        )
        return Response(data, status=status.HTTP_202_ACCEPTED)


class EmailChallengeVerificationView(EmailFlowView):
    @extend_schema(
        summary="Verify the emailed code",
        description="Returns a single-use `grant` for the matching `/complete/` endpoint.",
        request=EmailChallengeVerificationSerializer,
        responses={200: EmailVerificationResponseSerializer, **error_responses(400, 429)},
    )
    def post(self, request):
        return Response(
            verify_email_challenge(
                request=request,
                purpose=self.purpose,
                **self.validate_request_data(request, EmailChallengeVerificationSerializer),
            )
        )


class RegistrationCompleteView(EmailFlowView):
    @extend_schema(
        summary="Create the password and sign in a native client",
        request=NativeRegistrationCompletionSerializer,
        responses={201: TokenPairSerializer, **error_responses(400, 409, 429)},
    )
    def post(self, request):
        issued = complete_registration(
            request=request,
            **self.validate_request_data(request, NativeRegistrationCompletionSerializer),
        )
        return Response(issued.token_pair(), status=status.HTTP_201_CREATED)


class BrowserRegistrationCompleteView(EmailFlowView):
    authentication_classes = [CsrfAuthentication]

    @extend_schema(
        summary="Create the password and sign in a browser",
        description="Sets the browser session cookies.",
        request=PasswordSetupSerializer,
        responses={201: BrowserSessionSerializer, **error_responses(400, 403, 409, 429)},
    )
    def post(self, request):
        """Complete browser registration and issue CSRF-protected session cookies."""
        data = self.validate_request_data(request, PasswordSetupSerializer)
        installation_id = browser_installation_id(request)
        issued = complete_registration(
            request=request,
            transport=TransportChoices.COOKIE,
            installation_id=installation_id,
            previous_refresh=request.COOKIES.get(settings.AUTH_REFRESH_COOKIE),
            previous_access=request.COOKIES.get(settings.AUTH_ACCESS_COOKIE),
            **data,
        )
        rotate_token(request)
        response = Response(
            {
                "user": UserSerializer(issued.session.user).data,
                "session": issued.metadata(),
                "csrf_token": get_token(request),
            },
            status=status.HTTP_201_CREATED,
        )
        response["Location"] = "/api/v1/auth/session/"
        return set_installation_cookie(set_auth_cookies(response, issued), installation_id)


class PasswordResetCompleteView(EmailFlowView):
    @extend_schema(
        summary="Set a new password",
        description="Signs out every existing session of the account.",
        request=PasswordSetupSerializer,
        responses={204: None, **error_responses(400, 429)},
    )
    def post(self, request):
        complete_password_reset(
            request=request, **self.validate_request_data(request, PasswordSetupSerializer)
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
