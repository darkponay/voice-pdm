from ciscopdm.access import phone_lines
from tests.test_inventory import CONTROLLED_ROWS, DEVICE_ROWS, build_inventory, em_row, row

# On top of the shared test inventory: Gabriel's home line on a phone at home.
ROWS = DEVICE_ROWS + [row("SEP0000000000AA", "gbernard", 1, "4101", "PT_20A", "+33199009101")]
INV = build_inventory(ROWS, CONTROLLED_ROWS, "FR", now=0)


def test_a_phone_has_the_numbers_of_its_own_lines_in_button_order():
    found = phone_lines(INV, "SEP000000000001")
    assert found.lines == ("+33140000101", "+33140000900")  # no home line any more: not on this phone
    found = phone_lines(INV, "SEP000000000002")
    assert found.lines == ("+33140000102", "+33140000900")  # the shared line too: it is on this phone


def test_place_phone_shows_its_own_lines():
    inv = build_inventory([row("SEP00AA00000001", None, 1, "7115", "PT_20A", "+33199002627")], [], "FR", now=0)
    assert phone_lines(inv, "sep00aa00000001").lines == ("+33199002627",)


def test_during_an_extension_mobility_login_the_profiles_lines():
    em = [em_row("SEP000000000001", "dlee", 1, "2102", "+33140000102", profile="UDP_dlee")]
    inv = build_inventory(ROWS, CONTROLLED_ROWS, "FR", em, now=0)
    assert phone_lines(inv, "SEP000000000001").lines == ("+33140000102",)


def test_reasons():
    assert phone_lines(INV, "SEPNOPE").reason == "phone unknown to CUCM"
    assert phone_lines(INV, "SEP000000000004").reason == "no line with a +E.164 number"
    assert phone_lines(INV, "SEP000000000001").reason is None
