import uuid

import pytest
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from rest_framework.test import APIClient

from apps.location.models import City, Country

pytestmark = pytest.mark.django_db


@pytest.fixture
def geography():
    country = Country.objects.create(name="Spain", iso_code="ES")
    city = City.objects.create(country=country, name="Café Town", province="Test Province")
    return country, city


def test_geography_identity_constraints_and_protection(geography):
    country, city = geography
    assert city.country == country
    City.objects.create(country=country, name=city.name, province="Another province")
    with pytest.raises(IntegrityError), transaction.atomic():
        City.objects.create(country=country, name="CAFÉ TOWN", province="TEST PROVINCE")
    city.external_code = "test-code"
    city.save()
    with pytest.raises(IntegrityError), transaction.atomic():
        City.objects.create(country=country, name="Other", external_code="test-code")
    with pytest.raises(IntegrityError), transaction.atomic():
        Country.objects.create(name="Invalid", iso_code="es")
    with pytest.raises(ProtectedError):
        country.delete()


def test_geographic_endpoints_filters_and_domain_ownership(geography):
    country, city = geography
    client = APIClient()
    result = client.get("/api/v1/cities/", {"country_id": country.pk, "search": "Caf"})
    assert result.status_code == 200
    assert result.data["count"] == 1
    assert result.data["results"][0]["id"] == str(city.pk)
    assert client.get("/api/v1/cities/", {"country_id": uuid.uuid4()}).data["count"] == 0
    assert client.get("/api/v1/cities/", {"country_id": "invalid"}).status_code == 400
    for path in ("/api/v1/countries/", "/api/v1/cities/"):
        assert client.get(path).status_code == 200
        assert client.post(path, {}).status_code in (401, 405)
    country.is_active = False
    country.save()
    assert client.get("/api/v1/countries/").data["count"] == 0
    assert client.get("/api/v1/cities/").data["count"] == 0
