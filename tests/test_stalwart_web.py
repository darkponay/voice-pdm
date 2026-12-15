"""The config page's “Stalwart Address Book” source kind, and “Stalwart Address Books” (/ui/stalwart), a
read-only information page: the books shared with Cisco PDM and the sources that use them. The
Stalwart servers are those set on “Stalwart Servers” (in the database, with their app
passwords). Someone's contacts are never logged. (Moved here from tests/test_personal_web.py
when the personal directories and “Link” were removed.)"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time

import pytest

from ciscopdm.config import StalwartConfig
from ciscopdm.contacts import Contact
from ciscopdm.stalwart.sync import book_settings
from ciscopdm.store import DirectoryRow
from ciscopdm.web.linelist import line_rows
from tests.test_access import INV
from tests.test_stalwart import PASSWORD, URL, USER, FakeStalwart, card, make_client
from tests.test_users import FakeAxl
from tests.test_web import BASE, ORIGIN, csrf_of, login, new_form, no_inline_script, web  # noqa: F401 - pytest fixture

SERVER = StalwartConfig("lab", URL, USER)
# Someone's contacts: none of these may ever reach the log.
SECRETS = ("Bob Durand", "+33612345678", "06 12 34 56 78", "Carole Petit", "+33698765432", "6 98 76 54 32")


class Axl(FakeAxl):
    """CUCM's AXL as the catalog reads it, counting every read: the Stalwart pages make none."""

    def __init__(self):
        super().__init__()
        self.reads = 0

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.reads += 1
        return await super().sql_all(query, page_size)


def accounts():
    return {
        "b": {"name": "alice@example.test", "description": "Alice Martin", "read_only": True,
              "books": {"c1": {"name": "Contacts", "rights": {"mayRead": True}, "cards": [
                  card("1", "Bob Durand", [{"number": "+33 6 12 34 56 78", "features": {"mobile": True}}])]}}},
        "t": {"name": "david.lee@example.test", "description": "", "read_only": True,
              "books": {"c2": {"name": "Perso", "rights": {"mayRead": True}, "cards": [
                  card("2", "Carole Petit", [{"number": "+33 6 98 76 54 32"}])]}}},
        "x": {"name": "shared@example.test", "description": "", "read_only": True,
              "books": {"c3": {"name": "Équipe", "rights": {"mayRead": True}, "cards": []}}},
        "y": {"name": "nobody@example.test", "description": "", "read_only": True,
              "books": {"c4": {"name": "Divers", "rights": {"mayRead": True}, "cards": []}}},
        "w": {"name": "writer@example.test", "description": "", "read_only": False,
              "books": {"c5": {"name": "Écrit", "rights": {"mayRead": True, "mayWrite": True}, "cards": []}}},
    }


@pytest.fixture
def plain(web):  # noqa: F811
    """The config page with CUCM's AXL readable (its reads counted), and no Stalwart server."""
    client, state, _, admin = web
    state.axl = Axl()
    login(client)
    return client, state, admin


def follow_servers(state, monkeypatch, make, pause=None):
    """The service's Stalwart side, as cli.serve() builds it (State(stalwart_client=...)): the
    servers come from the database. The "stalwart <name>" jobs are not started (their names
    are returned): tests run what they would (refresh, discover) themselves."""
    from ciscopdm.stalwart.sync import StalwartSync

    state.stalwart = StalwartSync(state.store, (), make, region="FR", outside_prefix="0", pause=pause)
    started = []
    monkeypatch.setattr(state, "_start_stalwart_job", started.append)
    asyncio.run(state.reload_stalwart())
    return started


@pytest.fixture
def lab(plain, monkeypatch):
    """As `plain`, with the Stalwart server "lab" (FakeStalwart) sharing books with Cisco PDM, set
    on “Stalwart Servers” (in the database, with its app password) and followed by the service."""
    client, state, admin = plain
    fake = FakeStalwart()
    fake.accounts = accounts()
    state.store.add_stalwart_server(SERVER, PASSWORD, by="gbernard")
    assert follow_servers(state, monkeypatch, lambda cfg: make_client(fake)) == ["lab"]
    yield client, state, admin, fake


