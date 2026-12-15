"""Step 9: how generated entries are named (“Name Template”, “Corrections”)."""

import pytest

from ciscopdm.sources.naming import (
    DEFAULT_RULES,
    FIELDS,
    MAX_LINE_LENGTH,
    MAX_LINES,
    NamingError,
    apply_fixes,
    default_rule,
    parse_fixes,
    parse_rule,
)

LINE = {"dn": "7101", "partition": "PT_HQ", "alerting": "", "display": "Élodie Cœur", "label": "Accueil"}


def test_the_first_complete_line_wins():
    rule = parse_rule(["{lastname} {firstname}", "{displayname}"], "cucm_users")
    assert rule.render({"lastname": "Dupont", "firstname": "Jean", "displayname": "Jean D."}) == ("Dupont Jean", False)
    assert rule.render({"lastname": "Dupont", "displayname": "Jean D."}) == ("Jean D.", False)  # no first name


def test_a_field_takes_the_first_value_that_is_not_empty():
    assert default_rule("cucm_lines").render(LINE) == ("Élodie Cœur", False)  # no alerting name: display
    assert default_rule("cucm_lines").render({"dn": "7102"}) == ("7102", False)
    assert default_rule("cucm_lines").render({"dn": "7103", "alerting": "   "}) == ("7103", False)  # blank


def test_literal_text_is_kept_and_spaces_cleaned():
    rule = parse_rule(["{alerting|display} ({dn}) - {partition}"], "cucm_lines")
    assert rule.render(LINE) == ("Élodie Cœur (7101) - PT_HQ", False)
    assert parse_rule(["{display}"], "cucm_lines").render({"display": "  Élodie   Cœur\x00 "}) == ("Élodie Cœur", False)


def test_modifiers():
    rule = parse_rule(["{lastname:upper} {firstname:initial}"], "cucm_users")
    assert rule.render({"lastname": "Dupont", "firstname": "Jean"}) == ("DUPONT J.", False)
    assert rule.render({"lastname": "Le Goff", "firstname": "Jean-Pierre"}) == ("LE GOFF J.-P.", False)
    assert rule.render({"lastname": "Martin", "firstname": "Marie Claire"}) == ("MARTIN M. C.", False)
    assert parse_rule(["{display:ascii}"], "cucm_lines").render(LINE) == ("Elodie Coeur", False)


def test_the_last_resort_names_an_entry_no_line_can_name():
    assert parse_rule(["{alerting}"], "cucm_lines").render({"dn": "7104"}) == ("7104", True)
    assert parse_rule(["{lastname} {firstname}"], "cucm_users").render({"userid": "jdupont"}) == ("jdupont", True)


@pytest.mark.parametrize("lines, words", [
    (["{prenom}"], ["unknown field {prenom}", "firstname", "lastname"]),  # the list of fields
    (["{dn:lower}"], ["unknown modifier “lower”", "upper, initial, ascii"]),
    (["{0.__class__}"], ["unknown field {0.__class__}"]),  # never str.format
    (["{dn.__class__}"], ["unknown field {dn.__class__}"]),
    (["{DN}"], ["unknown field {DN}", "in lower case"]),
    (["{Prenom} {dn}"], ["unknown field {Prenom}", "firstname"]),  # the same message wherever it is
    (["{dn} {Prenom}"], ["unknown field {Prenom}", "firstname"]),
    (["{|dn}"], ["unknown field {}"]),
    (["{dn:upper:ascii}"], ["has several modifiers"]),
    (["x { y"], ["lone brace"]),
    (["Poste }"], ["lone brace"]),
    (["{dn"], ["lone brace"]),
    (["{{dn}}"], ["lone brace"]),
    (["{title}"], ["unknown field {title}"]),  # a user field: not for lines
])
def test_bad_templates_are_refused_with_the_reason(lines, words):
    with pytest.raises(NamingError) as info:
        parse_rule(lines, "cucm_lines")
    for word in words:
        assert word in str(info.value)


def test_limits():
    with pytest.raises(NamingError, match="empty"):
        parse_rule([], "cucm_lines")
    with pytest.raises(NamingError, match="empty"):
        parse_rule(["", "  "], "cucm_lines")
    with pytest.raises(NamingError, match="Line 1 of the name template: it is empty"):
        parse_rule(["", "{dn}"], "cucm_lines")
    with pytest.raises(NamingError, match=f"more than {MAX_LINES} lines"):
        parse_rule(["{dn}"] * (MAX_LINES + 1), "cucm_lines")
    with pytest.raises(NamingError, match=f"more than {MAX_LINE_LENGTH} characters"):
        parse_rule(["x" * (MAX_LINE_LENGTH + 1)], "cucm_lines")
    assert parse_rule(["{dn}", ""], "cucm_lines").source == ("{dn}",)  # a text box's last newline
    with pytest.raises(NamingError, match="unknown source type"):
        parse_rule(["{dn}"], "csv")


