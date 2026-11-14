import hashlib
import io
import uuid
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.db.models.query import QuerySet
from django.utils import timezone

from apps.accounts.models import User
from apps.gyms import csv_import
from apps.gyms.csv_import import (
    MAX_FILE_BYTES,
    MAX_ROWS,
    GymCsvRowsInvalid,
    import_gym_csv,
    validate_gym_csv,
)
from apps.gyms.models import Gym, GymChain, GymMembership
from apps.location.models import City, Country
from common.serializers import CONFLICT_MESSAGE

from .csv_helpers import (
    GYM_IMPORT_INSERT,
    GYM_INSERT,
    GYM_UPDATE,
    HEADER,
    SAMPLE,
    csv_bytes,
    database_guard,
    database_snapshot,
    read_only_database,
    row,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def city():
    return City.objects.create(
        country=Country.objects.create(name="Spain", iso_code="ES"), name="Test City 1"
    )


@pytest.fixture
def chains():
    """The chains the sandbox seed prepares."""
    return {
        letter: GymChain.objects.create(name=f"Chain {letter}") for letter in ("A", "B", "C", "D")
    }


def validate(content: bytes, city, **limits):
    return validate_gym_csv(io.BytesIO(content), city=city, **limits)


# The sample file: external code -> chain letter (None: independent), warned, active.
SAMPLE_EXPECTED = {
    "VAL-A-01": ("A", False, True),
    "VAL-A-02": ("A", False, True),  # chain a
    "VAL-A-03": ("A", False, True),  # CHAIN A
    "VAL-A-04": ("A", False, True),  # surrounding spaces
    "VAL-A-05": (None, False, True),  # empty
    "VAL-B-01": (None, True, True),  # Chain Z
    "VAL-B-02": (None, True, True),  # Unknown Fitness
    "VAL-B-03": ("B", False, True),
    "VAL-B-04": ("B", False, True),  # cHaIn B
    "VAL-B-05": (None, False, True),  # spaces only
    "VAL-B-06": (None, False, True),
    "VAL-B-07": (None, True, True),  # Cháin B: an accent is not letter case
    "VAL-B-08": (None, True, True),  # Chain-B
    "VAL-B-09": (None, True, True),  # "Chain B, Express"
    "VAL-B-10": (None, True, True),  # Chain "B"
    "VAL-B-11": (None, True, True),  # Chain B & Co.
    "VAL-B-12": (None, True, True),  # Chain B<newline>Annex
    **{f"VAL-B-{n}": ("B", False, True) for n in (13, 14, 15, 16, 17)},
    "VAL-B-18": ("B", False, False),
    "VAL-C-01": ("C", False, True),
    "VAL-C-02": ("C", False, True),
    "VAL-C-03": ("C", False, True),
    "VAL-C-04": ("C", False, True),  # surrounding tabs
    "VAL-C-05": (None, False, True),
    "VAL-C-06": (None, True, True),  # inner double space
    "VAL-C-07": (None, True, True),  # emoji
    "VAL-C-08": (None, True, False),  # Chain Ω
    "VAL-C-09": (None, False, False),
    "VAL-D-01": ("D", False, True),
    "VAL-D-02": ("D", False, True),
    "VAL-D-03": ("D", False, True),
    "VAL-D-04": (None, True, True),  # Missing Chain
    "VAL-D-05": (None, True, True),  # Chain Ñ
    "VAL-D-06": (None, True, True),  # Chain/D
    "VAL-D-07": (None, False, True),  # a tab only
    "VAL-D-08": (None, True, True),  # Chain D – North
    **{f"VAL-D-{n:02}": ("D", False, True) for n in range(9, 18)},
    **{f"VAL-A-{n:02}": ("A", False, True) for n in range(6, 10)},
    **{f"VAL-B-{n}": ("B", False, True) for n in range(19, 23)},
    **{f"VAL-C-{n}": ("C", False, True) for n in range(10, 13)},
}


def sample_outcome(result, chains):
    letters = {chain.pk: letter for letter, chain in chains.items()}
    return {
        r.values["external_code"]: (
            letters[r.values["chain"].pk] if r.values["chain"] else None,
            bool(r.warnings),
            r.values["is_active"],
        )
        for r in result.rows
    }


# The sample file


def test_sample_file_rows_are_valid_and_matched_without_guessing(city, chains):
    digest = hashlib.sha256(SAMPLE.read_bytes()).hexdigest()
    before = database_snapshot()

    with read_only_database() as statements, SAMPLE.open("rb") as file:
        result = validate_gym_csv(file, city=city)

    assert len(result.rows) == len(SAMPLE_EXPECTED) == 60
    assert result.invalid_rows == []
    assert sample_outcome(result, chains) == SAMPLE_EXPECTED
    assert len(result.warnings) == 15
    b12 = next(r for r in result.rows if r.values["external_code"] == "VAL-B-12")
    assert b12.line == 18  # the quoted line break makes it span lines 18-19
    assert b12.warnings == [
        "Chain 'Chain B\\nAnnex' does not match an existing chain; the gym will be independent."
    ]
    assert (
        "Line 18: Chain 'Chain B\\nAnnex' does not match an existing chain; the gym will be "
        "independent." in result.warnings
    )
    # Only reads: no gym or chain is created and the sample stays as it is.
    assert any(sql.startswith("SELECT") for sql in statements)
    assert database_snapshot() == before
    assert GymChain.objects.count() == 4
    assert hashlib.sha256(SAMPLE.read_bytes()).hexdigest() == digest


def test_sample_file_gives_the_same_result_with_lf_line_endings(city, chains):
    # Git stores the sample with LF endings; the working copy may have CRLF.
    content = SAMPLE.read_bytes().replace(b"\r\n", b"\n")
    assert b"\r" not in content
    result = validate(content, city)
    assert result.invalid_rows == []
    assert sample_outcome(result, chains) == SAMPLE_EXPECTED


def test_sample_file_without_saved_chains_makes_every_named_chain_a_warning(city):
    with SAMPLE.open("rb") as file:
        result = validate_gym_csv(file, city=city)
    assert result.invalid_rows == []
    assert all(r.values["chain"] is None for r in result.rows)
    assert len(result.warnings) == 54  # every row except the 6 blank chains
    assert not GymChain.objects.exists()


# Chain matching


@pytest.mark.parametrize(
    "value",
    [
        "Chain A",
        "chain a",
        "CHAIN A",
        "cHaIn A",
        "  Chain A  ",
        "\tChain A\t",
        " \t Chain A \t ",
        "\u00a0Chain A\u00a0",  # no-break spaces are whitespace too
    ],
)
def test_chain_matches_ignoring_case_and_surrounding_whitespace(city, chains, value):
    result = validate(csv_bytes(row(chain=f'"{value}"')), city)
    [matched] = result.rows
    assert matched.is_valid and matched.warnings == []
    assert matched.values["chain"] == chains["A"]


def test_chain_matching_lowercases_non_ascii_letters(city):
    chain = GymChain.objects.create(name="Énergie Fitness")
    result = validate(csv_bytes(row(chain="ÉNERGIE FITNESS")), city)
    assert result.rows[0].values["chain"] == chain
    assert result.rows[0].warnings == []


@pytest.mark.parametrize(
    "value",
    [
        "Chain  A",  # inner whitespace is kept
        "Chain-A",
        "ChainA",
        "Chain A.",
        "Cháin A",  # accents are not ignored
        "Chain\u200bA",  # zero-width space is not whitespace
        "Chain A Express",
        "Chain",
        "Chain Z",
        "=Chain A",
        "x" * 200,
    ],
)
def test_similar_names_are_not_guessed(city, chains, value):
    result = validate(csv_bytes(row(chain=f'"{value}"')), city)
    [unmatched] = result.rows
    # Still a valid row: the gym becomes independent, with a warning naming the value.
    assert unmatched.is_valid
    assert unmatched.values["chain"] is None
    assert unmatched.warnings == [
        f"Chain {value!r} does not match an existing chain; the gym will be independent."
    ]


@pytest.mark.parametrize("value", ["", " ", "   ", "\t", " \t "])
def test_blank_chain_is_independent_without_warning(city, chains, value):
    result = validate(csv_bytes(row(chain=value)), city)
    assert result.rows[0].is_valid
    assert result.rows[0].values["chain"] is None
    assert result.rows[0].warnings == []


def test_chain_matching_several_saved_chains_is_not_a_clear_match(city):
    # Unique case-insensitively, but equal once surrounding whitespace is ignored.
    GymChain.objects.create(name="Iron House")
    GymChain.objects.create(name=" iron house")
    result = validate(csv_bytes(row(chain="IRON HOUSE")), city)
    assert result.rows[0].is_valid
    assert result.rows[0].values["chain"] is None
    assert result.rows[0].warnings == [
        "Chain 'IRON HOUSE' matches 2 existing chains; the gym will be independent."
    ]


def test_unmatched_chains_are_never_created(city, chains):
    before = database_snapshot()
    validate(csv_bytes(row("One", chain="New Chain"), row("Two", chain="new chain")), city)
    assert database_snapshot() == before
    assert not GymChain.objects.filter(name__iexact="new chain").exists()


# CSV quoting and format


def test_quoted_values_keep_commas_quotes_and_line_breaks(city, chains):
    content = csv_bytes(
        'X1,"Gym, The ""Best""","Main St, 1\r\nFloor 2",,"Chain A",true',
        "X2,Plain Gym,,,Chain A,true",
    )
    result = validate(content, city)
    first, second = result.rows
    assert first.values["name"] == 'Gym, The "Best"'
    assert first.values["address"] == "Main St, 1\r\nFloor 2"
    assert first.values["chain"] == chains["A"]
    assert (first.line, second.line) == (2, 4)  # the first record spans lines 2 and 3


def test_quote_inside_an_unquoted_value_is_literal(city, chains):
    result = validate(csv_bytes('X1,Joe"s Gym,,,Chain A,true'), city)
    assert result.rows[0].values["name"] == 'Joe"s Gym'


@pytest.mark.parametrize("newline", ["\r\n", "\n", "\r"])
def test_line_endings_and_byte_order_mark_are_accepted(city, chains, newline):
    content = b"\xef\xbb\xbf" + csv_bytes(row("One", chain="Chain A"), row("Two"), newline=newline)
    result = validate(content, city)
    assert [(r.line, r.values["name"], r.is_valid) for r in result.rows] == [
        (2, "One", True),
        (3, "Two", True),
    ]


def test_header_columns_may_be_reordered_padded_or_capitalised(city, chains):
    header = " Name ,CHAIN,is_active,address,postal_code,external_code"
    result = validate(csv_bytes("Gym One,chain b,false,1 Street,28001,X1", header=header), city)
    [parsed] = result.rows
    assert parsed.is_valid
    assert parsed.values == {
        "name": "Gym One",
        "address": "1 Street",
        "postal_code": "28001",
        "external_code": "X1",
        "is_active": False,
        "chain": chains["B"],
    }


def test_blank_lines_are_skipped_and_line_numbers_stay_exact(city):
    result = validate(csv_bytes("", row("One"), "", "", row("Two")), city)
    assert [(r.line, r.values["name"]) for r in result.rows] == [(3, "One"), (6, "Two")]


@pytest.mark.parametrize("line", ['X1,"Unterminated,,,,true', 'X1,"Closed"after,,,,true'])
def test_malformed_quoting_rejects_the_file(city, line):
    # The parser cannot tell where the next record starts, so no row can be trusted.
    with pytest.raises(ValidationError) as error:
        validate(csv_bytes(row("Fine"), line), city)
    [message] = error.value.message_dict["file"]
    assert message.startswith("Line 3: the CSV is malformed")


# Invalid rows


@pytest.mark.parametrize(
    ("line", "field"),
    [
        (row(""), "name"),
        (row("   "), "name"),
        (row("x" * 121), "name"),
        (row(address="x" * 201), "address"),
        (row(postal_code="9" * 21), "postal_code"),
        (row(external_code="x" * 81), "external_code"),
        (row(is_active="yes"), "is_active"),
        (row(is_active="ture"), "is_active"),
        (row("Gym\x00One"), "name"),
        (row("Gym", chain="Chain A") + ",extra", "__all__"),
        ("X1,Gym,,,", "__all__"),
    ],
)
def test_invalid_rows_are_reported_on_their_field(city, chains, line, field):
    result = validate(csv_bytes(row("Valid Before"), line, row("Valid After")), city)
    before, invalid, after = result.rows
    assert before.is_valid and after.is_valid
    assert not invalid.is_valid
    assert invalid.line == 3
    assert list(invalid.errors) == [field]


def test_row_may_be_invalid_and_warned_at_the_same_time(city, chains):
    result = validate(csv_bytes(row("", chain="Unknown")), city)
    [parsed] = result.rows
    assert "name" in parsed.errors
    assert parsed.warnings


@pytest.mark.parametrize(
    ("value", "expected"),
    [("true", True), ("TRUE", True), (" True ", True), ("1", True), ("", True)]
    + [("false", False), ("False", False), ("0", False)],
)
def test_is_active_values(city, value, expected):
    result = validate(csv_bytes(row(is_active=value)), city)
    assert result.rows[0].is_valid
    assert result.rows[0].values["is_active"] is expected


def test_values_are_stripped_like_the_admin_and_api(city):
    result = validate(csv_bytes(row("  Gym One\t", address=" 1 Street ", postal_code=" 1 ")), city)
    assert result.rows[0].values["name"] == "Gym One"
    assert result.rows[0].values["address"] == "1 Street"
    assert result.rows[0].values["postal_code"] == "1"


def test_conflicts_with_saved_gyms_follow_the_model_constraints(city):
    Gym.objects.create(city=city, name="Café Gym", address="1 Test Street", external_code="X1")
    other_city = City.objects.create(country=city.country, name="Other Town")
    lines = [
        row("CAFÉ GYM", address="1 TEST STREET"),  # no code: same name and address, any case
        row("Café Gym", address="1 Test Street", external_code="X2"),  # another code
        row("Café Gym", address="2 Other Street"),  # a different address is fine
        row("Another", external_code="x1"),  # external codes are case-sensitive: a new gym
    ]
    result = validate(csv_bytes(*lines), city)
    # Reported with the model's own messages, exactly as the admin and the API report them.
    location = "Constraint “gym_city_location_unique” is violated."
    assert [r.errors for r in result.rows] == [
        {"__all__": [location]},
        {"__all__": [location]},
        {},
        {},
    ]
    assert [r.action for r in result.rows] == ["error", "error", "create", "create"]
    saved = Gym.objects.get(external_code="X1")
    assert [[(c.gym, c.reasons, c.differences) for c in r.conflicts] for r in result.rows] == [
        [(saved, ["name_address"], ["name", "address", "external_code"])],
        [(saved, ["name_address"], ["external_code"])],  # a code never adopts another gym
        [],
        [],
    ]
    # The same rows are all valid for a city without that gym.
    assert validate(csv_bytes(*lines[1:]), other_city).invalid_rows == []


def test_conflicts_list_every_saved_gym_and_reason(city):
    both = Gym.objects.create(city=city, name="Gym", address="1 Street", external_code="X1")
    inactive = Gym.objects.create(city=city, name="Old", external_code="X2", is_active=False)
    location = Gym.objects.create(city=city, name="Twin", address="2 Street")
    lines = [
        row("GYM", address="1 street", external_code="X1"),  # its own gym: an update
        row("Twin", address="2 Street", external_code="X2"),  # would take another gym's place
        row("twin", address="2 street"),
        row("New", external_code="X3"),
    ]
    result = validate(csv_bytes(*lines), city)
    assert [r.action for r in result.rows] == ["update", "error", "error", "create"]
    assert result.rows[0].update_of_gym == both
    assert [[(c.gym, c.reasons, c.differences) for c in r.conflicts] for r in result.rows] == [
        [],
        [(location, ["name_address"], ["external_code"])],  # not the inactive gym it updates
        [(location, ["name_address"], ["name", "address"])],
        [],
    ]
    assert inactive.pk not in {c.gym.pk for r in result.rows for c in r.conflicts}
    assert result.summary == {
        "total_rows": 4,
        "to_create": 1,
        "to_update": 1,
        "duplicates": 0,
        "invalid": 2,
        "chained": 0,
        "independent": 2,
        "rows_with_warnings": 0,
        "rows_with_conflicts": 2,
    }


def test_conflicts_come_only_from_the_model_constraints(city):
    saved = Gym.objects.create(city=city, name="Gym", external_code="X1")
    result = validate(
        csv_bytes(
            row("Gym", postal_code="9" * 21),  # a field error does not hide the clash
            row("x" * 121, external_code="X1"),  # the gym it would update is not a clash
            row("A", external_code="D"),
            row("a"),  # clashes within the file are errors, not saved conflicts
        ),
        city,
    )
    assert [[(c.gym, c.reasons) for c in r.conflicts] for r in result.rows] == [
        [(saved, ["name_address"])],
        [],
        [],
        [],
    ]
    assert [sorted(r.errors) for r in result.rows] == [
        ["__all__", "postal_code"],
        ["name"],
        [],
        ["__all__"],
    ]


# Duplicates


def test_row_identical_to_a_saved_gym_is_a_duplicate(city, chains):
    saved = Gym.objects.create(
        city=city,
        chain=chains["A"],
        name="Gym One",
        address="1 Street",
        postal_code="28001",
        external_code="X1",
        is_active=False,
    )
    independent = Gym.objects.create(city=city, name="Corner Gym")
    lines = [
        # Chain and is_active compare after matching and parsing, as they would be saved.
        row(
            "Gym One",
            chain=" chain a ",
            address="1 Street",
            postal_code="28001",
            external_code="X1",
            is_active="FALSE",
        ),
        row("Corner Gym", chain="Unknown Chain"),  # unknown chain: independent, like the saved
    ]
    result = validate(csv_bytes(*lines), city)
    assert [(r.action, r.duplicate_of_gym, r.errors, r.conflicts) for r in result.rows] == [
        ("duplicate", saved, {}, []),
        ("duplicate", independent, {}, []),
    ]
    assert result.rows[1].warnings  # the warning is still shown
    assert result.summary["duplicates"] == 2 and result.summary["to_create"] == 0


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"name": "GYM ONE"}, ["name"]),
        ({"address": "1 street"}, ["address"]),
        ({"postal_code": "28002"}, ["postal_code"]),
        ({"is_active": "false"}, ["is_active"]),
        ({"chain": "Chain B"}, ["chain"]),
        ({"chain": ""}, ["chain"]),
    ],
)
def test_any_different_value_makes_an_update(city, chains, changes, expected):
    saved = Gym.objects.create(
        city=city,
        chain=chains["A"],
        name="Gym One",
        address="1 Street",
        postal_code="28001",
        external_code="X1",
    )
    values = {
        "name": "Gym One",
        "chain": "Chain A",
        "address": "1 Street",
        "postal_code": "28001",
        "external_code": "X1",
    } | changes
    name = values.pop("name")
    [parsed] = validate(csv_bytes(row(name, **values)), city).rows
    assert (parsed.action, parsed.update_of_gym, parsed.changes) == ("update", saved, expected)
    assert parsed.duplicate_of_gym is None and parsed.conflicts == []


