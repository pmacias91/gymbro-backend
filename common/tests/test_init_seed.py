import io

import pytest
from django.core.management import call_command, get_commands
from django.core.management.base import CommandError
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.gyms.management.commands.import_gyms import CATALOGUE_DIRECTORY
from apps.gyms.models import Gym, GymChain, GymImport, UserGym
from apps.gyms.tests.factories import make_user_gym
from apps.location.models import City, Country

pytestmark = pytest.mark.django_db
MODELS = (User, Country, City, GymChain, Gym, UserGym, GymImport)
PASSWORD = "TestPassword123!"


@pytest.fixture(autouse=True)
def fast_password_hashes(settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    settings.SETTINGS_MODULE = "config.settings.local"


def seed(**options):
    output = io.StringIO()
    call_command("init_seed", stdout=output, **options)
    return output.getvalue()


def snapshot():
    return {model: list(model.objects.order_by("pk").values()) for model in MODELS}


def test_seed_creates_verified_accounts_and_the_anonymous_catalogue():
    output = seed()

    assert User.objects.count() == 4
    for user in User.objects.all():
        assert user.check_password(PASSWORD)
        assert user.email_verified_at and user.is_active
        assert user.is_staff == (user.email in ("staff@example.com", "admin@example.com"))
        assert user.is_superuser == (user.email == "admin@example.com")
    city = City.objects.get()
    assert (city.name, city.region, city.province) == ("city-a", "region-a", "province-a")
    assert city.country.iso_code == "ES"
    assert list(GymChain.objects.values_list("name", flat=True)) == [
        f"Chain {letter}" for letter in "ABCDEF"
    ]
    assert Gym.objects.filter(city=city).count() == 44
    assert Gym.objects.filter(is_active=True).count() == 40
    assert Gym.objects.filter(is_active=False).count() == 4
    assert not GymImport.objects.exists()
    for gym in Gym.objects.all():
        label = gym.slug.removeprefix("city-a-").upper()
        assert gym.name == f"Gym {label}"
        assert gym.address == f"Test Street {label}, 1"
        assert gym.chain.name == f"Chain {label[0]}"
    assert "44 created" in output and "Accounts: 4 created" in output

    client = APIClient()
    client.force_authenticate(User.objects.get(email="user@example.com"))
    response = client.get("/api/v1/gyms/", {"city_id": str(city.pk)})
    assert response.status_code == 200
    assert response.data["count"] == 40
    assert len(response.data["results"]) == 40


def test_repeating_the_seed_preserves_accounts_catalogue_and_memberships():
    seed()
    user = User.objects.get(email="user@example.com")
    user.set_password("AnotherPassword123!")
    user.first_name = "Existing"
    user.save()
    gym = Gym.objects.first()
    gym.name, gym.is_active = "Edited gym", False
    gym.save()
    make_user_gym(user=user, gym=gym, access_type="MEMBERSHIP")
    before = snapshot()

    output = seed()

    assert snapshot() == before
    assert "gyms: 0 created, 0 updated, 44 unchanged" in output
    assert "Accounts: 0 created, 4 unchanged" in output


def test_dry_run_rolls_back_accounts_locations_chains_and_gyms():
    before = snapshot()
    output = seed(dry_run=True)
    assert snapshot() == before
    assert "DRY RUN" in output
    assert "44 created" in output and "Accounts: 4 would be created" in output


def test_explicit_updates_keep_ids_memberships_and_nonempty_optional_values():
    seed()
    gym = Gym.objects.get(slug="city-a-a01")
    gym.name, gym.postal_code, gym.is_active = "Edited gym", "99999", False
    gym.save()
    member = make_user_gym(user=User.objects.first(), gym=gym)
    original_id, created_at = gym.pk, gym.created_at
    before = snapshot()

    seed(dry_run=True, update_existing=True)
    assert snapshot() == before

    seed(update_existing=True)
    gym.refresh_from_db()
    member.refresh_from_db()
    assert (gym.pk, gym.created_at, member.gym_id) == (original_id, created_at, original_id)
    assert gym.name == "Gym A01" and gym.is_active
    assert gym.postal_code == "99999"  # the source cell is blank


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ("code,One,Street,,missing-chain,true\n", "does not match an existing chain"),
        ("code,,Street,,chain-a,true\n", "name"),
        ("code,One,Street,,chain-a,true\ncode,Two,Street,,chain-a,true\n", "Line"),
    ],
)
def test_invalid_catalogue_rolls_back_the_entire_seed(tmp_path, rows, message):
    Country.objects.create(iso_code="FR", name="Existing country")
    before = snapshot()
    gyms = tmp_path / "gyms.csv"
    gyms.write_text("slug,name,address,postal_code,chain_slug,is_active\n" + rows)

    with pytest.raises(CommandError, match=message):
        seed(gyms=str(gyms))

    assert snapshot() == before


def test_missing_csv_is_a_command_error_and_leaves_no_partial_seed(tmp_path):
    before = snapshot()
    with pytest.raises(CommandError):
        seed(chains=str(tmp_path / "missing.csv"))
    assert snapshot() == before


def test_seed_rejects_nonlocal_settings_before_writing(settings):
    settings.SETTINGS_MODULE = "config.settings.production"
    before = snapshot()
    with pytest.raises(CommandError, match="requires config.settings.local"):
        seed()
    assert snapshot() == before


def test_seed_never_promotes_an_existing_admin_email():
    User.objects.create_user(email="admin@example.com", password="ExistingPassword123!")
    before = snapshot()
    with pytest.raises(CommandError, match="not an active superuser"):
        seed()
    assert snapshot() == before


def test_old_seed_commands_are_replaced_by_init_seed():
    commands = get_commands()
    assert commands["init_seed"] == "common"
    assert "seed_sandbox" not in commands
    assert "initial_seed" not in commands


def test_standalone_import_requires_a_csv():
    with pytest.raises(CommandError, match="Provide --chains and/or --gyms"):
        call_command("import_gyms")


def test_standalone_import_loads_the_catalogue_without_creating_accounts():
    call_command(
        "import_gyms",
        chains=str(CATALOGUE_DIRECTORY / "gym_chains.csv"),
        gyms=str(CATALOGUE_DIRECTORY / "gyms.csv"),
        stdout=io.StringIO(),
    )
    assert Gym.objects.count() == 44
    assert not User.objects.exists()


def test_standalone_import_rejects_duplicate_chains_atomically(tmp_path):
    chains = tmp_path / "chains.csv"
    chains.write_text(
        "slug,name,website_url,is_active\nchain-a,Chain A,,true\nchain-a,Other,,true\n"
    )
    with pytest.raises(CommandError, match="repeated slug"):
        call_command("import_gyms", chains=str(chains))
    assert not GymChain.objects.exists()
