"""Edge cases found by the reviews of step 2: numbers as French users write them, search, CSV headers."""

import pytest

from ciscopdm.contacts import Contact, contact_number, fold
from ciscopdm.phone.index import build_index
from ciscopdm.sources.csvfile import parse_csv


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0 04 93 02 34 56", "+33493023456"),  # outside prefix, then Nice
        ("0 02 99 65 96 74", "+33299659674"),  # Rennes, not Greenland
        ("0 06 12 34 56 78", "+33612345678"),
        ("00612345678", "+33612345678"),  # one block, no valid foreign reading
        ("0 0041 22 123 45 67", "+41221234567"),  # outside prefix + international
        ("0049 30 1234567", "+49301234567"),  # international
        ("00376 812 345", "+376812345"),  # Andorra, not 03 76 81 23 45
        ("00352 22 33 44", "+352223344"),  # Luxembourg
        ("01 23 45 67 89", "+33123456789"),
        ("06,12,34,56,78", "+33612345678"),  # commas between pairs
        ("0262 21 23 45", "+262262212345"),  # Réunion, written as dialed from France
        ("0 0690 12 34 56", "+590690123456"),  # Guadeloupe mobile with the outside prefix
        ("+44 20 7946 0000", "+442079460000"),
    ],
)
def test_numbers_as_written(raw, expected):
    assert contact_number(raw, "FR", "0") == (expected, True)


@pytest.mark.parametrize("raw", ["2101,1,2", "8000,1234,1", "0 0400 12 34 56"])
def test_numbers_that_must_not_be_guessed(raw):
    result = contact_number(raw, "FR", "0")
    assert result is None or not result[0].startswith("+") or result[0].startswith("+33")
    assert result != ("+33800012341", True)  # a pause dial string is not a freephone number


def test_internal_numbers():
    assert contact_number("2101", "FR", "0") == ("2101", False)
    assert contact_number("*86", "FR", "0") == ("*86", False)
    assert contact_number("1234567", "FR", "0") is None


def test_fold_handles_ligatures():
    assert fold("Cœur Łukasz Ærø") == "coeur lukasz aero"


def make_index():
    return build_index(
        {},
        {
            "+33140000101": [
                Contact("Mobile", "+33612345678", True),
                Contact("Paris", "+33146123456", True),
                Contact("Nice", "+33493023456", True),
                Contact("Berlin", "+49301234567", True),
                Contact("Cœur Marie", "+33144444444", True),
                Contact("Ελένη", "+33155555555", True),
            ]
        },
        dial_format="e164",
        outside_prefix="0",
        region="FR",
        version=1,
    )


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("0612", ["Mobile"]),
        ("0 0612", ["Mobile"]),  # typed with the outside prefix: not Paris (01 46 12 ...)
        ("00612", ["Mobile"]),
        ("4930", ["Berlin", "Nice"]),  # plain digits match anywhere
        ("coeur", ["Cœur Marie"]),
        ("œ", []),  # nothing to match on: no result rather than the whole list
        ("ελ", ["Ελένη"]),
    ],
)
def test_search(query, expected):
    assert sorted(e.name for e in make_index().search("+33140000101", query)) == sorted(expected)


def test_english_outlook_export_uses_first_and_last_name():
    header = "Title,First Name,Middle Name,Last Name,Suffix,Company,Business Phone,Mobile Phone,E-mail Address,E-mail Display Name"
    row = (",Jean,,Dupont,,ACME,01 23 45 67 89,06 12 34 56 78,jean.dupont@example.test,"
           "Jean Dupont (jean.dupont@example.test)")
    contacts = parse_csv(f"{header}\n{row}\n".encode(), "FR").contacts
    assert {c.name for c in contacts} == {"Jean Dupont"}


def test_headerless_file_whose_first_row_looks_like_a_header():
    data = "Dupont;;mobile\nMartin;0612345678;mobile\n".encode()
    result = parse_csv(data, "FR")
    assert [(c.name, c.number) for c in result.contacts] == [("Martin", "+33612345678")]
