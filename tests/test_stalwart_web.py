"""The config page's “Stalwart Address Book” source kind, and “Stalwart Address Books” (/ui/stalwart), a
read-only information page: the books shared with Cisco PDM and the sources that use them. The
Stalwart servers are those set on “Stalwart Servers” (in the database, with their app
passwords). Someone's contacts are never logged. (Moved here from tests/test_personal_web.py
when the personal directories and “Link” were removed.)"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from ciscoapps_client import pages, texts
from ciscoapps_client.reading import read

from ciscopdm.config import StalwartConfig
from ciscopdm.contacts import Contact
from ciscopdm.stalwart.sync import book_settings
from ciscopdm.store import DirectoryRow
from ciscopdm.web.linelist import line_rows
from tests.test_access import INV
from tests.test_stalwart import PASSWORD, URL, USER, FakeStalwart, card, make_client
from tests.test_users import FakeAxl
from ciscopdm.web import views
from tests.test_web import (  # noqa: F401 - web: a pytest fixture
    BASE,
    ORIGIN,
    csrf_of,
    login,
    new_form,
    no_inline_script,
    page,
    web,
)

SERVER = StalwartConfig("lab", URL, USER)
BOOKS = f"{BASE}/stalwart"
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


def books_menu(menus):
    """Is “Stalwart Address Book” in the Directory menu?"""
    return ("Stalwart Address Book", BOOKS) in menus["Directory"]


def said(client, path):
    """What the Status box of a page says, its lines one after the other."""
    return " ".join(line for _kind, line in page(client, path).status)


def choices(shown, name):
    """What a drop-down offers: {value: text}"""
    return {o.attrs["value"]: o.text for o in shown.root.first("select", id=name).all("option")}


def server(state):
    return state.stalwart.servers["lab"]


def read_books(state):
    asyncio.run(state.stalwart.discover("lab"))


# ----- the menu, the targets, the line directories -------------------------------------------


def test_the_menu_offers_stalwart_books_only_with_a_server(plain, monkeypatch):
    client, state, admin = plain
    menus = page(client, "/ui/n/").menus
    assert "personal" not in str(menus).lower()  # the personal directories were removed
    assert not books_menu(menus) and list(menus) == ["System", "Directory", "Help"]  # as in CUCM
    assert ("Stalwart Servers", f"{BASE}/stalwart/servers") in menus["System"]  # where to add one: always there

    def nothing_without_a_server():
        missing = page(client, "/ui/stalwart")
        assert missing.status_code == 404 and views.NO_STALWART in missing.root.text
        assert missing.related == [("servers", "Stalwart Servers")] and "secret" not in missing.html
        assert post(client, admin, "/ui/stalwart/refresh").status_code == 404
        assert post(client, admin, "/ui/stalwart/link", server="lab", account="b", book="c1",
                    userid="x").status_code == 404
        assert not books_menu(page(client, "/ui/n/").menus)

    nothing_without_a_server()
    # The service reads Stalwart (it has a way to build clients), but no server is set yet.
    follow_servers(state, monkeypatch, lambda cfg: make_client(FakeStalwart()))
    assert state.stalwart is not None and state.stalwart.servers == {}
    nothing_without_a_server()
    state.store.add_stalwart_server(SERVER, PASSWORD)
    asyncio.run(state.reload_stalwart())
    menus = page(client, "/ui/n/").menus
    assert books_menu(menus) and ("Stalwart Servers", f"{BASE}/stalwart/servers") in menus["System"]
    assert page(client, "/ui/stalwart").status_code == 200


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
    assert shared not in page(client, "/ui/n/").html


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
    assert "This additional directory was changed or deleted meanwhile: nothing was saved." in said(client, "/ui/s/")
    assert state.store.stalwart_sources() == []


def test_the_stalwart_kind_is_offered_only_with_a_server(plain, monkeypatch):
    client, state, admin = plain

    def not_offered():
        assert "stalwart" not in choices(page(client, "/ui/n/33140000101/src/new"), "kind")
        # Back to the first step.
        assert "stalwart" not in choices(page(client, "/ui/n/33140000101/src/new", kind="stalwart"), "kind")
        refused = post(client, admin, "/ui/n/33140000101/src/new", kind="stalwart", book="lab|b|c1")
        assert refused.status_code == 400 and read(refused).problems == {"kind": texts.required("Source Type")}
        assert state.store.sources() == []

    not_offered()
    follow_servers(state, monkeypatch, lambda cfg: make_client(FakeStalwart()))  # no server yet
    not_offered()
    state.store.add_stalwart_server(SERVER, PASSWORD)
    asyncio.run(state.reload_stalwart())
    assert choices(page(client, "/ui/n/33140000101/src/new"), "kind")["stalwart"] == "Stalwart Address Book"


def test_add_a_book_as_a_source(lab, caplog):
    client, state, admin, fake = lab
    key = state.store.add_shared("Perso")
    assert choices(page(client, f"/ui/s/{key}/src/new"), "kind")["stalwart"] == "Stalwart Address Book"
    shown = page(client, f"/ui/s/{key}/src/new", kind="stalwart")  # never read yet: read now
    assert shown.status_code == 200 and server(state).discovery is not None and "AddressBook/get" in fake.calls
    offered = choices(shown, "book")
    assert offered["lab|b|c1"] == "Alice Martin (alice@example.test): “Contacts” on lab"
    assert "lab|w|c5" not in offered  # shared with more rights: not offered
    assert "(empty: the address book's name)" in shown.root.text
    assert "for one person's address book, subscribe only that person's phones" in shown.root.text
    with caplog.at_level(logging.DEBUG, logger="ciscopdm"):
        done = post(client, admin, f"/ui/s/{key}/src/new", kind="stalwart", book="lab|b|c1", name="")
    (source,) = state.store.sources(key)
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/src/{source.id}"
    assert (source.kind, source.label, source.owner, source.contacts, source.status) == (
        "stalwart", "Contacts", "gbernard", 1, "ok")
    assert source.settings == book_settings("lab", "b", "c1", "alice@example.test")
    assert "added “Stalwart Address Book” source" in caplog.text and "account b, book c1" in caplog.text
    assert not any(secret in caplog.text for secret in SECRETS)
    shown = page(client, f"/ui/src/{source.id}")
    assert shown.status == [("info", texts.ADDED)] and shown.root.first("input", type="file") is None
    assert [n.text for n in shown.root.all(class_="content-form-button")] == ["Read Stalwart Again"]
    values = shown.values
    assert values["Source Type"] == "Stalwart Address Book" and values["Server"] == f"lab ({URL})"
    assert values["Owner"] == "Alice Martin (alice@example.test)" and values["Address Book"] == "Contacts"
    assert values["Contacts"] == "1" and "read from Stalwart every 10 minutes" in values["State"]
    assert "Bob Durand" in shown.root.text and ("stalwart", "Stalwart Address Books") in shown.related
    assert "Stalwart Address Book, 1 contact" in page(client, f"/ui/s/{key}").root.text  # “Association”


def test_a_book_must_still_be_shared_when_it_is_added(lab):
    client, state, admin, fake = lab
    read_books(state)

    def add(book, token=None):
        response = post(client, admin, "/ui/n/33140000101/src/new", token, kind="stalwart", book=book, name="Mon carnet")
        shown = read(response)
        assert shown.root.first("input", id="name") is None or shown.values["Source Name"] == "Mon carnet"  # as typed
        return response.status_code, " ".join([*shown.problems.values(), *(line for _, line in shown.status)]), shown

    status, text, _ = add("")
    assert status == 400 and texts.required("Address Book") in text
    for bad in ("lab|b|nope", "lab|b", "other|b|c1", "lab|w|c5", "lab|b|c1|x"):
        status, text, _ = add(bad)
        assert status == 400 and "This address book is no longer shared with Cisco PDM" in text, bad
    server(state).discovery.books.clear()  # the owner stopped sharing it since the page was shown
    status, text, shown = add("lab|b|c1")
    assert status == 400 and "This address book is no longer shared" in text
    assert shown.values["Address Book"] == views.NO_BOOK and shown.toolbar == []  # nothing to save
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
    text = said(client, f"/ui/src/{source.id}")
    assert "Stalwart could not be read now" in text and "it will be filled at the next reading" in text
    assert "in error" in page(client, f"/ui/src/{source.id}").values["State"]


def test_a_book_slower_than_the_page_goes_on(lab, monkeypatch):
    client, state, admin, _ = lab
    read_books(state)
    monkeypatch.setattr(pages, "WAIT_SECONDS", 0.05)

    async def slow(source_id):
        await asyncio.sleep(1)

    monkeypatch.setattr(state.stalwart, "fill", slow)
    post(client, admin, "/ui/n/33140000101/src/new", kind="stalwart", book="lab|b|c1")
    (source,) = state.store.sources("+33140000101")
    shown = page(client, f"/ui/src/{source.id}")
    assert ("warning", views.BOOK_BUSY) in shown.status and "not read yet" in shown.values["State"]


def test_read_stalwart_again_wakes_its_servers_job(lab):
    client, state, admin, _ = lab
    sid = state.store.add_source("+33140000101", "stalwart", "Carnet", settings=book_settings("lab", "b", "c1"))

    def refresh():
        response = post(client, admin, f"/ui/src/{sid}/refresh")
        assert response.status_code == 303 and response.headers["location"] == f"{BASE}/src/{sid}"
        return page(client, f"/ui/src/{sid}").root.text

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
    shown = page(client, f"/ui/src/{other}")
    assert response.status_code == 303
    assert ("The Stalwart server “gone” of this source no longer exists in Cisco PDM (System > Stalwart Servers)"
            in shown.root.text)
    assert "no longer exists in Cisco PDM" in shown.values["Server"] and shown.values["Address Book"] == "?"
    state.stalwart = None  # when Cisco PDM cannot build Stalwart clients, it knows no server
    post(client, admin, f"/ui/src/{sid}/refresh")
    assert "“lab” of this source no longer exists in Cisco PDM" in said(client, f"/ui/src/{sid}")


def test_a_book_source_is_renamed_never_given_a_file_and_deleted_after_a_question(lab):
    client, state, admin, _ = lab
    read_books(state)
    post(client, admin, "/ui/n/33140000101/src/new", kind="stalwart", book="lab|b|c1")
    (source,) = state.store.sources("+33140000101")
    assert post(client, admin, f"/ui/src/{source.id}/save", name="Les contacts d'Alice").status_code == 303
    assert state.store.source(source.id).label == "Les contacts d'Alice"
    assert state.store.source(source.id).settings == source.settings  # still the same book
    asked = page(client, f"/ui/src/{source.id}/delete")
    assert "The address book stays in Stalwart: added again as a source, it gives them back." in asked.root.text
    assert "imported again" not in asked.root.text and state.store.source(source.id) is not None
    assert asked.press(client, "Delete", headers=ORIGIN).status_code == 303
    assert state.store.source(source.id) is None


# ----- “Stalwart Address Books” -------------------------------------------------------------------


def test_the_books_page_lists_owners_and_books_read_only(lab):
    """An information page: what each server shares with Cisco PDM, and nothing to change there (the one
    button, “Refresh”, reads Stalwart again). Nothing of CUCM is read for it."""
    client, state, admin, fake = lab
    fake.accounts["z"] = {"name": "broken@example.test", "description": "", "read_only": True, "fail": "serverFail",
                          "books": {"c9": {"name": "?", "rights": {"mayRead": True}, "cards": []}}}
    shown = page(client, "/ui/stalwart")  # never read yet: read now (Stalwart only)
    assert (shown.status_code, shown.title, shown.status) == (200, "Stalwart Address Books", [("info", texts.READY)])
    assert state.axl.reads == 0 and shown.toolbar == shown.bottom == ["Refresh"]
    values = shown.values
    assert (values["Server"], values["Cisco PDM's Account"]) == (URL, "cisco-pdm@example.test")
    assert "not yet" not in values["Read from Stalwart"]
    shared = shown.groups["Stalwart “lab”"]
    assert [th.text for th in shared.all("th")] == ["Owner", "Address Book", "Used By"]  # no other column
    grid = shared.first("table", class_="content-grid")
    rows = [[td.text for td in tr.all("td")] for tr in grid.all("tr") if tr.all("td")]
    assert [row[0].split(" (")[0] for row in rows] == ["Alice Martin", "david.lee@example.test", "nobody@example.test",
                                                       "shared@example.test"]
    assert {row[2] for row in rows} == {"no source"}
    # The page's own form: “Refresh” only, with its two tokens, and nothing to type.
    assert "/stalwart/link" not in shown.html and shown.root.first("textarea") is None
    posts = [form for form in shown.root.all("form", method="post") if form.attrs["action"].startswith(BOOKS)]
    assert {form.attrs["action"] for form in posts} == {f"{BOOKS}/refresh"}
    assert all({n.attrs["type"] for n in form.all("input")} == {"hidden"} for form in posts)
    assert shown.related == [("servers", "Stalwart Servers")]
    (refused,) = [g for legend, g in shown.groups.items() if legend.startswith("Address Books Cisco PDM Does Not Read")]
    assert "writer@example.test" in refused.text and "Écrit" in refused.text and "more rights than reading" in refused.text
    assert "Cisco PDM may also write there" in refused.text and "mayWrite" not in refused.text  # the rights in words
    assert "z: " in values["Owners Not Read"] and "broken@example.test" not in grid.text
    assert " style=" not in shown.html
    # How an owner shares a book is in the page's help.
    topic = page(client, "/ui/help/stalwart-books").root.text
    assert "Account > Address Books > the address book > Sharing" in topic and "Read only" in topic
    assert "allowDirectoryQueries" in topic


def test_the_books_page_says_which_sources_read_each_book(lab):
    client, state, admin, _ = lab
    read_books(state)
    key = state.store.add_shared("Perso")
    sid = state.store.add_source(key, "stalwart", "Contacts d'Alice", settings=book_settings("lab", "b", "c1"))
    shown = page(client, "/ui/stalwart")
    (link,) = [a for a in shown.root.all("a", href=f"{BASE}/src/{sid}")]
    assert "Contacts d'Alice" in link.text
    assert f"Perso ({key})" in link.parent.text and "0 entries" in link.parent.text


def test_the_books_page_needs_no_axl(lab):
    client, state, _, _ = lab
    state.axl = None  # no AXL access at all: the page is the same
    shown = page(client, "/ui/stalwart")
    assert shown.status_code == 200 and len(shown.groups["Stalwart “lab”"].first("table", class_="content-grid").all("tr")) == 5
    assert "Alice Martin" in shown.root.text and shown.status == [("info", texts.READY)]


def test_the_books_page_when_stalwart_refuses_cisco_pdm_or_fails(lab):
    client, state, _, fake = lab
    read_books(state)
    server(state).error, server(state).paused = "HTTP 401", True
    shown = page(client, "/ui/stalwart")
    assert shown.values["Connection"] == views.STALWART_PAUSED.format(name="lab", user=USER)
    assert shown.link(URL) == f"{BASE}/stalwart/servers/lab"  # where to fix it
    assert "cisco-pdm stalwart reset" not in shown.html
    server(state).paused = False
    shown = page(client, "/ui/stalwart")
    assert "HTTP 401" in shown.values["Last Error"] and "Alice Martin" in shown.root.text  # the previous read's list


def test_the_books_page_when_stalwart_was_never_read(lab):
    client, state, _, fake = lab
    fake.status_next = [(503, {"type": "about:blank"}, {})]
    shown = page(client, "/ui/stalwart")
    assert "not yet" in shown.values["Read from Stalwart"] and "the server is busy" in shown.values["Last Error"]
    assert state.axl.reads == 0  # never anything of CUCM


def test_refresh_reads_the_books_again(lab):
    client, state, admin, fake = lab
    token = new_form(admin)
    done = post(client, admin, "/ui/stalwart/refresh", token)
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/stalwart"
    assert "Stalwart “lab” read again: 4 address books shared" in said(client, "/ui/stalwart")
    again = post(client, admin, "/ui/stalwart/refresh", token)  # the same form twice: once
    assert again.status_code == 303 and "read again:" not in said(client, "/ui/stalwart")
    server(state).tried_at = -float("inf")
    fake.status_next = [(503, {"type": "about:blank"}, {})]
    post(client, admin, "/ui/stalwart/refresh")
    text = page(client, "/ui/stalwart").root.text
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
        for path in (f"/ui/src/{sid}/delete", f"/ui/s/{key}/delete"):
            assert page(client, path).press(client, "Delete", headers=ORIGIN).status_code == 303
    assert state.store.sources() == [] and state.store.shared_directories() == []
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
    assert server(state).wake.is_set() and "If the pause was just lifted" in said(client, f"/ui/src/{sid}")


def test_refresh_after_a_pause_wakes_the_job(lab):
    client, state, admin, _ = lab
    server(state).paused = True
    assert post(client, admin, "/ui/stalwart/refresh").status_code == 303
    assert not server(state).paused and server(state).wake.is_set()  # the sources are read at once