def test_same_gym_without_its_external_code_is_a_conflict(city):
    saved = Gym.objects.create(city=city, name="Gym One", external_code="X1")
    [parsed] = validate(csv_bytes(row("Gym One")), city).rows
    assert parsed.action == "error"
    assert [(c.gym, c.differences) for c in parsed.conflicts] == [(saved, ["external_code"])]


def test_update_taking_another_gyms_name_and_address_is_an_error(city):
    first = Gym.objects.create(city=city, name="Gym One", address="1 Street")
    other = Gym.objects.create(city=city, name="Other", external_code="X1")
    [parsed] = validate(
        csv_bytes(row("Gym One", address="1 Street", external_code="X1")), city
    ).rows
    assert parsed.action == "error"
    assert parsed.errors == {"__all__": ["Constraint “gym_city_location_unique” is violated."]}
    assert [c.gym for c in parsed.conflicts] == [first]
    assert parsed.update_of_gym is None and other.pk not in {c.gym.pk for c in parsed.conflicts}


def test_rows_repeated_within_the_file(city):
    result = validate(
        csv_bytes(
            row("Gym One", address="1 Street", external_code="X1"),
            row("GYM ONE", address="1 STREET", external_code="X2"),
            row("Gym Two", external_code="X1"),
            row("Gym One", address="1 Street", external_code="X1"),  # an identical repeat
            row("Gym Three"),
            row("Gym Four"),  # blank external codes never conflict
            row("Gym Five", external_code="x1"),  # external codes are case-sensitive
            row("Gym Three"),
        ),
        city,
    )
    assert [(r.action, r.duplicate_of_line, r.errors) for r in result.rows] == [
        ("create", None, {}),
        ("error", None, {"__all__": ["Same name and address as line 2, with different values."]}),
        ("error", None, {"__all__": ["Same external code as line 2, with different values."]}),
        ("duplicate", 2, {}),
        ("create", None, {}),
        ("create", None, {}),
        ("create", None, {}),
        ("duplicate", 6, {}),
    ]


