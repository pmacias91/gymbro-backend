"""Persistent client identities, scoped to account and transport."""

from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing

COOKIE_SALT = "accounts.browser-installation.v1"


def browser_installation_id(request):
    try:
        return UUID(
            request.get_signed_cookie(
                settings.AUTH_INSTALLATION_COOKIE,
                salt=COOKIE_SALT,
                max_age=settings.AUTH_INSTALLATION_COOKIE_AGE,
            )
        )
    except (KeyError, signing.BadSignature, ValueError):
        return uuid4()


def set_installation_cookie(response, identifier):
    response.set_signed_cookie(
        settings.AUTH_INSTALLATION_COOKIE,
        str(identifier),
        salt=COOKIE_SALT,
        max_age=settings.AUTH_INSTALLATION_COOKIE_AGE,
        path="/api/v1/auth/",
        secure=settings.AUTH_COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
    )
    return response
