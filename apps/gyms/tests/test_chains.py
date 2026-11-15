import uuid

import pytest
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms.models import Gym, GymChain
from apps.gyms.tests.factories import make_chain, make_gym
from apps.location.models import City, Country

pytestmark = pytest.mark.django_db


@pytest.fixture
def chain_setup():
    country = Country.objects.create(name="Spain", iso_code="ES")
    city = City.objects.create(country=country, name="Café Town")
    chain = make_chain(name="Énergie Fitness")
    return city, chain


@pytest.fixture
def admin_client():
    client = Client()
    client.force_login(User.objects.create_superuser("admin@example.com", "TestPassword123!"))
    return client


def gym_form(city, chain=None, **changes):
    data = {
        "name": "Central Gym",
        "chain": chain.pk if chain else "",
        "city": city.pk,
        "is_active": "on",
        "address": "1 Test Street",
        "postal_code": "",
        "slug": "central-gym",
        "_save": "Save",
    }
    return data | changes


def test_chain_identity_optional_membership_and_protection(chain_setup):
    city, chain = chain_setup
    with pytest.raises(IntegrityError), transaction.atomic():
        make_chain(name="ÉNERGIE FITNESS")
    chained = make_gym(city=city, chain=chain, name="Énergie Centre")
    independent = make_gym(city=city, name="Corner Gym")
    assert independent.chain is None
    assert list(chain.gyms.all()) == [chained]
    with pytest.raises(ProtectedError):
        chain.delete()
    # Detaching the last gym makes it independent and frees the chain for deletion.
    chained.chain = None
    chained.save()
    chain.delete()
    chained.refresh_from_db()
    assert chained.chain is None


def test_admin_creates_and_edits_chains(chain_setup, admin_client):
    _, chain = chain_setup
    response = admin_client.post(
        "/admin/gyms/gymchain/add/", {"name": "Iron House", "slug": "iron-house", "is_active": "on"}
    )
    assert response.status_code == 302
    created = GymChain.objects.get(name="Iron House")
    response = admin_client.post(
        f"/admin/gyms/gymchain/{created.pk}/change/",
        {"name": "Iron House Gyms", "slug": "iron-house", "is_active": "on"},
    )
    assert response.status_code == 302
    created.refresh_from_db()
    assert created.name == "Iron House Gyms"
    # A duplicate slug is reported on the form instead of failing in SQLite.
    response = admin_client.post("/admin/gyms/gymchain/add/", {"name": "énergie fitness"})
    assert response.status_code == 200
    assert response.context["adminform"].form.errors
    assert GymChain.objects.count() == 2


def test_admin_assigns_changes_and_clears_gym_chain(chain_setup, admin_client):
    city, chain = chain_setup
    form = admin_client.get("/admin/gyms/gym/add/")
    assert form.status_code == 200
    assert "chain" in form.context["adminform"].form.fields
    assert not form.context["adminform"].form.fields["chain"].required

    assert admin_client.post("/admin/gyms/gym/add/", gym_form(city, chain)).status_code == 302
    gym = Gym.objects.get(name="Central Gym")
    assert gym.chain == chain
    assert (
        admin_client.post(
            "/admin/gyms/gym/add/",
            gym_form(city, name="Corner Gym", slug="corner-gym", address="2 Street"),
        ).status_code
        == 302
    )
    assert Gym.objects.get(name="Corner Gym").chain is None

    other = make_chain(name="Iron House")
    url = f"/admin/gyms/gym/{gym.pk}/change/"
    assert admin_client.post(url, gym_form(city, other)).status_code == 302
    gym.refresh_from_db()
    assert gym.chain == other
    assert admin_client.post(url, gym_form(city)).status_code == 302
    gym.refresh_from_db()
    assert gym.chain is None


def test_admin_lists_filters_and_searches_gyms_by_chain(chain_setup, admin_client):
    city, chain = chain_setup
    chained = make_gym(city=city, chain=chain, name="Énergie Centre")
    independent = make_gym(city=city, name="Corner Gym")

    def listed(**params):
        response = admin_client.get("/admin/gyms/gym/", params)
        assert response.status_code == 200
        return set(response.context["cl"].queryset)

    assert listed(chain__id__exact=chain.pk) == {chained}
    assert listed(chain__isnull="True") == {independent}
    assert listed(q="Énergie Fitness") == {chained}
    chains = admin_client.get("/admin/gyms/gymchain/")
    assert chains.status_code == 200
    assert f"chain__id__exact={chain.pk}" in chains.content.decode()
    autocomplete = admin_client.get(
        "/admin/autocomplete/",
        {"app_label": "gyms", "model_name": "gym", "field_name": "chain", "term": "Éner"},
    )
    assert [row["id"] for row in autocomplete.json()["results"]] == [str(chain.pk)]


def test_chain_endpoint_is_public_searchable_and_paginated(chain_setup):
    _, chain = chain_setup
    client = APIClient()
    result = client.get("/api/v1/gym-chains/")
    assert result.status_code == 200
    assert result.data == {
        "count": 1,
        "next": None,
        "previous": None,
        "results": [
            {
                "id": str(chain.pk),
                "name": chain.name,
                "slug": chain.slug,
                "website_url": "",
                "is_active": True,
            }
        ],
    }
    GymChain.objects.bulk_create(
        GymChain(name=f"Chain {index:02}", slug=f"chain-{index:02}") for index in range(50)
    )
    first_page = client.get("/api/v1/gym-chains/")
    assert first_page.data["count"] == 51
    assert len(first_page.data["results"]) == 50
    assert first_page.data["next"] is not None
    assert len(client.get(first_page.data["next"]).data["results"]) == 1
    assert client.get("/api/v1/gym-chains/", {"search": "Énergie"}).data["count"] == 1
    assert client.post("/api/v1/gym-chains/", {"name": "New"}).status_code in (401, 405)


