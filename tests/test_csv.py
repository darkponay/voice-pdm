import pytest

from ciscopdm.contacts import Contact, contact_number, fold, kind_of
from ciscopdm.sources.csvfile import CsvError, parse_csv


def test_simple_list_semicolon_excel_encoding():
    data = "Dupont Jean;01 23 45 67 89;mobile\r\nÉlodie Martin;+41 22 123 45 67\r\nAccueil;2101\r\n".encode("cp1252")
    result = parse_csv(data, "FR")
    assert result.contacts == [
        Contact("Dupont Jean", "+33123456789", True, "mobile"),
        Contact("Élodie Martin", "+41221234567", True, None),
        Contact("Accueil", "2101", False, None),  # internal number kept as is
    ]
    assert result.skipped == 0


def test_outlook_style_header_with_several_phone_columns():
    data = (
        "﻿Prénom,Nom,Société,Téléphone (bureau),Tél. mobile,Télécopie (bureau),Business Fax\n"
        "Jean,Dupont,ACME,01 23 45 67 89,06 12 34 56 78,01 99 99 99 99,01 98 98 98 98\n"
        ",,Plomberie Express,04 72 00 00 00,,,\n"
    ).encode("utf-8")
    result = parse_csv(data, "FR")
    assert Contact("Jean Dupont", "+33123456789", True, "work") in result.contacts
    assert Contact("Jean Dupont", "+33612345678", True, "mobile") in result.contacts
    assert Contact("Plomberie Express", "+33472000000", True, "work") in result.contacts
    assert all(c.number not in ("+33199999999", "+33198989898") for c in result.contacts)  # fax ignored


def test_google_style_export():
    data = (
        "Name,Given Name,Family Name,Phone 1 - Type,Phone 1 - Value,Phone 2 - Type,Phone 2 - Value\n"
        'Jean Dupont,Jean,Dupont,Mobile,+33 6 12 34 56 78 ::: +33 6 99 99 99 99,Work,01 23 45 67 89\n'
    ).encode("utf-8")
    numbers = sorted(c.number for c in parse_csv(data, "FR").contacts)
    assert numbers == ["+33123456789", "+33612345678", "+33699999999"]


def test_bad_rows_are_reported_not_fatal():
    data = b"Dupont;01 23 45 67 89\nSans numero;\n;0123456789\nBizarre;n/a\n"
    result = parse_csv(data, "FR")
    assert len(result.contacts) == 1 and result.skipped == 3
    assert any("n/a" in w for w in result.warnings)


def test_refusals_say_why_for_the_cli_and_the_page():
    with pytest.raises(CsvError) as refused:
        parse_csv(b"Dupont\n", "FR")
    assert str(refused.value) == "no usable contact in the file (line 1: expected a name and a number)"
    warnings = parse_csv(b"Dupont;01 23 45 67 89\nBizarre;n/a\n", "FR").warnings
    assert warnings == ["line 2: “n/a” is not a phone number"]


def test_duplicates_are_removed():
    data = b"Dupont;01 23 45 67 89\nDUPONT;+33 1 23 45 67 89\n"
    assert len(parse_csv(data, "FR").contacts) == 1


@pytest.mark.parametrize("data", [b"", b"   \n", b"a;b\nc;d\n"])
def test_unusable_files(data):
    with pytest.raises(CsvError):
        parse_csv(data, "FR")


def test_helpers():
    assert fold("  Élodie   MARTIN ") == "elodie martin"
    assert kind_of("Téléphone mobile") == "mobile" and kind_of("Business Phone") == "work"
    assert kind_of("Domicile") == "home" and kind_of("Autre") is None
    assert contact_number("01 23 45 67 89", "FR") == ("+33123456789", True)
    assert contact_number("21-01", "FR") == ("2101", False)
    assert contact_number("hello", "FR") is None


def test_numbers_saved_with_the_outside_line_prefix():
    data = b"Mobile;0 06 12 34 56 78\nGeneve;0 00 41 22 123 45 67\nFixe;01 23 45 67 89\nAccueil;2101\nLong;1234567\n"
    result = parse_csv(data, "FR", outside_prefix="0")
    found = {c.name: c.number for c in result.contacts}
    assert found == {"Mobile": "+33612345678", "Geneve": "+41221234567", "Fixe": "+33123456789", "Accueil": "2101"}
    assert result.skipped == 1  # 7 digits: neither a full number nor an internal one