def test_an_invalid_row_does_not_claim_its_values(city):
    result = validate(
        csv_bytes(row("x" * 121, external_code="X1"), row("Gym", external_code="X1")), city
    )
    assert [r.action for r in result.rows] == ["error", "create"]


@pytest.mark.parametrize("rows", [5, 200])
def test_validation_queries_do_not_grow_with_the_rows(city, chains, rows):
    Gym.objects.create(city=city, name="Gym 1", external_code="X1")
    content = csv_bytes(
        *[row(f"Gym {n}", chain="Chain A", external_code=f"X{n}") for n in range(rows)]
    )
    with read_only_database() as statements:
        result = validate(content, city)
    assert result.rows[1].action == "update"  # the saved gym is still found
    # The city, the chains and the city's saved gyms, whatever the number of rows.
    assert len(statements) == 3


def test_conflict_checks_mirror_the_model_constraints():
    """The import checks Gym's unique constraints in memory; review it if these change."""
    assert [c.deconstruct() for c in Gym._meta.constraints] == [
        (
            "django.db.models.UniqueConstraint",
            (F("city"), Lower("name"), Lower("address")),
            {"name": "gym_city_location_unique"},
        ),
        (
            "django.db.models.UniqueConstraint",
            (),
            {
                "fields": ("city", "external_code"),
                "condition": ~Q(external_code=""),
                "name": "gym_city_external_unique",
            },
        ),
    ]