def test_the_defaults_and_fields_are_consistent():
    for kind, lines in DEFAULT_RULES.items():
        assert parse_rule(lines, kind).source == lines
    assert "title" in FIELDS["cucm_users"] and "title" not in FIELDS["cucm_lines"]
    assert all(label for fields in FIELDS.values() for label in fields.values())


@pytest.mark.parametrize("kind", sorted(FIELDS))
def test_every_field_offered_can_be_used(kind):
    for field in FIELDS[kind]:  # e164 has digits
        assert parse_rule(["{%s}" % field], kind).render({field: "x"}) == ("x", False), field


def test_a_field_its_modifier_empties_has_no_value():
    rule = parse_rule(["{display:ascii} ({dn})", "Poste {dn}"], "cucm_lines")
    assert rule.render({"display": "Иван", "dn": "7101"}) == ("Poste 7101", False)  # not “(7101)”
    assert parse_rule(["{alerting|display:ascii}"], "cucm_lines").render(
        {"alerting": "王芳", "display": "Élodie", "dn": "7101"}) == ("Elodie", False)
    assert parse_rule(["{firstname:initial} {lastname}", "{displayname}"], "cucm_users").render(
        {"firstname": "-", "lastname": "Dupont", "displayname": "Jean D."}) == ("Jean D.", False)
    assert parse_rule(["{display:ascii}"], "cucm_lines").render({"display": "王芳", "dn": "7101"}) == ("7101", True)


def test_ascii_keeps_letters_without_accents_and_punctuation():
    rule = parse_rule(["{display:ascii}"], "cucm_lines")
    for value, ascii in (("Łukasz Ćwik", "Lukasz Cwik"), ("Søren Ødegaard", "Soren Odegaard"), ("Đorđe", "Dorde"),
                         ("Þór", "Thor"), ("N’Diaye", "N'Diaye"), ("Jean–Pierre", "Jean-Pierre"), ("Işık", "Isik")):
        assert rule.render({"display": value}) == (ascii, False), value


def test_initials_skip_punctuation_and_split_on_any_dash():
    rule = parse_rule(["{firstname:initial}"], "cucm_users")
    assert rule.render({"firstname": "Jean–Pierre"}) == ("J.-P.", False)
    assert rule.render({"firstname": "'Jean"}) == ("J.", False)
    assert rule.render({"firstname": "Jean (stagiaire)"}) == ("J. S.", False)


def test_corrections_rename_and_hide_and_unreadable_lines_are_reported():
    fixes, problems = parse_fixes("7101;Accueil 20A\r\n7199;-\n\n# notes\nbad\n7101;Again\n;x\n71 02 ; Poste  2 \n7103;")
    assert fixes == {"7101": "Accueil 20A", "7199": None, "7102": "Poste 2"}
    assert [p.line for p in problems] == [5, 6, 7, 9]
    assert "“bad” is not of the form Number;Name" in problems[0].text
    assert "number 7101 is already corrected above" in problems[1].text
    assert "“;x” is not of the form" in problems[2].text and "“7103;” is not of the form" in problems[3].text
    assert apply_fixes("7101", "Élodie", fixes) == "Accueil 20A"
    assert apply_fixes("7199", "Réserve", fixes) is None  # hidden
    assert apply_fixes("7200", "Martin", fixes) == "Martin"


def test_the_corrections_limit_counts_corrections_only():
    with pytest.raises(NamingError, match="none is applied"):
        parse_fixes("\n".join(f"{n};x" for n in range(2001)))
    exactly, problems = parse_fixes("# notes\n" + "\n".join(f"{n};x" for n in range(2000)))
    assert len(exactly) == 2000 and problems == []


def test_a_correction_must_start_with_a_number():
    text = "Accueil;7101\nNuméro;Nom\n‪7101‬;Réception\n\\+33140000101;Standard\n*21#;Renvoi"
    fixes, problems = parse_fixes(text)
    assert fixes == {"7101": "Réception", "+33140000101": "Standard", "*21#": "Renvoi"}  # invisible marks dropped
    assert [p.line for p in problems] == [1, 2] and "the number first" in problems[0].text
