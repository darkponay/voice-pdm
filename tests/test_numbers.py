import pytest

from voicepdm.numbers import apply_mask, line_e164, to_e164


@pytest.mark.parametrize(
    ("dn", "mask", "expected"),
    [
        ("7115", "+33199002627", "+33199002627"),  # a full number as the mask
        ("7115", "+331990026XX", "+33199002615"),  # right-aligned X
        ("7115", "+3319900XXXX", "+33199007115"),
        ("\\+33123456789", "XXXXXXXXXXXX", "+33123456789"),  # escaped plus in the DN
        ("15", "+33XXXX", None),  # mask asks for more digits than the DN has
        ("7115", "", None),
        ("7115", None, None),
        ("7115", "+33 98", None),  # space is not a mask character
    ],
)
def test_apply_mask(dn, mask, expected):
    assert apply_mask(dn, mask) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("01 23 45 67 89", "+33123456789"),
        ("+33 (0)1 23 45 67 89", "+33123456789"),
        ("0033123456789", "+33123456789"),
        ("+33.1.23.45.67.89", "+33123456789"),
        ("tel:+33123456789;ext=12", "+33123456789"),
        ("\\+33199002627", "+33199002627"),
        ("+41 22 123 45 67", "+41221234567"),  # foreign numbers keep their country code
        ("7115", None),  # internal extension
        ("", None),
        (None, None),
        ("n/a", None),
    ],
)
def test_to_e164(raw, expected):
    assert to_e164(raw, "FR") == expected


def test_local_only_numbers_are_refused_in_other_regions():
    assert to_e164("7115", "DE") is None  # would otherwise become "+497115"
    assert to_e164("234-5678", "US") is None  # local-only, no area code
    assert to_e164("+49 30 1234567", "DE") == "+49301234567"


def test_line_e164():
    assert line_e164("7115", "+33199002627") == "+33199002627"
    assert line_e164("\\+33123456789", None) == "+33123456789"  # DN already E.164
    assert line_e164("7115", None) is None
    assert line_e164("7115", "+339X") is None  # masked result is not a possible number


def test_display_and_dialling():
    from voicepdm.numbers import dial_string, display, national_digits

    assert display("+33199002627") == "+33 1 99 00 26 27"
    assert national_digits("+33123456789", "FR") == "0123456789"
    assert national_digits("+41221234567", "FR") is None
    assert dial_string("+33123456789", True, "e164", "0", "FR") == "+33123456789"
    assert dial_string("+33123456789", True, "prefix", "0", "FR") == "00123456789"
    assert dial_string("+41221234567", True, "prefix", "0", "FR") == "00041221234567"
    assert dial_string("2101", False, "prefix", "0", "FR") == "2101"