SAVED_FOR_COMPARISON = [
    {"name": "Énergie Gym", "address": "Calle Mayor 1", "external_code": "E1"},
    {"name": "STRASSE GYM", "address": "", "external_code": ""},
    {"name": "Blank Code", "address": "2 Street", "external_code": ""},
    {"name": "Closed", "address": "", "external_code": "C1", "is_active": False},
    # Invalid saved values exercise constraint checks that skip failed fields.
    {"name": "", "address": "Nameless", "external_code": ""},
    {"name": "Long Code", "address": "", "external_code": "L" * 81},
]
CANDIDATES = [
    {"name": "énergie gym", "address": "CALLE MAYOR 1"},
    {"name": "Énergie Gym", "address": "Calle Mayor 2"},
    {"name": "Énergie  Gym", "address": "Calle Mayor 1"},
    {"name": "Energie Gym", "address": "Calle Mayor 1"},  # accents are not ignored
    {"name": "Other", "external_code": "E1"},
    {"name": "Other", "external_code": "e1"},
    {"name": "straße gym"},  # lower() differs from casefold(): not the same
    {"name": "strasse gym"},
    {"name": "Blank Code", "address": "2 STREET", "external_code": "Z"},
    {"name": "New", "external_code": ""},
    {"name": "New", "external_code": "C1"},  # inactive gyms still count
    {"name": "x" * 121, "external_code": "E1"},  # a field error skips only its constraint
    {"name": "Closed", "postal_code": "9" * 21},
    {"name": "Other", "external_code": "E" * 81},
    {"name": "", "address": "nameless"},
    {"name": "Another", "external_code": "L" * 81},
]