def post(client, admin, path, token=None, **data):
    fields = {"csrf": csrf_of(admin), "form": token or new_form(admin), **data}
    return client.post(path, data=fields, headers=ORIGIN)


def page(client, path):
    """A page's status and text, unescaped, with its white space as one space (as it reads)."""
    response = client.get(path)
    return response.status_code, re.sub(r"\s+", " ", html.unescape(response.text))


def menu_of(text):
    return text[text.index('<nav class="menubar"'): text.index("</nav>")]


def server(state):
    return state.stalwart.servers["lab"]


def read_books(state):
    asyncio.run(state.stalwart.discover("lab"))


# ----- the menu, the targets, the line directories -------------------------------------------


def test_the_menu_offers_stalwart_books_only_with_a_server(plain, monkeypatch):
    client, state, admin = plain
    _, text = page(client, "/ui/n/")
    menu = menu_of(text)
    assert f"{BASE}/u/" not in menu and "personal" not in menu.lower()  # the personal directories were removed
    assert "Stalwart Address Book" not in menu
    assert f'<a href="{BASE}/stalwart/servers">Stalwart Servers</a>' in menu  # where to add one: always there
    assert len(re.findall(r'class="navbutton"', text)) == 3  # System, Directory, Help, as in CUCM

    def nothing_without_a_server():
        status, missing = page(client, "/ui/stalwart")
        assert status == 404 and "No Stalwart server: add one in System > Stalwart Servers." in missing
        assert f'<a href="{BASE}/stalwart/servers">System > Stalwart Servers</a>' in missing
        assert "[[stalwart]]" not in missing and "secret" not in missing
        assert post(client, admin, "/ui/stalwart/refresh").status_code == 404
        assert post(client, admin, "/ui/stalwart/link", server="lab", account="b", book="c1",
                    userid="x").status_code == 404
        assert "Stalwart Address Book" not in menu_of(page(client, "/ui/n/")[1])

    nothing_without_a_server()
    # The service reads Stalwart (it has a way to build clients), but no server is set yet.
    follow_servers(state, monkeypatch, lambda cfg: make_client(FakeStalwart()))
    assert state.stalwart is not None and state.stalwart.servers == {}
    nothing_without_a_server()
    state.store.add_stalwart_server(SERVER, PASSWORD)
    asyncio.run(state.reload_stalwart())
    menu = menu_of(page(client, "/ui/n/")[1])
    assert f'<a href="{BASE}/stalwart">Stalwart Address Book</a>' in menu
    assert f'<a href="{BASE}/stalwart/servers">Stalwart Servers</a>' in menu
    assert page(client, "/ui/stalwart")[0] == 200


OLD_KEY = "u7m2q9x4tz3bk"  # a personal directory's key, before they were removed


def test_go_has_no_personal_targets_any_more(plain):
    client, *_ = plain

    def to(target):
        return client.get("/ui/go", params={"to": target}).headers["location"]

    assert to("stalwart") == f"{BASE}/stalwart" and to("servers") == f"{BASE}/stalwart/servers"
    for bad in ("personal", "u", "u" + OLD_KEY, OLD_KEY):
        assert to(bad) == f"{BASE}/about", bad  # anything else: the home page


@pytest.mark.parametrize("path", ["/ui/u", "/ui/u/", "/ui/u/new", f"/ui/u/{OLD_KEY}", f"/ui/u/{OLD_KEY}/src/new"])
def test_the_personal_directories_pages_are_gone(plain, path):
    client, *_ = plain
    assert client.get(path, follow_redirects=False).status_code == 404


