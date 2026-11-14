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
        return {"name": "Iron House"}
    return {"name": "Central Gym", "city": str(city.pk)}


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

    chain = client.post(ENDPOINTS[GymChain], {"name": "Iron House"}, format="json")
    assert chain.status_code == 201, chain.data
    assert set(chain.json()) == {"id", "name"}
    chained = client.post(
        ENDPOINTS[Gym],
        {
            "name": "Iron Centre",
            "city": str(city.pk),
            "chain": chain.json()["id"],
            "address": "1 Test Street",
            "postal_code": "28001",
            # Not writable: ignored, so the new gym gets its own ID and is active.
            "id": str(uuid.uuid4()),
            "is_active": False,
        },
        format="json",
    )
    assert chained.status_code == 201, chained.data
    independent = client.post(
        ENDPOINTS[Gym], {"name": "Corner Gym", "city": str(city.pk), "chain": None}, format="json"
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
    GymChain.objects.create(name="Énergie Fitness")
    Gym.objects.create(city=city, name="Café Gym", address="1 Test Street", external_code="X1")
    return client_for(user)


@pytest.mark.parametrize(
    ("model", "data", "error_field"),
    [
        # Case- and accent-insensitive uniqueness that DRF alone would miss.
        (GymChain, {"name": "ÉNERGIE FITNESS"}, "non_field_errors"),
        (Gym, {"name": "CAFÉ GYM", "address": "1 TEST STREET"}, "non_field_errors"),
        (Gym, {"name": "Other", "external_code": "X1"}, "non_field_errors"),
        (GymChain, {"name": ""}, "name"),
        (GymChain, {"name": "x" * 121}, "name"),
        (Gym, {"name": "New", "postal_code": "9" * 21}, "postal_code"),
        (Gym, {"name": "New", "city": str(uuid.uuid4())}, "city"),
        (Gym, {"name": "New", "chain": str(uuid.uuid4())}, "chain"),
        (Gym, {"city": None}, "city"),
    ],
)
def test_creation_applies_the_model_validation(city, admin_client, model, data, error_field):
    if model is Gym:
        data = {"city": str(city.pk), **data}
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
        (GymChain, {"name": "ÉNERGIE FITNESS"}),
        (Gym, {"name": "CAFÉ GYM", "address": "1 TEST STREET"}),
        (Gym, {"name": "Other", "external_code": "X1"}),
    ],
)
def test_duplicates_are_reported_exactly_like_the_admin_form(city, admin_client, model, data):
    if model is Gym:
        data = {"city": str(city.pk), **data}
    api_errors = admin_client.post(ENDPOINTS[model], data, format="json").json()["errors"]
    browser = Client()
    browser.force_login(User.objects.get(email="admin@example.com"))
    form_data = {"chain": "", "address": "", "postal_code": "", "external_code": ""}
    form_data |= {"is_active": "on"} if model is Gym else {}
    page = browser.post(f"/admin/gyms/{model._meta.model_name}/add/", form_data | data)
    assert page.status_code == 200  # the admin re-displays the form with its errors
    assert api_errors == {
        "non_field_errors": list(page.context["adminform"].form.non_field_errors())
    }


def test_values_unique_only_within_their_scope_are_accepted(city, admin_client):
    other_city = City.objects.create(country=city.country, name="Other Town")
    accepted = [
        {"name": "Café Gym", "address": "2 Other Street", "city": str(city.pk)},
        {"name": "Café Gym", "address": "1 Test Street", "city": str(other_city.pk)},
        {"name": "Another", "external_code": "X1", "city": str(other_city.pk)},
        # Blank external codes never conflict.
        {"name": "Blank One", "city": str(city.pk)},
        {"name": "Blank Two", "city": str(city.pk)},
    ]
    for data in accepted:
        response = admin_client.post(ENDPOINTS[Gym], data, format="json")
        assert response.status_code == 201, (data, response.data)


def test_a_conflict_saved_after_validation_is_a_400_not_a_500(admin_client):
    # Simulate another request saving the same chain between validation and insert.
    with patch.object(GymChain, "full_clean"):
        response = admin_client.post(
            ENDPOINTS[GymChain], {"name": "énergie fitness"}, format="json"
        )
    assert response.status_code == 400
    assert "non_field_errors" in response.json()["errors"]
    assert GymChain.objects.count() == 1
