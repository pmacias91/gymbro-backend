import os
import subprocess
import sys

import pytest
import yaml
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from drf_spectacular.drainage import reset_generator_stats

from common.openapi import docs_urlpatterns


@pytest.fixture
def schema(tmp_path):
    """Generate like CI would: fail on any warning and validate against the OpenAPI spec."""
    reset_generator_stats()
    target = tmp_path / "schema.yaml"
    call_command("spectacular", "--validate", "--fail-on-warn", "--file", str(target))
    return yaml.safe_load(target.read_text())


def security(schema, path, method):
    return schema["paths"][f"/api/v1{path}"][method]["security"]


def test_schema_documents_every_api_route_without_warnings(schema):
    from django.urls import get_resolver

    def api_routes(patterns, prefix=""):
        for pattern in patterns:
            route = prefix + str(pattern.pattern)
            if hasattr(pattern, "url_patterns"):
                yield from api_routes(pattern.url_patterns, route)
            elif route.startswith("api/v1/"):
                yield route

    documented = {path.removeprefix("/") for path in schema["paths"]}
    routes = {
        route.replace("<uuid:", "{").replace(">", "}")
        for route in api_routes(get_resolver().url_patterns)
    }
    assert routes == documented


def test_schema_security_matches_enforced_authentication(schema):
    anonymous_or_token = [{"jwtAuth": []}, {"cookieAuth": []}, {}]
    assert security(schema, "/gyms/", "get") == anonymous_or_token
    assert security(schema, "/gym-chains/", "get") == anonymous_or_token
    # Personal endpoints: a token, or the cookie plus CSRF for writes; never anonymous.
    assert security(schema, "/users/me/gyms/", "get") == [{"jwtAuth": []}, {"cookieAuth": []}]
    assert security(schema, "/users/me/gyms/", "put") == [
        {"jwtAuth": []},
        {"cookieAuth": [], "csrfToken": []},
    ]
    # Catalogue writes are admin-only: credentials required, never anonymous.
    for path in ("/gyms/", "/gym-chains/"):
        assert security(schema, path, "post") == [
            {"jwtAuth": []},
            {"cookieAuth": [], "csrfToken": []},
        ]
    # The gym import preview is admin-only as well.
    assert security(schema, "/gyms/import/", "post") == [
        {"jwtAuth": []},
        {"cookieAuth": [], "csrfToken": []},
    ]
    # Browser sign-in is public but rejected without the CSRF token.
    assert security(schema, "/auth/session/", "post") == [{"csrfToken": []}]
    assert security(schema, "/auth/csrf/", "get") == [{}]
    assert set(schema["components"]["securitySchemes"]) == {"jwtAuth", "cookieAuth", "csrfToken"}
    assert schema["components"]["securitySchemes"]["cookieAuth"]["name"] == (
        settings.AUTH_ACCESS_COOKIE
    )


def test_schema_describes_custom_request_and_response_bodies(schema):
    paths = schema["paths"]
    body = "requestBody"

    def json_schema(part):
        return part["content"]["application/json"]["schema"]

    login = paths["/api/v1/auth/login/"]["post"]
    assert json_schema(login["responses"]["200"])["$ref"].endswith("/TokenPair")
    replace = paths["/api/v1/users/me/gyms/"]["put"]
    assert json_schema(replace[body])["$ref"].endswith("/GymMembershipReplaceRequest")
    assert json_schema(replace["responses"]["200"])["type"] == "array"
    assert json_schema(replace["responses"]["400"])["$ref"].endswith("/ErrorResponse")
    add_gym = paths["/api/v1/gyms/"]["post"]
    assert json_schema(add_gym[body])["$ref"].endswith("/GymRequest")
    assert json_schema(add_gym["responses"]["201"])["$ref"].endswith("/Gym")
    assert {"400", "401", "403"} <= set(add_gym["responses"])
    assert "parameters" not in add_gym  # list filters do not apply to creation
    filters = {p["name"] for p in paths["/api/v1/gyms/"]["get"]["parameters"]}
    assert filters == {"search", "page", "country_id", "city_id", "chain_id", "independent"}
    assert schema["components"]["schemas"]["Gym"]["properties"]["chain"]["nullable"] is True