@pytest.mark.parametrize("candidate", CANDIDATES, ids=lambda c: f"{c['name'][:12]!r}")
def test_validation_matches_djangos_own_on_the_gym_to_save(city, candidate):
    other_city = City.objects.create(country=city.country, name="Elsewhere")
    for values in SAVED_FOR_COMPARISON:
        Gym.objects.create(city=city, **values)
    Gym.objects.create(city=other_city, name="Other", external_code="O1")
    values = {"address": "", "postal_code": "", "external_code": ""} | candidate
    # What the import would save: the gym with the row's external code, changed, or a new gym.
    code = values["external_code"]
    instance = (code and Gym.objects.filter(city=city, external_code=code).first()) or Gym(
        city=city
    )
    for name, value in values.items():
        setattr(instance, name, value)
    try:
        instance.full_clean()
        expected = {}
    except ValidationError as exc:
        expected = exc.message_dict

    [parsed] = validate(csv_bytes(row(**values)), city).rows

    assert parsed.errors == expected
    assert bool(parsed.conflicts) == ("__all__" in expected)


# Import


def import_(content: bytes, city, **limits):
    return import_gym_csv(io.BytesIO(content), city=city, **limits)


def saved_sample(city, chains):
    letters = {chain.pk: letter for letter, chain in chains.items()}
    return {
        gym.external_code: (letters.get(gym.chain_id), gym.is_active)
        for gym in Gym.objects.filter(city=city)
    }


NOT_WRITES = ("SELECT", "SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")


def test_import_saves_the_sample_and_the_same_file_again_saves_nothing(city, chains):
    digest = hashlib.sha256(SAMPLE.read_bytes()).hexdigest()
    with database_guard(GYM_INSERT, GYM_IMPORT_INSERT) as statements, SAMPLE.open("rb") as file:
        first = import_gym_csv(file, city=city)

    assert len(first.created) == 60
    assert saved_sample(city, chains) == {
        code: (letter, active) for code, (letter, _, active) in SAMPLE_EXPECTED.items()
    }
    b12 = Gym.objects.get(external_code="VAL-B-12")
    assert (b12.name, b12.address, b12.postal_code, b12.chain) == (
        "Gym B12",
        "Test Street B12, 1",
        "",
        None,  # "Chain B<newline>Annex" matches no chain: saved as an independent gym
    )
    assert b12.created_at and b12.updated_at
    assert GymChain.objects.count() == 4  # unknown chains are never created
    writes = [sql for sql in statements if not sql.startswith(NOT_WRITES)]
    assert any(sql.startswith(GYM_INSERT) for sql in writes)
    assert sum(sql.startswith(GYM_IMPORT_INSERT) for sql in writes) == 1  # its history
    assert all(sql.startswith((GYM_INSERT, GYM_IMPORT_INSERT)) for sql in writes)

    before = database_snapshot()
    with database_guard(GYM_IMPORT_INSERT), SAMPLE.open("rb") as file:
        second = import_gym_csv(file, city=city)
    assert second.created == []
    assert second.result.summary["duplicates"] == 60
    assert {row.duplicate_of_gym.external_code for row in second.result.rows} == set(
        SAMPLE_EXPECTED
    )
    assert database_snapshot() == before
    assert hashlib.sha256(SAMPLE.read_bytes()).hexdigest() == digest


def test_same_data_with_other_line_endings_is_still_a_duplicate(city, chains):
    import_(SAMPLE.read_bytes(), city)
    again = import_(SAMPLE.read_bytes().replace(b"\r\n", b"\n"), city)
    assert again.created == [] and again.result.summary["duplicates"] == 60


def test_overlapping_file_creates_only_the_new_rows(city):
    import_(csv_bytes(row("One", external_code="X1"), row("Two", external_code="X2")), city)
    result = import_(
        csv_bytes(
            row("One", external_code="X1"),
            row("Two", external_code="X2"),
            row("Three", external_code="X3"),
        ),
        city,
    )
    assert [gym.name for gym in result.created] == ["Three"]
    assert Gym.objects.filter(city=city).count() == 3


def test_rows_repeated_within_the_file_are_saved_once(city):
    result = import_(csv_bytes(row("One"), row("Two"), row("One")), city)
    assert sorted(gym.name for gym in result.created) == ["One", "Two"]
    assert Gym.objects.count() == 2


def test_any_invalid_row_rejects_the_whole_import(city, chains):
    Gym.objects.create(city=city, name="Saved", external_code="X9")
    before = database_snapshot()
    with database_guard(GYM_IMPORT_INSERT), pytest.raises(GymCsvRowsInvalid) as error:
        import_(
            csv_bytes(
                row("Fine", chain="Chain A"),
                row("x" * 121),
                row("Saved"),  # the saved gym, without its code
                row("Unknown chain is fine", chain="Chain Z"),
            ),
            city,
        )
    assert [r.line for r in error.value.result.invalid_rows] == [3, 4]
    assert database_snapshot() == before


def test_file_and_city_problems_save_nothing(city):
    with pytest.raises(ValidationError) as error:
        import_(csv_bytes(row(), header="name"), city)
    assert "file" in error.value.message_dict
    with pytest.raises(ValidationError) as error:
        import_(csv_bytes(row()), uuid.uuid4())
    assert error.value.message_dict == {"city": ["Choose an existing city."]}
    assert not Gym.objects.exists()


@pytest.fixture
def between_passes(monkeypatch):
    """Simulate a concurrent change between validations and capture transaction depth."""
    original = csv_import._validate_records
    state = {"change": None, "depths": []}

    def validate_records(*args, **kwargs):
        state["depths"].append(len(connection.atomic_blocks))
        result = original(*args, **kwargs)
        if len(state["depths"]) == 1 and state["change"]:
            state["change"]()
        return result

    monkeypatch.setattr(csv_import, "_validate_records", validate_records)
    return state


def test_recheck_runs_inside_the_write_transaction(city, between_passes):
    import_(csv_bytes(row("One")), city)
    first, second = between_passes["depths"]
    assert second == first + 1


def test_invalid_file_never_opens_the_write_transaction(city, between_passes):
    with pytest.raises(GymCsvRowsInvalid):
        import_(csv_bytes(row("")), city)
    assert len(between_passes["depths"]) == 1