def test_the_personal_directories_forms_are_gone(plain):
    client, _, admin = plain
    for action in ("save", "delete", "users", "src/new"):
        response = post(client, admin, f"/ui/u/{OLD_KEY}/{action}", label="x", action="link", userid="dlee")
        assert response.status_code == 404, action
    assert post(client, admin, "/ui/u/new", label="Perso", userid="dlee").status_code == 404


def test_shared_keys_are_never_line_directories(plain):
    client, state, _ = plain
    shared = state.store.add_shared("Commun")
    state.store.add_source(shared, "manual", "x", contacts=[Contact("Bob", "+33612345678", True)])
    rows = line_rows(INV, state.store.directories(), "both")
    assert all(r.number.startswith("+") for r in rows) and shared not in {r.number for r in rows}
    assert line_rows(None, [DirectoryRow(shared, "Commun", 1, 1), DirectoryRow("+33999999999", None, 0, 0)],
                     "both")[0].number == "+33999999999"
    assert shared not in page(client, "/ui/n/")[1]


# ----- the “Stalwart Address Book” source kind ------------------------------------------------------


def test_a_shared_directory_deleted_while_a_book_is_added(lab, monkeypatch):
    client, state, admin, _ = lab
    key = state.store.add_shared("Perso")
    read_books(state)
    real = state.store.add_source

    def deleted_first(number, *a, **kw):
        state.store.remove_shared(number)  # another admin, a moment before
        return real(number, *a, **kw)

    monkeypatch.setattr(state.store, "add_source", deleted_first)
    response = post(client, admin, f"/ui/s/{key}/src/new", kind="stalwart", book="lab|b|c1")
    assert response.status_code == 303 and response.headers["location"] == f"{BASE}/s/"
    text = page(client, "/ui/s/")[1]
    assert "This additional directory was changed or deleted meanwhile: nothing was saved." in text
    assert state.store.stalwart_sources() == []


def test_the_stalwart_kind_is_offered_only_with_a_server(plain, monkeypatch):
    client, state, admin = plain

    def not_offered():
        text = page(client, "/ui/n/33140000101/src/new")[1]
        assert "Stalwart Address Book" not in text
        assert "Source Type" in page(client, "/ui/n/33140000101/src/new?kind=stalwart")[1]  # back to step 1
        refused = post(client, admin, "/ui/n/33140000101/src/new", kind="stalwart", book="lab|b|c1")
        assert refused.status_code == 400 and "Choose the source's type." in html.unescape(refused.text)
        assert state.store.sources() == []

    not_offered()
    follow_servers(state, monkeypatch, lambda cfg: make_client(FakeStalwart()))  # no server yet
    not_offered()
    state.store.add_stalwart_server(SERVER, PASSWORD)
    asyncio.run(state.reload_stalwart())
    assert '<option value="stalwart">Stalwart Address Book</option>' in page(client, "/ui/n/33140000101/src/new")[1]