def test_swagger_ui_is_served_from_local_static_files(client):
    page = client.get("/api/docs/")
    assert page.status_code == 200
    html = page.content.decode()
    assert "/static/drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js" in html
    assert "https://" not in html and "http://" not in html
    schema = client.get("/api/schema/", HTTP_ACCEPT="application/json")
    assert schema.status_code == 200
    assert schema.json()["info"]["title"] == "Gymbro API"


def test_docs_routes_exist_only_when_enabled():
    with override_settings(API_DOCS_ENABLED=True):
        assert [route.name for route in docs_urlpatterns()] == ["api-schema", "api-docs"]
    with override_settings(API_DOCS_ENABLED=False):
        assert docs_urlpatterns() == []


@pytest.mark.parametrize(("value", "expected"), [(None, "False"), ("true", "True")])
def test_docs_are_off_by_default_outside_local_settings(value, expected):
    env = {**os.environ, "DJANGO_SECRET_KEY": "test", "JWT_SIGNING_KEY": "test"}
    env.pop("API_DOCS_ENABLED", None)
    if value is not None:
        env["API_DOCS_ENABLED"] = value
    result = subprocess.run(
        [sys.executable, "-c", "import config.settings.base as s; print(s.API_DOCS_ENABLED)"],
        env=env,
        cwd=settings.BASE_DIR,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == expected


def test_schema_describes_the_gym_import_upload(schema):
    operation = schema["paths"]["/api/v1/gyms/import/"]["post"]
    components = schema["components"]["schemas"]
    assert list(operation["requestBody"]["content"]) == ["multipart/form-data"]
    assert operation["requestBody"]["required"] is True
    request = operation["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert request["$ref"].endswith("/GymImportRequest")
    fields = components["GymImportRequest"]
    assert set(fields["required"]) == {"file", "city_id"}  # no dry_run: the import is saved
    assert fields["properties"]["file"]["type"] == "string"
    assert fields["properties"]["file"]["format"] == "binary"
    assert fields["properties"]["city_id"]["format"] == "uuid"
    assert fields["properties"]["dry_run"]["type"] == "boolean"
    assert fields["properties"]["dry_run"]["default"] is False
    responses = operation["responses"]
    assert set(responses) == {"200", "400", "401", "403", "413", "415"}
    result = responses["200"]["content"]["application/json"]["schema"]
    assert result["$ref"].endswith("/GymImportResult")
    assert [
        option["$ref"].rsplit("/", 1)[1] for option in components["GymImportResult"]["oneOf"]
    ] == [
        "GymImportPreview",
        "GymImportApplied",
    ]
    assert set(components["GymImportApplied"]["properties"]) == {"applied"}
    assert "import history" in operation["description"]
    assert "recorded" in fields["properties"]["dry_run"]["description"]
    assert set(components["GymImportPreview"]["properties"]) == {
        "dry_run",
        "city",
        "summary",
        "rows",
    }
    assert set(components["GymImportRow"]["properties"]) == {
        "line",
        "action",
        "gym",
        "duplicate_of_gym_id",
        "duplicate_of_line",
        "update_of_gym_id",
        "changes",
        "errors",
        "warnings",
        "conflicts",
    }
    assert components["GymImportRow"]["properties"]["action"]["allOf"]
    assert components["GymImportRowActionEnum"]["enum"] == [
        "create",
        "update",
        "duplicate",
        "error",
    ]
    assert set(components["GymImportChange"]["properties"]) == {"field", "old", "new"}
    assert components["GymImportGym"]["properties"]["chain"]["nullable"] is True