def test_names_with_commas_in_a_semicolon_file():
    data = "Dupont, Jean;01 23 45 67 89\nMartin, Élodie;06 12 34 56 78\n".encode("utf-8")
    assert [c.name for c in parse_csv(data, "FR").contacts] == ["Dupont, Jean", "Martin, Élodie"]


def test_tab_file_and_cr_only_line_ends_and_utf16():
    data = "Dupont, Jean\t01 23 45 67 89\rMartin\t06 12 34 56 78\r".encode("utf-8")
    assert len(parse_csv(data, "FR").contacts) == 2
    data = "Dupont;01 23 45 67 89\r\n".encode("utf-16")  # with BOM, as PowerShell writes
    assert parse_csv(data, "FR").contacts[0].number == "+33123456789"


def test_id_and_customer_number_columns_are_not_phones():
    data = (
        "Nom Prénom;Numéro client;Numéro de téléphone;ID;N° SIRET\n"
        "Dupont Jean;123456;01 23 45 67 89;42;12345678900012\n"
    ).encode("utf-8")
    result = parse_csv(data, "FR")
    assert [(c.name, c.number) for c in result.contacts] == [("Dupont Jean", "+33123456789")]


def test_header_without_a_known_name_column_uses_the_first_text_column():
    data = b"Client;Tel\nPlomberie Express;04 72 00 00 00\n"
    assert [c.name for c in parse_csv(data, "FR").contacts] == ["Plomberie Express"]


def test_google_type_columns_give_the_kind():
    data = (
        "Name,Phone 1 - Type,Phone 1 - Value,Phone 2 - Label,Phone 2 - Value\n"
        "Jean Dupont,Mobile,06 12 34 56 78,Work,01 23 45 67 89\n"
    ).encode("utf-8")
    kinds = {c.number: c.kind for c in parse_csv(data, "FR").contacts}
    assert kinds == {"+33612345678": "mobile", "+33123456789": "work"}


def test_unreadable_csv_is_a_clean_error():
    with pytest.raises(CsvError, match="line"):
        parse_csv(b'Dupont;01 23 45 67 89\nMartin;"' + b"x" * 200_000, "FR")  # unterminated quote, huge field


def test_outside_prefix_wins_over_a_foreign_reading():
    data = b"Nice;0 04 93 02 34 56\nRennes;0 02 99 65 96 74\nBerlin;0049 30 1234567\n"
    found = {c.name: c.number for c in parse_csv(data, "FR", outside_prefix="0").contacts}
    assert found == {"Nice": "+33493023456", "Rennes": "+33299659674", "Berlin": "+49301234567"}


def test_headerless_file_starting_with_an_extension():
    data = b"Accueil;2100;fixe\nDupont Jean;0612345678;mobile\n"
    result = parse_csv(data, "FR")
    assert [(c.name, c.number, c.kind) for c in result.contacts] == [
        ("Accueil", "2100", None),
        ("Dupont Jean", "+33612345678", "mobile"),
    ]


def test_type_column_next_to_the_number():
    data = "Nom;Téléphone;Type\nDupont Jean;06 12 34 56 78;mobile\nDupont Jean;01 23 45 67 89;bureau\n".encode()
    kinds = {c.number: c.kind for c in parse_csv(data, "FR").contacts}
    assert kinds == {"+33612345678": "mobile", "+33123456789": "work"}


def test_commas_inside_numbers_do_not_win_over_semicolons():
    data = b"Dupont;06,12,34,56,78\nMartin;01,23,45,67,89\n"
    assert [c.number for c in parse_csv(data, "FR").contacts] == ["+33612345678", "+33123456789"]


@pytest.mark.parametrize("header", ["Nom du contact;Société;Téléphone", "Contact name;Company;Phone"])
def test_contact_name_headers(header):
    data = (header + "\nDupont Jean;ACME;01 23 45 67 89\n").encode()
    assert [c.name for c in parse_csv(data, "FR").contacts] == ["Dupont Jean"]
