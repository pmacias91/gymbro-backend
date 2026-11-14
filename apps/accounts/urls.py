from django.urls import path

from .choices import EmailChallengePurposeChoices
from .email_views import (
    BrowserRegistrationCompleteView,
    EmailChallengeResendView,
    EmailChallengeStartView,
    EmailChallengeVerificationView,
    PasswordResetCompleteView,
    RegistrationCompleteView,
)
from .views import (
    AuthSessionDetailView,
    AuthSessionListView,
    CsrfView,
    LoginView,
    LogoutView,
    RefreshView,
    RegisterView,
    SessionRefreshView,
    SessionView,
)

urlpatterns = [
    path("register/start/", EmailChallengeStartView.as_view(), name="register-start"),
    path("register/resend/", EmailChallengeResendView.as_view(), name="register-resend"),
    path("register/verify/", EmailChallengeVerificationView.as_view(), name="register-verify"),
    path("register/complete/", RegistrationCompleteView.as_view(), name="register-complete"),
    path(
        "session/register/complete/",
        BrowserRegistrationCompleteView.as_view(),
        name="session-register-complete",
    ),
    path(
        "password/reset/start/",
        EmailChallengeStartView.as_view(purpose=EmailChallengePurposeChoices.RESET),
        name="password-reset-start",
    ),
    path(
        "password/reset/resend/",
        EmailChallengeResendView.as_view(purpose=EmailChallengePurposeChoices.RESET),
        name="password-reset-resend",
    ),
    path(
        "password/reset/verify/",
        EmailChallengeVerificationView.as_view(purpose=EmailChallengePurposeChoices.RESET),
        name="password-reset-verify",
    ),
    path(
        "password/reset/complete/",
        PasswordResetCompleteView.as_view(),
        name="password-reset-complete",
    ),
    path("csrf/", CsrfView.as_view(), name="auth-csrf"),
    path("session/", SessionView.as_view(), name="auth-session"),
    path("session/refresh/", SessionRefreshView.as_view(), name="auth-session-refresh"),
    path("sessions/", AuthSessionListView.as_view(), name="auth-sessions"),
    path(
        "sessions/<uuid:session_id>/", AuthSessionDetailView.as_view(), name="auth-session-detail"
    ),
    path("register/", RegisterView.as_view(), name="register"),
    path("login/", LoginView.as_view(), name="login"),
    path("refresh/", RefreshView.as_view(), name="refresh"),
    path("logout/", LogoutView.as_view(), name="logout"),
]