def test_recheck_finds_a_conflicting_gym_saved_in_between(city, between_passes):
    between_passes["change"] = lambda: Gym.objects.create(city=city, name="Two", address="")
    with pytest.raises(GymCsvRowsInvalid) as error:
        import_(csv_bytes(row("One", external_code="X1"), row("Two", external_code="X2")), city)
    [invalid] = error.value.result.invalid_rows
    assert (invalid.line, invalid.conflicts[0].gym.name) == (3, "Two")
    assert list(Gym.objects.values_list("name", flat=True)) == ["Two"]


def test_recheck_recognises_an_identical_gym_saved_in_between(city, between_passes):
    between_passes["change"] = lambda: Gym.objects.create(city=city, name="Two")
    result = import_(csv_bytes(row("One"), row("Two")), city)
    assert [gym.name for gym in result.created] == ["One"]
    assert [r.action for r in result.result.rows] == ["create", "duplicate"]
    assert Gym.objects.count() == 2


def test_recheck_matches_a_chain_created_in_between(city, between_passes):
    between_passes["change"] = lambda: GymChain.objects.create(name="Chain Z")
    result = import_(csv_bytes(row("One", chain="chain z")), city)
    assert result.created[0].chain.name == "Chain Z"
    assert result.result.rows[0].warnings == []


def test_recheck_makes_gyms_independent_when_their_chain_was_renamed(city, chains, between_passes):
    between_passes["change"] = lambda: GymChain.objects.filter(name="Chain A").update(name="A+")
    result = import_(csv_bytes(row("One", chain="Chain A")), city)
    assert Gym.objects.get().chain is None
    assert result.result.rows[0].warnings == [
        "Chain 'Chain A' does not match an existing chain; the gym will be independent."
    ]


def test_recheck_requires_the_city_to_still_exist(city, between_passes):
    between_passes["change"] = lambda: City.objects.filter(pk=city.pk).delete()
    with pytest.raises(ValidationError) as error:
        import_(csv_bytes(row("One")), city)
    assert error.value.message_dict == {"city": ["Choose an existing city."]}
    assert not Gym.objects.exists()


def test_database_constraints_are_the_last_safety_net(city, between_passes):
    # Database constraints roll back conflicts missed by validation.
    between_passes["change"] = lambda: Gym.objects.create(city=city, name="Two")
    missed = patch.object(csv_import._SavedGyms, "conflicts", return_value=([], []))
    with missed, pytest.raises(ValidationError) as error:
        import_(csv_bytes(row("One", external_code="X1"), row("Two", external_code="X2")), city)
    assert error.value.message_dict == {"__all__": [CONFLICT_MESSAGE]}
    assert list(Gym.objects.values_list("name", flat=True)) == ["Two"]


# Updates


def gym_state(gym):
    gym.refresh_from_db()
    return {
        "id": gym.pk,
        "created_at": gym.created_at,
        "updated_at": gym.updated_at,
        **{name: getattr(gym, name) for name in ("name", "address", "postal_code")},
        "external_code": gym.external_code,
        "is_active": gym.is_active,
        "chain": gym.chain_id,
    }


@pytest.fixture
def member():
    return User.objects.create_user(
        "member@example.com", "TestPassword123!", email_verified_at=timezone.now()
    )


def test_mixed_import_creates_updates_and_skips(city, chains, member):
    updated = Gym.objects.create(
        city=city,
        chain=chains["A"],
        name="Gym One",
        address="1 Street",
        postal_code="28001",
        external_code="X1",
    )
    membership = GymMembership.objects.create(user=member, gym=updated, access_type="DAY_PASS")
    same_by_code = Gym.objects.create(city=city, name="Gym Two", external_code="X2")
    same_without_code = Gym.objects.create(city=city, name="Corner Gym")
    before = {gym.pk: gym_state(gym) for gym in (updated, same_by_code, same_without_code)}
    content = csv_bytes(
        # Blank address and postal code clear them; an unknown chain leaves it independent.
        row("Gym One Renamed", chain="Nobody", external_code="X1"),
        row("Gym Two", external_code="X2"),
        row("Corner Gym"),
        row("New Chained", chain="chain b", external_code="X3"),
        row("New Independent"),
    )

    with database_guard(GYM_INSERT, GYM_UPDATE, GYM_IMPORT_INSERT) as statements:
        result = import_(content, city)

    assert [r.action for r in result.result.rows] == [
        "update",
        "duplicate",
        "duplicate",
        "create",
        "create",
    ]
    assert result.applied == 3 and len(result.created) == 2 and len(result.updated) == 1
    assert result.result.rows[0].changes == ["name", "address", "postal_code", "chain"]
    after = gym_state(updated)
    assert after | {"updated_at": None} == before[updated.pk] | {
        "updated_at": None,
        "name": "Gym One Renamed",
        "address": "",
        "postal_code": "",
        "chain": None,
    }
    assert after["updated_at"] > before[updated.pk]["updated_at"]
    # Same row, same gym, same membership.
    membership.refresh_from_db()
    assert (membership.gym_id, membership.access_type) == (updated.pk, "DAY_PASS")
    # Untouched gyms are not even rewritten.
    assert gym_state(same_by_code) == before[same_by_code.pk]
    assert gym_state(same_without_code) == before[same_without_code.pk]
    new = Gym.objects.get(external_code="X3")
    assert (new.chain, new.is_active) == (chains["B"], True)
    assert GymChain.objects.count() == 4
    writes = [sql for sql in statements if not sql.startswith(NOT_WRITES)]
    allowed = (GYM_INSERT, GYM_UPDATE, GYM_IMPORT_INSERT)
    assert [sql for sql in writes if not sql.startswith(allowed)] == []
    assert any(sql.startswith(GYM_INSERT) for sql in writes)
    assert any(sql.startswith(GYM_UPDATE) for sql in writes)