def test_gym_responses_expose_chain_or_independence(chain_setup):
    city, chain = chain_setup
    chained = make_gym(city=city, chain=chain, name="Énergie Centre")
    independent = make_gym(city=city, name="Corner Gym")
    # Assert on the rendered JSON: that is the contract clients receive.
    rows = {row["id"]: row for row in APIClient().get("/api/v1/gyms/").json()["results"]}
    assert rows[str(chained.pk)]["chain"] == str(chain.pk)
    assert rows[str(independent.pk)]["chain"] is None

    user = User.objects.create_user(
        "user@example.com", "TestPassword123!", email_verified_at=timezone.now()
    )
    client = APIClient()
    client.force_authenticate(user)
    for gym in (chained, independent):
        joined = client.post(
            "/api/v1/users/me/gyms/",
            {"gym_id": str(gym.pk), "access_type": "MEMBERSHIP"},
            format="json",
        )
        assert joined.status_code == 201, joined.data
    memberships = {
        row["gym"]["id"]: row["gym"] for row in client.get("/api/v1/users/me/gyms/").json()
    }
    assert memberships[str(chained.pk)]["chain"] == str(chain.pk)
    assert memberships[str(independent.pk)]["chain"] is None


def test_chain_filter_combines_with_search_and_location_filters(chain_setup):
    city, chain = chain_setup
    country = city.country
    other_city = City.objects.create(country=country, name="Other Town")
    abroad = City.objects.create(
        country=Country.objects.create(name="France", iso_code="FR"), name="Paris"
    )
    other_chain = make_chain(name="Iron House")
    centre = make_gym(city=city, chain=chain, name="Énergie Centre")
    harbour = make_gym(city=other_city, chain=chain, name="Énergie Harbour")
    paris = make_gym(city=abroad, chain=chain, name="Énergie Paris")
    make_gym(city=city, chain=chain, name="Énergie Closed", is_active=False)
    make_gym(city=city, chain=other_chain, name="Iron Centre")
    make_gym(city=city, name="Corner Centre")
    client = APIClient()

    def ids(**params):
        response = client.get("/api/v1/gyms/", params)
        assert response.status_code == 200, response.data
        return {row["id"] for row in response.data["results"]}

    assert ids(chain_id=chain.pk) == {str(centre.pk), str(harbour.pk), str(paris.pk)}
    assert ids(chain_id=chain.pk, country_id=country.pk) == {str(centre.pk), str(harbour.pk)}
    assert ids(chain_id=chain.pk, city_id=city.pk) == {str(centre.pk)}
    assert ids(chain_id=chain.pk, search="Harbour") == {str(harbour.pk)}
    assert ids(chain_id=other_chain.pk, city_id=city.pk, search="Centre") == {
        str(Gym.objects.get(name="Iron Centre").pk)
    }
    assert ids(chain_id=chain.pk, city_id=abroad.pk, search="Harbour") == set()
    assert len(ids(city_id=city.pk, search="Centre")) == 3
    assert ids(chain_id=uuid.uuid4()) == set()
    assert client.get("/api/v1/gyms/", {"chain_id": "invalid"}).status_code == 400


def test_independent_filter_combines_with_search_and_location_filters(chain_setup):
    city, chain = chain_setup
    abroad = City.objects.create(
        country=Country.objects.create(name="France", iso_code="FR"), name="Paris"
    )
    chained = make_gym(city=city, chain=chain, name="Énergie Centre")
    corner = make_gym(city=city, name="Corner Centre")
    harbour = make_gym(city=city, name="Harbour Gym")
    paris = make_gym(city=abroad, name="Paris Centre")
    make_gym(city=city, name="Closed Corner", is_active=False)
    client = APIClient()

    def ids(**params):
        response = client.get("/api/v1/gyms/", params)
        assert response.status_code == 200, response.data
        return {row["id"] for row in response.data["results"]}

    independent = {str(corner.pk), str(harbour.pk), str(paris.pk)}
    # An absent or empty parameter must not filter: every visible gym is listed.
    assert ids() == independent | {str(chained.pk)}
    assert ids(independent="") == independent | {str(chained.pk)}
    assert ids(independent="true") == independent
    assert ids(independent="false") == {str(chained.pk)}
    assert ids(independent="true", city_id=city.pk) == {str(corner.pk), str(harbour.pk)}
    assert ids(independent="true", country_id=abroad.country_id) == {str(paris.pk)}
    assert ids(independent="true", search="Centre") == {str(corner.pk), str(paris.pk)}
    assert ids(independent="true", city_id=city.pk, search="Centre") == {str(corner.pk)}
    assert ids(independent="false", chain_id=chain.pk) == {str(chained.pk)}
    contradictory = client.get("/api/v1/gyms/", {"independent": "true", "chain_id": chain.pk})
    assert contradictory.status_code == 400
    assert "independent" in contradictory.data["errors"]
    assert client.get("/api/v1/gyms/", {"independent": "maybe"}).status_code == 400
