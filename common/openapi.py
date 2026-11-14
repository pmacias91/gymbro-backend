"""Shared OpenAPI building blocks: docs routes and the common error envelope."""

from django.conf import settings
from django.urls import path
from drf_spectacular import plumbing
from drf_spectacular.utils import OpenApiResponse
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework import serializers
from rest_framework.test import APIRequestFactory


class ErrorResponseSerializer(serializers.Serializer):
    """Every API error uses this envelope."""

    errors = serializers.DictField(
        help_text=("Field messages or `detail`, with optional `code` and `retry_after`.")
    )


ERROR_DESCRIPTIONS = {
    400: "Invalid request: field names map to lists of messages.",
    401: "Missing, invalid or expired credentials.",
    403: "Not allowed, or the CSRF check failed.",
    404: "Not found, or not owned by the current user.",
    409: "Already completed: the account exists, sign in instead.",
    410: "This endpoint is no longer available.",
    413: "The request body is too large.",
    415: "Unsupported content type for this endpoint.",
    429: "Rate limited. Retry after the number of seconds in the Retry-After header.",
}


def error_responses(*status_codes):
    """Document error status codes with the shared error envelope."""
    return {
        code: OpenApiResponse(ErrorResponseSerializer, description=ERROR_DESCRIPTIONS[code])
        for code in status_codes
    }


def build_mock_request(method, path, view, original_request, **kwargs):
    """Set view.request before schema generation for method-dependent authenticators."""
    view.request = getattr(APIRequestFactory(), method.lower())(path=path)
    return plumbing.build_mock_request(method, path, view, original_request, **kwargs)


def docs_urlpatterns():
    """Schema and Swagger UI routes, only when API_DOCS_ENABLED is set."""
    if not settings.API_DOCS_ENABLED:
        return []
    return [
        path("api/schema/", SpectacularAPIView.as_view(), name="api-schema"),
        path("api/docs/", SpectacularSwaggerView.as_view(url_name="api-schema"), name="api-docs"),
    ]
