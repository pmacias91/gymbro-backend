"""HTTP transport for JWT credentials. Domain services do not manipulate cookies."""

from django.conf import settings
from django.utils import timezone
from django.utils.cache import patch_vary_headers


def no_store(response):
    response["Cache-Control"] = "no-store"
    patch_vary_headers(response, ["Cookie"])
    return response


def set_auth_cookies(response, issued):
    for name, token, path in (
        (settings.AUTH_ACCESS_COOKIE, issued.access, settings.AUTH_ACCESS_COOKIE_PATH),
        (settings.AUTH_REFRESH_COOKIE, issued.refresh, settings.AUTH_REFRESH_COOKIE_PATH),
    ):
        response.set_cookie(
            name,
            str(token),
            max_age=max(0, int(token["exp"] - timezone.now().timestamp())),
            path=path,
            secure=settings.AUTH_COOKIE_SECURE,
            httponly=True,
            samesite=settings.AUTH_COOKIE_SAMESITE,
        )
    return no_store(response)


def clear_auth_cookies(response):
    for name, path in (
        (settings.AUTH_ACCESS_COOKIE, settings.AUTH_ACCESS_COOKIE_PATH),
        (settings.AUTH_REFRESH_COOKIE, settings.AUTH_REFRESH_COOKIE_PATH),
    ):
        response.delete_cookie(name, path=path, samesite=settings.AUTH_COOKIE_SAMESITE)
    return no_store(response)
