"""Local development settings."""

import os

_defaults = {
    "DJANGO_SECRET_KEY": "local-django-key-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "JWT_SIGNING_KEY": "local-jwt-key-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "DJANGO_ALLOWED_HOSTS": "localhost,127.0.0.1,[::1],testserver",
    "API_DOCS_ENABLED": "true",
}
for _name, _value in _defaults.items():
    os.environ.setdefault(_name, _value)

from .base import *  # noqa: E402, F403

DEBUG = True
EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
DEFAULT_FROM_EMAIL = "App <noreply@example.com>"
AUTH_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if origin.strip()
]
LOGGING["loggers"].update(  # noqa: F405
    {
        name: {"handlers": ["console"], "level": "INFO", "propagate": False}
        for name in ("django.request", "django.server")
    }
)