def test_add_a_book_as_a_source(lab, caplog):
    client, state, admin, fake = lab
    key = state.store.add_shared("Perso")
    step1 = page(client, f"/ui/s/{key}/src/new")[1]
    assert '<option value="stalwart">Stalwart Address Book</option>' in step1 and "“Stalwart Address Book”: an address book" in step1
    status, text = page(client, f"/ui/s/{key}/src/new?kind=stalwart")  # never read yet: read now
    assert status == 200 and server(state).discovery is not None and "AddressBook/get" in fake.calls
    assert '<option value="lab|b|c1">Alice Martin (alice@example.test): “Contacts” on lab</option>' in text
    assert "lab|w|c5" not in text  # shared with more rights: not offered
    assert 'placeholder="the address book name"' in text and "every 10 minutes" in text
    assert "for one person's address book, subscribe only that person's phones" in text and "personal" not in text.lower()
    with caplog.at_level(logging.DEBUG, logger="ciscopdm"):
        done = post(client, admin, f"/ui/s/{key}/src/new", kind="stalwart", book="lab|b|c1", name="")
    (source,) = state.store.sources(key)
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/src/{source.id}"
    assert (source.kind, source.label, source.owner, source.contacts, source.status) == (
        "stalwart", "Contacts", "gbernard", 1, "ok")
    assert source.settings == book_settings("lab", "b", "c1", "alice@example.test")
    assert "added “Stalwart Address Book” source" in caplog.text and "account b, book c1" in caplog.text
    assert not any(secret in caplog.text for secret in SECRETS)
    status, text = page(client, f"/ui/src/{source.id}")
    assert status == 200 and "Source “Contacts” added: 1 entry." in text
    assert "<b>Stalwart Address Book</b>" in text and f"lab ({URL})" in text
    assert "Alice Martin (alice@example.test)" in text and "<th>Address Book:</th><td>Contacts</td>" in text
    assert "Read Stalwart Again" in text and "Read CUCM Again" not in text and 'type="file"' not in text
    assert "up to date: read from Stalwart every 10 minutes" in text and "Bob Durand" in text
    assert '<option value="stalwart">Stalwart Address Books</option>' in text
    assert "Stalwart Address Book, 1 contact" in page(client, f"/ui/s/{key}")[1]  # “Association”


def test_a_book_must_still_be_shared_when_it_is_added(lab):
    client, state, admin, fake = lab
    read_books(state)

    def add(book, token=None):
        response = post(client, admin, "/ui/n/33140000101/src/new", token, kind="stalwart", book=book, name="Mon carnet")
        return response.status_code, html.unescape(response.text)

    status, text = add("")
    assert status == 400 and "Choose the source's address book." in text
    for bad in ("lab|b|nope", "lab|b", "other|b|c1", "lab|w|c5", "lab|b|c1|x"):
        status, text = add(bad)
        assert status == 400 and "This address book is no longer shared with Cisco PDM" in text, bad
        assert 'value="Mon carnet"' in text  # the form is shown again, as typed
    server(state).discovery.books.clear()  # the owner stopped sharing it since the page was shown
    status, text = add("lab|b|c1")
    assert status == 400 and "This address book is no longer shared" in text and "No address book is shared" in text
    assert state.store.sources() == []


def test_a_book_is_added_once_whatever_the_clicks(lab):
    client, state, admin, _ = lab
    read_books(state)
    token = new_form(admin)
    for _ in range(2):
        response = post(client, admin, "/ui/n/33140000101/src/new", token, kind="stalwart", book="lab|b|c1")
        assert response.status_code == 303
    assert len(state.store.sources("+33140000101")) == 1


def test_a_book_stalwart_cannot_read_now_is_added_and_filled_later(lab):
    client, state, admin, fake = lab
    read_books(state)
    fake.status_next = [(503, {"type": "about:blank"}, {})]
    done = post(client, admin, "/ui/n/33140000101/src/new", kind="stalwart", book="lab|b|c1")
    (source,) = state.store.sources("+33140000101")
    assert done.status_code == 303 and source.contacts == 0 and source.status == "error"
    text = page(client, f"/ui/src/{source.id}")[1]
    assert "Stalwart could not be read now" in text and "it will be filled at the next reading" in text
    assert "in error" in text and "Source “Contacts” added" not in text


def test_a_book_slower_than_the_page_goes_on(lab, monkeypatch):
    client, state, admin, _ = lab
    from ciscopdm.web import views

    read_books(state)
    monkeypatch.setattr(views, "REFRESH_WAIT_SECONDS", 0.05)

    async def slow(source_id):
        await asyncio.sleep(1)

    monkeypatch.setattr(state.stalwart, "fill", slow)
    post(client, admin, "/ui/n/33140000101/src/new", kind="stalwart", book="lab|b|c1")
    (source,) = state.store.sources("+33140000101")
    text = page(client, f"/ui/src/{source.id}")[1]
    assert "Stalwart is not answering yet: the reading of the address book goes on" in text and "not read yet" in text


