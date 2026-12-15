"""The config pages show entries as phones show them: the name with its type only when one
person has several numbers, the number as it is dialed, never reformatted."""

import dataclasses
import html

from ciscopdm.contacts import Contact
from ciscopdm.phone.index import phone_name, same_name_counts
from tests.test_phone import get, state  # noqa: F401 - pytest fixture
from tests.test_web import login, web  # noqa: F401 - pytest fixture

KINDS = {"mobile": "mob", "home": "home", "work": "work"}  # the pages' language (English), as an English phone
PEOPLE = [
    Contact("Dupont Jean", "+33612345678", True, "mobile"),
    Contact("DUPONT Jean", "+33140000201", True, "work"),
    Contact("Martin Paul", "+3228889342", True, "work"),  # one number: no type shown
    Contact("Accueil", "7000", False, None),
]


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
        page = html.unescape(client.get(path).text)
        assert "<th>Type</th>" not in page and "Name on Phone" in page and "Dialed Number" in page
        assert "<td>Dupont Jean (mob)</td>" in page and "<td>DUPONT Jean (work)</td>" in page
        assert "<td>Martin Paul</td>" in page and "<td>+3228889342</td>" in page  # never reformatted
        assert "+32 2 888 93 42" not in page and "<td>7000</td>" in page
    assert "<b>+33140000101</b>" in html.unescape(client.get("/ui/n/33140000101").text)


def test_with_the_prefix_dial_format_the_pages_show_what_is_dialed(web):  # noqa: F811
    client, state, *_ = web
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, dial_format="prefix"))
    state.store.add_source("+33140000101", "csv", "Clients", contacts=PEOPLE)
    login(client)
    page = html.unescape(client.get("/ui/n/33140000101").text)
    assert "<td>00612345678</td>" in page and "<td>0003228889342</td>" in page and "<td>7000</td>" in page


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
    page = html.unescape(client.get("/ui/n/33140000101").text)
    table = page[page.index("Name on Phone"):]
    rows = [(n, t) for n, t in phone if f"<td>{n}</td>\n            <td>{t}</td>" in table]
    assert rows == phone and len(phone) == 5  # every phone entry...
    assert table.count('<tr class="row-') == 5  # ...and nothing else
    positions = [table.index(f"<td>{n}</td>") for n, _ in phone]
    assert positions == sorted(positions)  # in the phone's order: Élodie before Zoé
    assert "Établissement Français du Sang R</td>" in table and long_name not in table
    assert "<td>A, B</td>" in table and "DUPONT JEAN" not in table and "(home)" not in table
    source_b = html.unescape(client.get(f"/ui/src/{second}").text)
    assert "<td>Dupont Jean (mob)</td>" in source_b and "name given by the source “A”, placed before" in source_b
    assert first != second
