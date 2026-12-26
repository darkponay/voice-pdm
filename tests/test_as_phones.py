"""The config pages show entries as phones show them: the name with its type only when one
person has several numbers, the number as it is dialed, never reformatted."""

import dataclasses

from voicepdm.contacts import Contact
from voicepdm.phone.index import phone_name, same_name_counts
from tests.test_phone import get, state  # noqa: F401 - pytest fixture
from tests.test_web import login, page, web  # noqa: F401 - pytest fixture

KINDS = {"mobile": "mob", "home": "home", "work": "work"}  # the pages' language (English), as an English phone
PEOPLE = [
    Contact("Dupont Jean", "+33612345678", True, "mobile"),
    Contact("DUPONT Jean", "+33140000201", True, "work"),
    Contact("Martin Paul", "+3228889342", True, "work"),  # one number: no type shown
    Contact("Accueil", "7000", False, None),
]


def entries(shown):
    """The entries of a directory's page, or of a source's: (name, dialed number, the third column)."""
    group = shown.groups.get("Contacts") or shown.groups["Source Contacts"]
    assert [th.text for th in group.all("th")][:2] == ["Name on Phone", "Dialed Number"] and len(group.all("th")) == 3
    return [tuple(td.text for td in tr.all("td")) for tr in group.all("tr") if len(tr.all("td")) == 3]


def test_the_type_shows_only_to_tell_one_persons_numbers_apart():
    counts = same_name_counts(PEOPLE)
    assert [phone_name(c.name, c.kind, counts[c.name.casefold()], KINDS) for c in PEOPLE] == [
        "Dupont Jean (mob)", "DUPONT Jean (work)", "Martin Paul", "Accueil",
    ]
    assert phone_name("x" * 40, "mobile", 2, KINDS) == "x" * 26 + " (mob)"  # the suffix stays visible in 32


def test_the_pages_show_entries_as_phones_do(web):  # noqa: F811
    client, state, *_ = web
    source = state.store.add_source("+33140000101", "csv", "Clients", contacts=PEOPLE)
    login(client)
    for path in ("/ui/n/33140000101", f"/ui/src/{source}"):
        shown = page(client, path)
        assert {row[:2] for row in entries(shown)} == {  # no column for the type, and the numbers never reformatted
            ("Dupont Jean (mob)", "+33612345678"), ("DUPONT Jean (work)", "+33140000201"),
            ("Martin Paul", "+3228889342"), ("Accueil", "7000")}, path
        assert "+32 2 888 93 42" not in shown.root.text
    assert page(client, "/ui/n/33140000101").values["Number"] == "+33140000101"


def test_with_the_prefix_dial_format_the_pages_show_what_is_dialed(web):  # noqa: F811
    client, state, *_ = web
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, dial_format="prefix"))
    state.store.add_source("+33140000101", "csv", "Clients", contacts=PEOPLE)
    login(client)
    dialed = {row[1] for row in entries(page(client, "/ui/n/33140000101"))}
    assert {"00612345678", "0003228889342", "7000"} <= dialed


def test_a_directory_without_a_name_is_titled_with_its_number_as_it_is(state):  # noqa: F811
    assert state.index.label("+33140000999") == "+33140000999"  # no name set in the test index


def test_pages_match_the_phone_index_entry_for_entry(web):  # noqa: F811
    """Long names cut as the phone cuts them, the same entry in two sources once (named
    by the first source), accented names in the phone's order."""
    client, state, *_ = web
    long_name = "Établissement Français du Sang Rhône-Alpes"  # 42 characters, cut to 32
    first = state.store.add_source("+33140000101", "csv", "A", contacts=[
        Contact("Dupont Jean", "+33612345678", True, "mobile"),
        Contact("Dupont Jean", "+33140000201", True, "work"),
        Contact("Zoé Arnaud", "+33140000301", True, None),
        Contact(long_name, "+33140000401", True, None),
    ])
    second = state.store.add_source("+33140000101", "csv", "B", contacts=[
        Contact("DUPONT JEAN", "+33612345678", True, "home"),  # the same entry: the phone keeps A's
        Contact("Élodie Martin", "+33140000501", True, None),
    ])
    state.index = state._build_index()
    phone = [(e.shown(KINDS)[:32].rstrip(), e.telephone) for e in state.index.list("+33140000101")]
    login(client)
    table = entries(page(client, "/ui/n/33140000101"))
    # Every phone entry and nothing else, in the phone's order: Élodie before Zoé.
    assert [row[:2] for row in table] == phone and len(phone) == 5
    names = [row[0] for row in table]
    assert "Établissement Français du Sang R" in names and names.index("Élodie Martin") < names.index("Zoé Arnaud")
    assert ("Dupont Jean (mob)", "+33612345678", "A, B") in table
    assert not [name for name in names if "DUPONT JEAN" in name or "(home)" in name]
    source_b = {row[0]: row[2] for row in entries(page(client, f"/ui/src/{second}"))}
    assert source_b["Dupont Jean (mob)"] == "name given by the source “A”, placed before"
    assert first != second