def test_read_stalwart_again_wakes_its_servers_job(lab):
    client, state, admin, _ = lab
    sid = state.store.add_source("+33140000101", "stalwart", "Carnet", settings=book_settings("lab", "b", "c1"))

    def refresh():
        response = post(client, admin, f"/ui/src/{sid}/refresh")
        assert response.status_code == 303 and response.headers["location"] == f"{BASE}/src/{sid}"
        return page(client, f"/ui/src/{sid}")[1]

    assert "Stalwart is being read again now" in refresh() and server(state).wake.is_set()
    server(state).ran_at = time.monotonic()
    assert "Stalwart was read again less than a minute ago" in refresh()
    server(state).paused = True
    text = refresh()
    assert "Stalwart “lab” refuses Cisco PDM's connection (cisco-pdm@example.test)" in text
    assert "its app password was refused" in text
    assert ("Save a new app password on the server's page (System > Stalwart Servers): "
            "that lifts this pause.") in text
    assert "cisco-pdm stalwart reset" not in text and "stalwart_lab" not in text  # no command, no secret file
    other = state.store.add_source("+33140000101", "stalwart", "Ailleurs", settings=book_settings("gone", "b", "c1"))
    response = post(client, admin, f"/ui/src/{other}/refresh")
    text = page(client, f"/ui/src/{other}")[1]
    assert response.status_code == 303
    assert "The Stalwart server “gone” of this source no longer exists in Cisco PDM (System > Stalwart Servers)" in text
    assert "gone: no longer exists in Cisco PDM (System > Stalwart Servers)" in text
    assert "<th>Address Book:</th><td>?</td>" in text and "[[stalwart]]" not in text
    state.stalwart = None  # when Cisco PDM cannot build Stalwart clients, it knows no server
    post(client, admin, f"/ui/src/{sid}/refresh")
    assert "“lab” of this source no longer exists in Cisco PDM" in page(client, f"/ui/src/{sid}")[1]


def test_a_book_source_is_renamed_never_given_a_file_and_deleted_after_a_question(lab):
    client, state, admin, _ = lab
    read_books(state)
    post(client, admin, "/ui/n/33140000101/src/new", kind="stalwart", book="lab|b|c1")
    (source,) = state.store.sources("+33140000101")
    assert post(client, admin, f"/ui/src/{source.id}/save", name="Les contacts d'Alice").status_code == 303
    assert state.store.source(source.id).label == "Les contacts d'Alice"
    assert state.store.source(source.id).settings == source.settings  # still the same book
    asked = html.unescape(post(client, admin, f"/ui/src/{source.id}/delete").text)
    assert "The address book stays in Stalwart: adding it again as a source brings its contacts back." in asked
    assert "imported again" not in asked


# ----- “Stalwart Address Books” -------------------------------------------------------------------


