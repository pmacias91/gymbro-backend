import os
from datetime import timedelta
from ipaddress import ip_network
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent.parent
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = False
ALLOWED_HOSTS = os.getenv("DJANGO_ALLOWED_HOSTS", "").split(",")
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "common",
    "apps.accounts",
    "apps.location",
    "apps.gyms",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "common.middleware.ApiNoStoreMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "sandbox.sqlite3",
        "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"},
        "TEST": {"NAME": BASE_DIR / "test.sqlite3"},
    }
}
AUTH_USER_MODEL = "accounts.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 15},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["apps.accounts.authentication.JWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "EXCEPTION_HANDLER": "common.exceptions.exception_handler",
    "DEFAULT_SCHEMA_CLASS": "apps.accounts.openapi.AutoSchema",
    "DEFAULT_THROTTLE_RATES": {
        "register": "5/hour",
        "login": "10/minute",
        "refresh": "30/minute",
        "logout": "30/minute",
    },
    "NUM_PROXIES": 0,
}
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=5),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "SIGNING_KEY": os.environ["JWT_SIGNING_KEY"],
    "CHECK_REVOKE_TOKEN": True,
}
# API docs are opt-in outside local settings.
API_DOCS_ENABLED = os.getenv("API_DOCS_ENABLED", "false").lower() == "true"
SPECTACULAR_SETTINGS = {
    "TITLE": "Gymbro API",
    "DESCRIPTION": (
        'Errors: `{"errors": {...}}`. Native clients use Bearer tokens; '
        "browsers use session cookies and `X-CSRFToken` for writes."
    ),
    "VERSION": "1.0.0",
    "SCHEMA_PATH_PREFIX": r"/api/v1",
    "GET_MOCK_REQUEST": "common.openapi.build_mock_request",
    "SERVE_INCLUDE_SCHEMA": False,
    # Keep request-only fields out of response schemas.
    "COMPONENT_SPLIT_REQUEST": True,
    # Serve Swagger assets locally.
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "SWAGGER_UI_SETTINGS": {"persistAuthorization": True, "displayRequestDuration": True},
    "ENUM_NAME_OVERRIDES": {
        "ClientTypeEnum": "apps.accounts.choices.ClientTypeChoices",
        "NativeClientTypeEnum": "apps.accounts.choices.NATIVE_CLIENT_TYPE_CHOICES",
        "GymImportFieldEnum": "apps.gyms.csv_import.GYM_FIELDS",
    },
}
# Host-only cookies: no Domain attribute. The refresh is sent only to browser auth.
AUTH_ACCESS_COOKIE = "gymbro_access"
AUTH_REFRESH_COOKIE = "gymbro_refresh"
AUTH_ACCESS_COOKIE_PATH = "/api/v1/"
AUTH_REFRESH_COOKIE_PATH = "/api/v1/auth/session/"
AUTH_COOKIE_SECURE = True
AUTH_COOKIE_SAMESITE = "Lax"
AUTH_INSTALLATION_COOKIE = "gymbro_installation"
AUTH_INSTALLATION_COOKIE_AGE = 365 * 24 * 60 * 60
AUTH_SESSION_RETENTION_DAYS = 30
# Verified email is required for application sessions.
AUTH_EMAIL_CODE_SECONDS = 600
AUTH_EMAIL_GRANT_SECONDS = 600
AUTH_EMAIL_MAX_ATTEMPTS = 5
AUTH_EMAIL_RESEND_SECONDS = 60
AUTH_EMAIL_SEND_PER_EMAIL_HOUR = 5
AUTH_EMAIL_SEND_PER_IP_HOUR = 30
AUTH_EMAIL_SEND_GLOBAL_HOUR = 1000
AUTH_EMAIL_VERIFY_PER_EMAIL_HOUR = 15
AUTH_EMAIL_VERIFY_PER_IP_HOUR = 100
AUTH_EMAIL_OUTBOX_MAX_ATTEMPTS = 6
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "true").lower() == "true"
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "false").lower() == "true"
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "App <noreply@example.com>")
# Forwarded client IPs are accepted only from explicitly trusted proxy networks.
AUTH_TRUSTED_PROXY_CIDRS = tuple(
    value.strip() for value in os.getenv("AUTH_TRUSTED_PROXY_CIDRS", "").split(",") if value.strip()
)
try:
    for proxy_cidr in AUTH_TRUSTED_PROXY_CIDRS:
        ip_network(proxy_cidr)
except ValueError as exc:
    raise ImproperlyConfigured("AUTH_TRUSTED_PROXY_CIDRS must contain valid network CIDRs") from exc
CSRF_COOKIE_SECURE = True
CSRF_COOKIE_SAMESITE = "Lax"
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"standard": {"format": "{asctime} {levelname} {name} {message}", "style": "{"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "standard"}},
    "root": {"handlers": ["console"], "level": os.getenv("LOG_LEVEL", "INFO")},
    # Django request logs can contain user-controlled URLs: only log safe diagnostics below.
    "loggers": {
        "django.request": {"handlers": [], "propagate": False},
        "django.server": {"handlers": [], "propagate": False},
    },
}
