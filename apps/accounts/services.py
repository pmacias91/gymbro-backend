from django.contrib.auth import authenticate
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from apps.accounts.choices import ClientTypeChoices, TransportChoices

from .models import User
from .sessions import create_auth_session

INVALID_CREDENTIALS = "Unable to authenticate with the provided credentials."


def update_user_profile(*, user: User, changes: dict) -> User:
    """Save profile changes without overwriting other fields or session updates."""
    for field, value in changes.items():
        setattr(user, field, value)
    if changes:
        user.save(update_fields=changes)
    return user


def authenticate_user(*, request, email: str, password: str) -> User:
    user = authenticate(request=request, email=email, password=password)
    if user is None or not user.is_active:
        raise AuthenticationFailed(INVALID_CREDENTIALS)
    if user.email_verified_at is None:
        raise PermissionDenied(
            {
                "code": "email_verification_required",
                "detail": "Verify your email before signing in.",
            }
        )
    return user


def login_user(
    *,
    request,
    email: str,
    password: str,
    client_type=ClientTypeChoices.UNKNOWN,
    installation_id=None,
    device=None,
) -> dict:
    user = authenticate_user(request=request, email=email, password=password)
    return create_auth_session(
        user=user,
        transport=TransportChoices.BEARER,
        request=request,
        client_type=client_type,
        installation_id=installation_id,
        device=device,
    ).token_pair()