def test_the_books_page_lists_owners_and_books_read_only(lab):
    """An information page: what each server shares with Cisco PDM, and nothing to change there (the one
    button, “Refresh”, reads Stalwart again). Nothing of CUCM is read for it."""
    client, state, admin, fake = lab
    fake.accounts["z"] = {"name": "broken@example.test", "description": "", "read_only": True, "fail": "serverFail",
                          "books": {"c9": {"name": "?", "rights": {"mayRead": True}, "cards": []}}}
    status, text = page(client, "/ui/stalwart")  # never read yet: read now (Stalwart only)
    assert status == 200 and state.axl.reads == 0
    assert "4 address books shared with Cisco PDM read-only" in text
    assert "<legend>Stalwart “lab”</legend>" in text and f"<td>{URL}</td>" in text
    assert "<b>cisco-pdm@example.test</b>" in text and "not yet" not in text.split("Read from Stalwart")[1][:80]
    grid = text[text.index("Address Books Shared with Cisco PDM"):text.index("Address Books Cisco PDM Does Not Read")]
    assert grid.index("alice@example.test") < grid.index("david.lee") < grid.index("nobody@example.test")
    columns = grid.replace('<span class="sort-asc"></span>', "")
    assert "Owner</th><th>Address Book</th><th>Used By</th></tr>" in columns  # no other column
    assert grid.count("no source") == 4
    raw = client.get("/ui/stalwart").text
    assert "/stalwart/link" not in raw and 'name="userid"' not in raw and ">Link<" not in raw and "Link to a CUCM User" not in raw
    # The page's own forms: “Refresh” only (the others are the frame's: the header's, Related Links).
    assert re.findall(r'<form method="post" action="([^"]+)"', raw) == [f"{BASE}/logout", f"{BASE}/stalwart/refresh"]
    content = raw[raw.index('id="refreshform"'):]
    assert content.count("<input ") == 2 and "<textarea" not in content  # its csrf and form token: nothing to type
    assert "Personal Directories" not in raw and '<option value="servers" selected>' in raw
    refused = text[text.index("Address Books Cisco PDM Does Not Read"):]
    assert "writer@example.test" in refused and "Écrit" in refused and "more rights than reading" in refused
    assert "Cisco PDM may also write there" in refused and "mayWrite" not in refused  # the rights in words
    assert "Owners Not Read:" in text and "broken@example.test" not in grid and "z: " in text
    assert "Share an Address Book with Cisco PDM" in text and "allowDirectoryQueries" in text
    assert "Account > Address Books > the address book > Sharing" in text
    assert "They choose Cisco PDM's account, “cisco-pdm@example.test”, as “Read only”" in text
    assert "add it as a source of an additional directory (“Add a New Source” on the directory's page)" in text
    assert " style=" not in raw


def test_the_books_page_says_which_sources_read_each_book(lab):
    client, state, admin, _ = lab
    read_books(state)
    key = state.store.add_shared("Perso")
    sid = state.store.add_source(key, "stalwart", "Contacts d'Alice", settings=book_settings("lab", "b", "c1"))
    text = page(client, "/ui/stalwart")[1]
    assert f'<a href="{BASE}/src/{sid}">Contacts d\'Alice</a> in' in text and f"Perso ({key})" in text
    assert "(0 entries)" in text


def test_the_books_page_needs_no_axl(lab):
    client, state, _, _ = lab
    state.axl = None  # no AXL access at all: the page is the same
    status, text = page(client, "/ui/stalwart")
    assert status == 200 and "4 address books shared with Cisco PDM read-only" in text
    assert "Alice Martin" in text and "CUCM" not in text.split("<legend>")[1]


def test_the_books_page_when_stalwart_refuses_cisco_pdm_or_fails(lab):
    client, state, _, fake = lab
    read_books(state)
    server(state).error, server(state).paused = "HTTP 401", True
    text = page(client, "/ui/stalwart")[1]
    assert "refuses Cisco PDM's connection" in text and "on the server's page (System > Stalwart Servers)" in text
    assert f'<a href="{BASE}/stalwart/servers/lab">Stalwart Server “lab”</a>' in text  # where to fix it
    assert "cisco-pdm stalwart reset" not in text
    server(state).paused = False
    text = page(client, "/ui/stalwart")[1]
    assert "Last Error:" in text and "HTTP 401" in text and "the one from the previous read" in text


def test_the_books_page_when_stalwart_was_never_read(lab):
    client, state, _, fake = lab
    fake.status_next = [(503, {"type": "about:blank"}, {})]
    text = page(client, "/ui/stalwart")[1]
    assert "Cisco PDM has not been able to read this server yet." in text and "the server is busy" in text
    assert state.axl.reads == 0  # never anything of CUCM