def test_repeated_and_edited_uploads_apply_only_what_changed(city, chains):
    lines = [row(f"Gym {n}", chain="Chain A", external_code=f"X{n}") for n in range(3)]
    assert import_(csv_bytes(*lines), city).applied == 3
    before = database_snapshot()

    with database_guard(GYM_IMPORT_INSERT):
        again = import_(csv_bytes(*lines), city)
    assert again.applied == 0
    assert {r.action for r in again.result.rows} == {"duplicate"}
    assert database_snapshot() == before

    lines[1] = row("Gym 1", chain="Chain B", external_code="X1")
    edited = import_(csv_bytes(*lines), city)
    assert (edited.applied, [g.external_code for g in edited.updated]) == (1, ["X1"])
    rewritten = set(database_snapshot()[Gym]) - set(before[Gym])
    assert {pk for pk, _ in rewritten} == {Gym.objects.get(external_code="X1").pk}
    assert import_(csv_bytes(*lines), city).applied == 0


@pytest.mark.parametrize(
    ("saved_active", "value", "action", "result"),
    [
        (False, "", "duplicate", False),  # blank keeps the saved status
        (True, "", "duplicate", True),
        (False, "true", "update", True),
        (True, "false", "update", False),
    ],
)
def test_blank_is_active_never_changes_a_saved_gym(city, saved_active, value, action, result):
    saved = Gym.objects.create(city=city, name="Gym", external_code="X1", is_active=saved_active)
    imported = import_(csv_bytes(row("Gym", external_code="X1", is_active=value)), city)
    assert imported.result.rows[0].action == action
    saved.refresh_from_db()
    assert saved.is_active is result


@pytest.mark.parametrize(
    ("value", "warned"), [("Nobody", True), ("", False), (" \t ", False), ("Chain-A", True)]
)
def test_blank_or_unknown_chain_makes_an_updated_gym_independent(city, chains, value, warned):
    saved = Gym.objects.create(city=city, chain=chains["A"], name="Gym", external_code="X1")
    imported = import_(csv_bytes(row("Gym", chain=f'"{value}"', external_code="X1")), city)
    assert bool(imported.result.rows[0].warnings) is warned
    saved.refresh_from_db()
    assert saved.chain is None
    assert GymChain.objects.count() == 4


def test_update_can_change_only_the_letter_case(city):
    saved = Gym.objects.create(city=city, name="gym one", address="1 street", external_code="X1")
    imported = import_(csv_bytes(row("Gym One", address="1 Street", external_code="X1")), city)
    assert imported.result.rows[0].changes == ["name", "address"]
    saved.refresh_from_db()
    assert (saved.name, saved.address) == ("Gym One", "1 Street")


def test_rows_for_the_same_saved_gym_must_agree(city):
    saved = Gym.objects.create(city=city, name="Gym", external_code="X1")
    corner = Gym.objects.create(city=city, name="Corner")
    result = validate(
        csv_bytes(
            row("Renamed", external_code="X1"),
            row("Renamed", external_code="X1"),  # the same update again: applied once
            row("Other name", external_code="X1"),
            row("Gym"),  # without its code, the row cannot refer to the saved gym
            row("Corner"),
            row("Corner"),
        ),
        city,
    )
    assert [(r.action, r.duplicate_of_line, r.errors) for r in result.rows] == [
        ("update", None, {}),
        ("duplicate", 2, {}),
        ("error", None, {"__all__": ["Same external code as line 2, with different values."]}),
        ("error", None, {"__all__": ["Constraint “gym_city_location_unique” is violated."]}),
        ("duplicate", None, {}),
        ("duplicate", 6, {}),
    ]
    assert result.rows[0].update_of_gym == saved
    assert result.rows[4].duplicate_of_gym == corner


def test_places_are_checked_against_the_saved_gyms_as_they_are(city):
    Gym.objects.create(city=city, name="Gym A", external_code="A")
    Gym.objects.create(city=city, name="Gym B", external_code="B")
    # Renaming A frees its name, but a new gym cannot take it in the same file...
    freed = validate(csv_bytes(row("Gym A2", external_code="A"), row("Gym A")), city)
    assert [r.action for r in freed.rows] == ["update", "error"]
    # ...and two gyms cannot swap names: the first statement would break the constraint.
    swap = validate(
        csv_bytes(row("Gym B", external_code="A"), row("Gym A", external_code="B")), city
    )
    assert [r.action for r in swap.rows] == ["error", "error"]
    # Two rows cannot move different gyms to the same place either.
    clash = validate(
        csv_bytes(row("Gym C", external_code="A"), row("GYM C", external_code="B")), city
    )
    assert [r.action for r in clash.rows] == ["update", "error"]
    assert clash.rows[1].errors == {
        "__all__": ["Same name and address as line 2, with different values."]
    }


def test_update_with_invalid_values_is_an_error(city):
    saved = Gym.objects.create(city=city, name="Gym", external_code="X1")
    [parsed] = validate(csv_bytes(row("", external_code="X1")), city).rows
    assert parsed.action == "error" and list(parsed.errors) == ["name"]
    assert parsed.update_of_gym is None
    saved.refresh_from_db()
    assert saved.name == "Gym"


def test_recheck_uses_the_gym_as_saved_at_commit_time(city, between_passes):
    saved = Gym.objects.create(city=city, name="Gym", postal_code="1", external_code="X1")
    # Someone else sets the new name first: only the postal code is still to change.
    between_passes["change"] = lambda: Gym.objects.filter(pk=saved.pk).update(name="Renamed")
    result = import_(csv_bytes(row("Renamed", postal_code="2", external_code="X1")), city)
    assert result.result.rows[0].changes == ["postal_code"]
    saved.refresh_from_db()
    assert (saved.name, saved.postal_code) == ("Renamed", "2")


def test_recheck_creates_a_gym_deleted_in_between(city, between_passes):
    saved = Gym.objects.create(city=city, name="Gym", external_code="X1")
    between_passes["change"] = lambda: Gym.objects.filter(pk=saved.pk).delete()
    result = import_(csv_bytes(row("Gym One", external_code="X1")), city)
    assert [r.action for r in result.result.rows] == ["create"]
    assert Gym.objects.get().pk != saved.pk


def import_mixed_file(city):
    """Saved: X1 and X2. The file creates one gym and updates both."""
    first = Gym.objects.create(city=city, name="First", external_code="X1")
    second = Gym.objects.create(city=city, name="Second", external_code="X2")
    Gym.objects.create(city=city, name="Taken")
    content = csv_bytes(
        row("Brand new", external_code="X3"),
        row("First", postal_code="28001", external_code="X1"),
        row("Taken", external_code="X2"),  # clashes with "Taken" if the check is missed
    )
    return first, second, content


