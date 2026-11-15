import uuid
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.test import Client, RequestFactory
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms.models import Gym, GymChain
from apps.gyms.tests.factories import make_chain, make_gym
from apps.location.models import City, Country
from common.serializers import CONFLICT_MESSAGE

pytestmark = pytest.mark.django_db

PASSWORD = "TestPassword123!"
ENDPOINTS = {GymChain: "/api/v1/gym-chains/", Gym: "/api/v1/gyms/"}


@pytest.fixture
def city():
    return City.objects.create(
        country=Country.objects.create(name="Spain", iso_code="ES"), name="Town"
    )


def make_user(email, *, perms=(), group_perms=(), **flags):
    user = User.objects.create_user(email, PASSWORD, email_verified_at=timezone.now(), **flags)
    user.user_permissions.set(Permission.objects.filter(codename__in=perms))
    if group_perms:
        group = Group.objects.create(name=f"group-{email}")
        group.permissions.set(Permission.objects.filter(codename__in=group_perms))
        user.groups.add(group)
    return user


def client_for(user):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user)
    return client


def admin_allows_add(user, model):
    """Ask the real Django admin whether this account may add the model."""
    request = RequestFactory().post("/admin/")
    request.user = user or AnonymousUser()
    model_admin = admin.site._registry[model]
    return admin.site.has_permission(request) and model_admin.has_add_permission(request)


def payload(model, city):
    if model is GymChain:
        return {"name": "Iron House", "slug": "iron-house"}
    return {
        "name": "Central Gym",
        "slug": "central-gym",
        "address": "1 Street",
        "city": str(city.pk),
    }


ACCOUNTS = {
    # name: (user factory, may add a chain, may add a gym)
    "anonymous": (lambda: None, False, False),
    "member": (lambda: make_user("member@example.com"), False, False),
    "non-staff with permissions": (
        lambda: make_user("perms@example.com", perms=("add_gym", "add_gymchain")),
        False,
        False,
    ),
    "staff without permissions": (
        lambda: make_user("staff@example.com", is_staff=True),
        False,
        False,
    ),
    "inactive staff with permissions": (
        lambda: make_user(
            "inactive@example.com",
            is_staff=True,
            is_active=False,
            perms=("add_gym", "add_gymchain"),
        ),
        False,
        False,
    ),
    "staff allowed to add gyms": (
        lambda: make_user("gyms@example.com", is_staff=True, perms=("add_gym",)),
        False,
        True,
    ),
    "staff whose group adds chains": (
        lambda: make_user("chains@example.com", is_staff=True, group_perms=("add_gymchain",)),
        True,
        False,
    ),
    "superuser without staff": (
        lambda: make_user("root@example.com", is_superuser=True),
        False,
        False,
    ),
    "superuser": (
        lambda: User.objects.create_superuser(
            "admin@example.com", PASSWORD, email_verified_at=timezone.now()
        ),
        True,
        True,
    ),
}


@pytest.mark.parametrize("account", ACCOUNTS)
def test_creation_follows_django_admin_add_permissions(city, account):
    factory, may_add_chain, may_add_gym = ACCOUNTS[account]
    user = factory()
    client = client_for(user)
    for model, allowed in ((GymChain, may_add_chain), (Gym, may_add_gym)):
        assert admin_allows_add(user, model) is allowed, "expectation differs from the admin"
        count = model.objects.count()
        response = client.post(ENDPOINTS[model], payload(model, city), format="json")
        if allowed:
            assert response.status_code == 201, response.data
            assert model.objects.count() == count + 1
        else:
            assert response.status_code == (401 if user is None else 403)
            assert model.objects.count() == count
        # Reading stays public for everyone.
        assert client.get(ENDPOINTS[model]).status_code == 200


def test_admin_adds_chain_and_gyms_through_a_real_login(city):
    User.objects.create_superuser("admin@example.com", PASSWORD, email_verified_at=timezone.now())
    client = APIClient()
    login = client.post(
        "/api/v1/auth/login/", {"email": "admin@example.com", "password": PASSWORD}, format="json"
    )
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")

    chain = client.post(
        ENDPOINTS[GymChain], {"name": "Iron House", "slug": "iron-house"}, format="json"
    )
    assert chain.status_code == 201, chain.data
    assert set(chain.json()) == {"id", "name", "slug", "website_url", "is_active"}
    chained = client.post(
        ENDPOINTS[Gym],
        {
            "name": "Iron Centre",
            "slug": "iron-centre",
            "city": str(city.pk),
            "chain": chain.json()["id"],
            "address": "1 Test Street",
            "postal_code": "28001",
            # The supplied ID is ignored; the gym gets its own UUID.
            "id": str(uuid.uuid4()),
            "is_active": True,
        },
        format="json",
    )
    assert chained.status_code == 201, chained.data
    independent = client.post(
        ENDPOINTS[Gym],
        {
            "name": "Corner Gym",
            "slug": "corner-gym",
            "address": "2 Street",
            "city": str(city.pk),
            "chain": None,
        },
        format="json",
    )
    assert independent.status_code == 201, independent.data
    assert independent.json()["chain"] is None

    created = Gym.objects.get(pk=chained.json()["id"])
    assert created.is_active and str(created.chain_id) == chain.json()["id"]
    # New records are immediately part of the public catalogue, in the same shape.
    public = APIClient().get(ENDPOINTS[Gym], {"chain_id": chain.json()["id"]}).json()
    assert public["results"] == [chained.json()]