def test_refresh_reads_the_books_again(lab):
    client, state, admin, fake = lab
    token = new_form(admin)
    done = post(client, admin, "/ui/stalwart/refresh", token)
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/stalwart"
    assert "Stalwart “lab” read again: 4 address books shared" in page(client, "/ui/stalwart")[1]
    again = post(client, admin, "/ui/stalwart/refresh", token)  # the same form twice: once
    assert again.status_code == 303 and "read again:" not in page(client, "/ui/stalwart")[1]
    server(state).tried_at = -float("inf")
    fake.status_next = [(503, {"type": "about:blank"}, {})]
    post(client, admin, "/ui/stalwart/refresh")
    text = page(client, "/ui/stalwart")[1]
    assert "The reading of Stalwart “lab” failed" in text and "busy" in text
    assert "Alice Martin" in text  # the last good list stays
    assert client.post("/ui/stalwart/refresh", data={"csrf": "nope"}, headers=ORIGIN).status_code == 403
    other = client.post("/ui/stalwart/refresh", data={"csrf": csrf_of(admin), "form": new_form(admin)},
                        headers={"Origin": "https://evil.example"})
    assert other.status_code == 403


def test_link_is_no_longer_served(lab, caplog):
    """“Link to a CUCM User” was removed with the personal directories: its form posts nowhere."""
    client, state, admin, _ = lab
    read_books(state)
    with caplog.at_level(logging.DEBUG):
        response = post(client, admin, "/ui/stalwart/link", server="lab", account="t", book="c2", userid="dlee")
    assert response.status_code == 404
    assert state.store.sources() == [] and state.store.directories() == []
    assert client.get("/ui/stalwart/link").status_code == 404


def test_the_whole_flow_never_logs_a_contact(lab, caplog):
    client, state, admin, fake = lab
    key = state.store.add_shared("Perso")
    with caplog.at_level(logging.DEBUG):
        page(client, "/ui/stalwart")
        post(client, admin, f"/ui/s/{key}/src/new", kind="stalwart", book="lab|t|c2")
        post(client, admin, "/ui/n/33140000101/src/new", kind="stalwart", book="lab|b|c1")
        sid = state.store.sources("+33140000101")[0].id
        post(client, admin, f"/ui/src/{sid}/refresh")
        post(client, admin, f"/ui/src/{sid}/save", name="Renommé")
        post(client, admin, "/ui/stalwart/refresh")
        del fake.accounts["t"]["books"]["c2"]  # the owner stopped sharing it
        asyncio.run(state.stalwart.refresh("lab"))
        post(client, admin, f"/ui/src/{sid}/delete", confirm="1")
        post(client, admin, f"/ui/s/{key}/delete", confirm="1")
    assert caplog.records and not any(secret in caplog.text for secret in SECRETS)


def test_new_pages_have_no_inline_style_or_script(lab):
    client, state, admin, _ = lab
    read_books(state)
    key = state.store.add_shared("Perso")
    post(client, admin, f"/ui/s/{key}/src/new", kind="stalwart", book="lab|t|c2")
    sid = state.store.sources(key)[0].id
    for path in (f"/ui/s/{key}", f"/ui/s/{key}/src/new?kind=stalwart", f"/ui/src/{sid}", "/ui/stalwart"):
        text = client.get(path).text
        assert " style=" not in text and no_inline_script(text), path


def test_read_stalwart_again_during_a_pause_wakes_the_job_for_after_a_reset(lab):
    client, state, admin, _ = lab
    sid = state.store.add_source("+33140000101", "stalwart", "Carnet", settings=book_settings("lab", "b", "c1"))
    server(state).paused = True
    post(client, admin, f"/ui/src/{sid}/refresh")
    assert server(state).wake.is_set() and "If the pause was just lifted" in page(client, f"/ui/src/{sid}")[1]


def test_refresh_after_a_pause_wakes_the_job(lab):
    client, state, admin, _ = lab
    server(state).paused = True
    assert post(client, admin, "/ui/stalwart/refresh").status_code == 303
    assert not server(state).paused and server(state).wake.is_set()  # the sources are read at once