def test_failed_update_rolls_back_creations_and_other_updates(city):
    first, second, content = import_mixed_file(city)
    before = database_snapshot()
    # The recheck misses the clash, as with a gym saved concurrently: the database refuses.
    missed = patch.object(csv_import._SavedGyms, "conflicts", return_value=([], []))
    with missed, pytest.raises(ValidationError) as error:
        import_(content, city)
    assert error.value.message_dict == {"__all__": [CONFLICT_MESSAGE]}
    assert database_snapshot() == before
    assert not Gym.objects.filter(external_code="X3").exists()
    assert (gym_state(first)["postal_code"], gym_state(second)["name"]) == ("", "Second")


def test_unexpected_error_during_updates_rolls_everything_back(city):
    first, second, content = import_mixed_file(city)
    content = content.replace(b"Taken,", b"Second renamed,")
    before = database_snapshot()
    original = QuerySet.bulk_update

    def fail_after_first_gym(self, objs, fields, batch_size=None):
        original(self, objs[:1], fields)  # one gym really is updated...
        raise RuntimeError("connection lost")  # ...before the failure

    with patch.object(QuerySet, "bulk_update", fail_after_first_gym):
        with pytest.raises(RuntimeError):
            import_(content, city)
    assert database_snapshot() == before
    assert Gym.objects.count() == 3


# City


def test_city_may_be_given_by_instance_or_id(city):
    for value in (city, city.pk, str(city.pk)):
        result = validate(csv_bytes(row()), value)
        assert result.city == city
        assert result.rows[0].is_valid


@pytest.mark.parametrize(
    "value",
    [None, "", "not-a-uuid", uuid.uuid4(), 42, lambda country: City(country=country, name="New")],
)
def test_city_must_exist(city, value):
    if callable(value):
        value = value(city.country)  # an unsaved City
    with pytest.raises(ValidationError) as error:
        validate(csv_bytes(row()), value)
    assert error.value.message_dict == {"city": ["Choose an existing city."]}


# Input limits


def test_default_limits():
    assert MAX_FILE_BYTES == 1024 * 1024
    assert MAX_ROWS == 2000


def test_file_size_limit_is_inclusive(city):
    content = csv_bytes(row())
    assert validate(content, city, max_bytes=len(content)).rows
    with pytest.raises(ValidationError) as error:
        validate(content, city, max_bytes=len(content) - 1)
    assert error.value.message_dict == {
        "file": [f"The file is larger than {len(content) - 1} bytes."]
    }


def test_oversized_upload_is_not_read_past_the_limit(city):
    stream = io.BytesIO(csv_bytes(*[row(f"Gym {n}") for n in range(50_000)]))
    with pytest.raises(ValidationError):
        validate_gym_csv(stream, city=city, max_bytes=1000)
    assert stream.tell() == 1001


def test_row_limit_is_inclusive_and_ignores_blank_lines(city):
    content = csv_bytes(row("One"), "", row("Two"), "")
    assert len(validate(content, city, max_rows=2).rows) == 2
    with pytest.raises(ValidationError) as error:
        validate(content, city, max_rows=1)
    assert error.value.message_dict == {"file": ["The file has more than 1 gym rows."]}


def test_default_limits_apply(city):
    too_many = csv_bytes(*[row(f"Gym {n}") for n in range(MAX_ROWS + 1)])
    assert len(too_many) < MAX_FILE_BYTES
    with pytest.raises(ValidationError, match="more than 2000 gym rows"):
        validate(too_many, city)
    with pytest.raises(ValidationError, match="larger than"):
        validate(csv_bytes(row("x" * MAX_FILE_BYTES)), city)


def test_oversized_field_rejects_the_file(city):
    # Beyond the csv module's field limit; shorter overlong values fail on max_length instead.
    with pytest.raises(ValidationError, match="the CSV is malformed"):
        validate(csv_bytes(row("x" * 200_000)), city)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "The file is empty."),
        (b"\xef\xbb\xbf \r\n\r\n", "The file is empty."),
        (csv_bytes(), "The file has no gym rows."),
        (csv_bytes("", ""), "The file has no gym rows."),
        (csv_bytes(row("Café")).replace("é".encode(), b"\xe9"), "The file must be UTF-8 encoded."),
        (
            csv_bytes(row(), header="name,address"),
            "Line 1: expected the columns external_code, name, address, postal_code, chain, "
            "is_active; missing columns: external_code, postal_code, chain, is_active",
        ),
        (
            csv_bytes(row() + ",x", header=HEADER + ",city"),
            "Line 1: expected the columns external_code, name, address, postal_code, chain, "
            "is_active; unknown columns: 'city'",
        ),
        (
            csv_bytes(row() + ",x", header=HEADER + ",Name"),
            "Line 1: expected the columns external_code, name, address, postal_code, chain, "
            "is_active; repeated columns: name",
        ),
    ],
)
def test_unreadable_files_are_rejected_as_a_whole(city, content, message):
    with pytest.raises(ValidationError) as error:
        validate(content, city)
    assert error.value.message_dict == {"file": [message]}


def test_file_must_be_opened_in_binary_mode(city):
    with pytest.raises(TypeError):
        validate_gym_csv(io.StringIO(HEADER), city=city)


# No database changes


def test_validation_only_reads_the_database(city, chains):
    Gym.objects.create(city=city, name="Saved", external_code="X1")
    before = database_snapshot()
    content = csv_bytes(
        row("New", chain="Chain A"),
        row("Other", chain="Unknown Chain"),
        row("Saved"),  # conflicts with the saved gym
        row("Renamed", external_code="X1"),  # would update the saved gym
        row(""),
    )
    with read_only_database() as statements:
        result = validate(content, city)
    assert [r.action for r in result.rows] == ["create", "create", "error", "update", "error"]
    assert any(sql.startswith("SELECT") for sql in statements)
    assert database_snapshot() == before


def test_read_only_guard_catches_writes(city):
    with pytest.raises(AssertionError, match="Unexpected write"), read_only_database():
        GymChain.objects.create(name="Sneaky")