@pytest.fixture
def admin_client(city):
    user = User.objects.create_superuser("admin@example.com", PASSWORD)
    make_chain(name="Énergie Fitness")
    make_gym(city=city, name="Café Gym", address="1 Test Street", slug="X1")
    return client_for(user)


@pytest.mark.parametrize(
    ("model", "data", "error_field"),
    [
        # Global slug uniqueness and case-insensitive gym locations.
        (GymChain, {"name": "Other", "slug": "energie-fitness"}, "slug"),
        (Gym, {"name": "CAFÉ GYM", "address": "1 TEST STREET"}, "non_field_errors"),
        (Gym, {"name": "Other", "slug": "X1"}, "slug"),
        (GymChain, {"name": ""}, "name"),
        (GymChain, {"name": "x" * 121}, "name"),
        (Gym, {"name": "New", "postal_code": "9" * 21}, "postal_code"),
        (Gym, {"name": "New", "city": str(uuid.uuid4())}, "city"),
        (Gym, {"name": "New", "chain": str(uuid.uuid4())}, "chain"),
        (Gym, {"city": None}, "city"),
    ],
)
def test_creation_applies_the_model_validation(city, admin_client, model, data, error_field):
    data = {"slug": "new-slug", **data}
    if model is Gym:
        data = {"address": "1 Street", "city": str(city.pk), **data}
    count = model.objects.count()
    response = admin_client.post(ENDPOINTS[model], data, format="json")
    assert response.status_code == 400
    errors = response.json()["errors"]
    assert error_field in errors
    # Rejected by validation, not by the database safety net for concurrent saves.
    assert CONFLICT_MESSAGE not in str(errors)
    assert model.objects.count() == count


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (GymChain, {"name": "Other", "slug": "energie-fitness"}),
        (Gym, {"name": "CAFÉ GYM", "slug": "another", "address": "1 TEST STREET"}),
        (Gym, {"name": "Other", "slug": "X1"}),
    ],
)
def test_duplicates_are_reported_exactly_like_the_admin_form(city, admin_client, model, data):
    data = {"slug": "new", **data}
    if model is Gym:
        data = {"city": str(city.pk), "address": "1 Street", **data}
    errors = admin_client.post(ENDPOINTS[model], data, format="json").json()["errors"]
    browser = Client()
    browser.force_login(User.objects.get(email="admin@example.com"))
    page = browser.post(f"/admin/gyms/{model._meta.model_name}/add/", {"is_active": "on", **data})
    form_errors = dict(page.context["adminform"].form.errors)
    if "__all__" in form_errors:
        form_errors["non_field_errors"] = form_errors.pop("__all__")
    assert errors == form_errors


def test_location_is_city_scoped_but_slug_is_global(city, admin_client):
    other_city = City.objects.create(country=city.country, name="Other Town")
    for index, (address, target_city) in enumerate(
        [("2 Street", city), ("1 Test Street", other_city)]
    ):
        response = admin_client.post(
            ENDPOINTS[Gym],
            {
                "name": "Café Gym",
                "slug": f"new-{index}",
                "address": address,
                "city": str(target_city.pk),
            },
            format="json",
        )
        assert response.status_code == 201, response.data
    response = admin_client.post(
        ENDPOINTS[Gym],
        {"name": "Other", "slug": "X1", "address": "3 Street", "city": str(other_city.pk)},
        format="json",
    )
    assert response.status_code == 400 and "slug" in response.data["errors"]


def test_a_conflict_saved_after_validation_is_a_400_not_a_500(admin_client):
    from django.db import IntegrityError

    with patch.object(GymChain.objects, "create", side_effect=IntegrityError("race")):
        response = admin_client.post(
            ENDPOINTS[GymChain], {"name": "New", "slug": "new"}, format="json"
        )
    assert response.status_code == 400
    assert "non_field_errors" in response.data["errors"]
    assert GymChain.objects.count() == 1
