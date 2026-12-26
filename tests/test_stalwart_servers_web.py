"""“Stalwart Servers” (System > Stalwart Servers, /ui/stalwart/servers): the Stalwart servers
Cisco PDM reads, set on the config page with Cisco PDM's account and its app password, kept in the
database (no secret file). The service follows them at once. The app password is never shown back
(not even in a form refused for another field), never logged: every response and every log record
of these tests is searched for it."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from ciscoapps_client import lists, pages, texts
from ciscoapps_client.reading import read

from ciscopdm.config import StalwartConfig
from ciscopdm.contacts import Contact
from ciscopdm.stalwart.client import JmapClient, check_app_password
from ciscopdm.stalwart.sync import book_settings
from ciscopdm.web import views
from tests.test_stalwart_web import BOOKS, SECRETS, Axl, accounts, books_menu, follow_servers, post
from tests.test_stalwart import PASSWORD, URL, USER, FakeStalwart
from tests.test_web import (  # noqa: F401 - web: a pytest fixture
    BASE,
    LOGIN,
    ORIGIN,
    csrf_of,
    login,
    new_form,
    no_inline_script,
    page,
    web,
)

SERVER = StalwartConfig("lab", URL, USER)
OTHER = "app_" + "b" * 36  # another app password (Stalwart's alphabet)
PASSWORDS = (PASSWORD, OTHER)  # never in a page or a log
OLD = "2026-01-01T00:00:00+00:00"  # "a while ago": the store's times have one-second steps
PAGE = "/ui/stalwart/servers/lab"


@pytest.fixture
def bare(web, monkeypatch, caplog):  # noqa: F811
    """The config page, logged in, while Cisco PDM cannot build Stalwart clients (state.stalwart
    is None). Every response is kept, and searched for the app passwords at the end, as is the log."""
    client, state, _, admin = web
    state.axl = Axl()
    caplog.set_level(logging.DEBUG)
    seen = []
    real = client.request

    def request(*args, **kwargs):
        response = real(*args, **kwargs)
        seen.append(response)
        return response

    monkeypatch.setattr(client, "request", request)
    login(client)
    yield SimpleNamespace(client=client, state=state, admin=admin, store=state.store)
    assert seen
    for response in seen:
        shown = response.text + "".join(f"{k}: {v}\n" for k, v in response.headers.items())
        assert not any(p in shown for p in PASSWORDS), response.request.url
    records = [r for when in ("setup", "call", "teardown") for r in caplog.get_records(when)]  # every phase
    assert records
    for record in records:
        logged = record.getMessage() + repr(record.args) + (record.exc_text or "")
        assert not any(p in logged for p in PASSWORDS), f"an app password in a {record.levelname} of {record.name}"


@pytest.fixture
def lab(bare, monkeypatch, tmp_path):
    """As `bare`, in a service that reads Stalwart (no server yet): its clients log in to a
    FakeStalwart with the account and the app password saved on “Stalwart Servers”, and
    share the pause after refused logins (a file next to the database)."""
    fake = FakeStalwart()
    fake.accounts = accounts()
    pause = tmp_path / "stalwart-pause.json"
    made = []

    def make(cfg):  # as cli.stalwart_client: the app password from the database
        made.append(cfg)
        password = check_app_password(bare.store.secret(cfg.secret) or "", cfg.secret)
        return JmapClient(cfg.url, cfg.user, password, transport=fake.transport(), pause_file=pause)

    started = follow_servers(bare.state, monkeypatch, make, pause)
    assert started == [] and bare.state.stalwart.servers == {}
    return SimpleNamespace(**vars(bare), fake=fake, pause=pause, made=made, started=started)


def add_server(t, cfg=SERVER, password=PASSWORD):
    """A server saved a while ago by gbernard, as the service follows it."""
    t.store.add_stalwart_server(cfg, password, by="gbernard")
    with t.store._write(bump=False) as db:
        db.execute("UPDATE secret SET set_at = ?", (OLD,))
        db.execute("UPDATE stalwart_server SET created_at = ?, updated_at = ?", (OLD, OLD))
    if t.state.stalwart is not None:
        asyncio.run(t.state.reload_stalwart())


def fields(**changes):
    """“Add New”'s form."""
    return {"name": "lab", "url": URL, "user": USER, "password": PASSWORD, "minutes": "10", **changes}


def save_fields(rev=0, **changes):
    """A server page's form: the password field empty keeps the stored one."""
    return {"url": URL, "user": USER, "password": "", "minutes": "10", "revision": str(rev), **changes}


def status_box(t, path=PAGE):
    """What the Status box of a page says (what the last action said), its lines one after the other."""
    return " ".join(line for _kind, line in page(t.client, path).status)


def password_input(shown):
    return shown.root.first("input", id="password").attrs


def hidden(shown, name):
    return dict(shown.form("pageform")[2]).get(name)


def error_of(response):
    """The one red line of the Status box."""
    (line,) = [line for kind, line in read(response).status if kind == "error"]
    return line


# ----- the menu, the list -------------------------------------------------------------------


def test_the_system_menu_always_offers_the_stalwart_servers(bare):
    t = bare
    menus = page(t.client, "/ui/n/").menus
    assert "Administrators" not in str(menus)  # cisco-apps'
    assert ("Stalwart Servers", f"{BASE}/stalwart/servers") in menus["System"] and not books_menu(menus)
    shown = page(t.client, "/ui/stalwart/servers")
    assert (shown.status_code, shown.title, shown.rows) == (200, "Find and List Stalwart Servers", [])
    assert shown.empty == "No Stalwart server yet." and shown.toolbar == shown.bottom == ["Add New"]
    assert shown.link("Add New") == f"{BASE}/stalwart/servers/new"
    assert t.client.get("/ui/stalwart/servers/").headers["location"] == f"{BASE}/stalwart/servers"
    assert t.client.get("/ui/go?to=servers").headers["location"] == f"{BASE}/stalwart/servers"


def test_the_server_pages_are_for_admins_over_https_only(web):  # noqa: F811
    client, *_ = web
    for path in ("/ui/stalwart/servers", "/ui/stalwart/servers/new", PAGE):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == LOGIN, path
        assert client.get(path, headers={"X-Cisco-Pdm-Https": ""}).status_code == 403
    assert client.post("/ui/stalwart/servers/new", data=fields(), headers=ORIGIN).status_code == 303  # to the login


def test_the_list_of_servers_and_its_search(lab):
    t = lab
    add_server(t)
    add_server(t, StalwartConfig("mail-2", "https://mail2.example.test", "pd2@example.test", refresh_seconds=3600),
               OTHER)
    t.store.add_source("+33140000101", "stalwart", "Équipe", settings=book_settings("lab", "x", "c3"))
    asyncio.run(t.state.stalwart.discover("lab"))
    shown = page(t.client, "/ui/stalwart/servers")
    assert shown.headings == ["Name", "Address", "Cisco PDM Account", "Read Interval", "State", "Address Books", "Sources"]
    lab_row, mail_row = shown.rows
    assert lab_row[:4] == ["lab", URL, USER, "10 min"] and lab_row[4].startswith("read ")
    assert lab_row[5:] == ["4", "1"]  # books, sources
    assert mail_row == ["mail-2", "https://mail2.example.test", "pd2@example.test", "60 min", "never read", "", "0"]
    assert shown.link("lab") == f"{BASE}/stalwart/servers/lab"

    def found(**params):
        return [row[0] for row in page(t.client, "/ui/stalwart/servers", **params).rows]

    assert found(field="url", op="contains", q="MAIL2") == ["mail-2"]
    assert found(field="user", op="begins", q="cisco-pdm") == ["lab"]
    assert found(field="nope", op="begins", q="mail") == ["mail-2"]  # by name
    assert found(field="name", op="ends", q="b") == ["lab"]
    assert page(t.client, "/ui/stalwart/servers", q="zzz").status == [("info", texts.records_found(0))]


def test_the_list_says_a_pause_or_an_error(lab):
    t = lab
    add_server(t)
    server = t.state.stalwart.servers["lab"]
    server.error, server.paused = "HTTP 401", True
    (row,) = page(t.client, "/ui/stalwart/servers").rows
    assert row[4].endswith("paused: Stalwart refuses the app password")
    server.paused, server.read_at = False, 1_700_000_000.0
    (row,) = page(t.client, "/ui/stalwart/servers").rows
    assert row[4].endswith("in error")
    # Why, and what was read before: on the server's own page.
    values = page(t.client, PAGE).values
    assert "HTTP 401" in values["State"] and values["Last Successful Read"].startswith("2023-11-14")


# ----- “Add New” ------------------------------------------------------------------------


def test_add_a_server_the_service_follows_it_and_tests_it(lab, caplog):
    t = lab
    shown = page(t.client, "/ui/stalwart/servers/new")
    assert (shown.status_code, shown.title, shown.toolbar) == (200, "Stalwart Server Configuration", ["Save"])
    assert shown.values["Name"] == "" and shown.values["Refresh Interval (minutes)"] == "10"
    field = password_input(shown)
    assert (field["type"], field["autocomplete"], field["aria-required"]) == ("password", "new-password", "true")
    assert not field.get("value") and "Account > Credentials > App Passwords" in page(
        t.client, "/ui/help/stalwart-servers").root.text
    assert shown.related == [("servers", "Back To Find/List")]
    with caplog.at_level(logging.INFO, logger="ciscopdm"):
        done = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(minutes="15"))
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/stalwart/servers/lab"
    row = t.store.stalwart_server("lab")
    assert row.config == StalwartConfig("lab", URL, USER, refresh_seconds=900) and row.rev == 0
    assert row.updated_by == "gbernard" and row.password_set_by == "gbernard" and row.password_set_at
    assert t.store.secret("stalwart_lab") == PASSWORD
    assert t.started == ["lab"] and list(t.state.stalwart.servers) == ["lab"]  # followed at once: its job started
    assert t.made == [row.config]  # one client, with the saved account and app password
    assert ("gbernard added Stalwart server lab: https://mail.example.test, account cisco-pdm@example.test, read every "
            "15 min") in caplog.text
    shown = page(t.client, PAGE)
    assert shown.status == [("info", texts.ADDED), ("info", (
        "Connection to Stalwart “lab” successful: Cisco PDM connects to it as cisco-pdm@example.test, and 4 address books "
        "are shared with it read-only."))]
    values = shown.values
    assert values["Account Seen by Stalwart"] == "cisco-pdm@example.test"
    assert values["Shared Address Books"] == "4 read-only" and shown.link("4 read-only") == BOOKS
    assert values["State"].startswith("read ") and values["State"].endswith(", then every 15 minutes")
    row_of_password = shown.root.first("input", id="password").parent.text
    assert "Set on " in row_of_password and " by gbernard" in row_of_password
    assert books_menu(shown.menus)  # now that there is a server
    assert shown.related == [("servers", "Back To Find/List"), ("stalwart", "Stalwart Address Books")]
    # The source kind too.
    kinds = page(t.client, "/ui/n/33140000101/src/new").root.first("select", id="kind")
    assert "Stalwart Address Book" in [o.text for o in kinds.all("option")]


NAME_RULE = "1 to 32 characters among a-z, 0-9 and “-”, starting with a letter or a digit"
URL_RULE = "It must be https://server or https://server:port, without a path or a user name"
USER_RULE = "It must be Cisco PDM's own account on this server"
PASSWORD_RULE = "An app password is “app_” followed by 36 characters"
MINUTES = "Refresh Interval (minutes)"


@pytest.mark.parametrize("changes, field, message", [
    ({"name": "Lab"}, "name", NAME_RULE),
    ({"name": ""}, "name", texts.required("Name")),
    ({"name": "-lab"}, "name", NAME_RULE),
    ({"name": "a" * 33}, "name", texts.too_long("Name", 32)),
    ({"name": "new"}, "name", "“new” is reserved: choose another one."),
    ({"url": "http://mail.example.test"}, "url", URL_RULE),
    ({"url": URL + "/jmap"}, "url", URL_RULE),
    ({"url": "https://cisco-pdm:x@mail.example.test"}, "url", URL_RULE),
    ({"url": "https://mail.example.test:0"}, "url", URL_RULE),
    ({"url": "https://mail.example.test:abc"}, "url", URL_RULE),
    ({"url": ""}, "url", texts.required("Address")),
    ({"user": ""}, "user", texts.required("Cisco PDM Account")),
    ({"user": "admin%alice@example.test"}, "user", "without a space, “:” or “%”"),
    ({"user": "cisco-pdm:x@example.test"}, "user", USER_RULE),
    ({"user": "cisco pdm@example.test"}, "user", USER_RULE),
    ({"minutes": "0"}, "minutes", texts.out_of_range(MINUTES, 1, 1440)),
    ({"minutes": "1441"}, "minutes", texts.out_of_range(MINUTES, 1, 1440)),
    ({"minutes": "dix"}, "minutes", texts.not_a_number(MINUTES)),
    ({"minutes": "-5"}, "minutes", texts.out_of_range(MINUTES, 1, 1440)),
    ({"minutes": ""}, "minutes", texts.required(MINUTES)),
    ({"password": ""}, "password", texts.required("App Password")),
    ({"password": "MotDePasseAD!"}, "password", PASSWORD_RULE),
    ({"password": PASSWORD.upper()}, "password", PASSWORD_RULE),
    ({"password": PASSWORD + "x"}, "password", "Account > Credentials > App Passwords."),
    ({"password": "app_" + "8" * 36}, "password", PASSWORD_RULE),
])
def test_a_new_server_is_refused_until_each_field_is_right(lab, changes, field, message):
    t = lab
    typed = fields(**changes)
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", **typed)
    shown = read(response)
    assert response.status_code == 400 and message in shown.problems[field] and shown.focus == field
    assert error_of(response).startswith("Add failed. ") and message in error_of(response)
    assert t.store.stalwart_servers() == [] and t.store.secret("stalwart_lab") is None and t.started == []
    for name in ("name", "url", "user", "minutes"):  # what was typed is shown again...
        assert shown.root.first("input", id=name).attrs["value"] == typed[name], name
    assert not password_input(shown).get("value")  # ...never the app password
    # One that was typed, and was right, must be typed again: the page says so.
    assert (shown.problems.get("password") == texts.NOT_KEPT) == (field != "password")


def test_every_problem_found_is_said_at_once(lab):
    t = lab
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(url="http://x", password="nope"))
    problems = read(response).problems
    assert response.status_code == 400 and set(problems) == {"url", "password"}
    assert URL_RULE in problems["url"] and PASSWORD_RULE in problems["password"]


def test_a_name_or_an_account_another_server_has_is_refused(lab, monkeypatch):
    t = lab
    add_server(t)
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(password=OTHER))
    assert response.status_code == 400 and read(response).problems["name"] == texts.not_unique("Name")
    response = post(t.client, t.admin, "/ui/stalwart/servers/new",
                    **fields(name="other", url="https://other.example.test", user=USER.upper(), password=OTHER))
    assert response.status_code == 400
    assert "The Stalwart server “lab” already connects with this account: an account serves only one server." in \
        read(response).problems["user"]
    assert [r.config.name for r in t.store.stalwart_servers()] == ["lab"] and t.store.secret("stalwart_lab") == PASSWORD
    real = t.store.add_stalwart_server

    def another_admin_first(cfg, password, by=None):  # the same name, a moment before
        real(StalwartConfig(cfg.name, "https://x.example.test", "someone@example.test"), OTHER, "dlee")
        return real(cfg, password, by)

    monkeypatch.setattr(t.store, "add_stalwart_server", another_admin_first)
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(name="mail", user="pd@example.test"))
    assert response.status_code == 409 and views.SERVER_TAKEN in error_of(response)
    assert read(response).problems == {"password": texts.NOT_KEPT}
    assert t.store.stalwart_server("mail").config.user == "someone@example.test"  # theirs, untouched
    assert t.store.secret("stalwart_mail") == OTHER


def test_a_form_without_all_its_fields_is_refused(lab):
    t = lab
    add_server(t)
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", name="mail", url=URL)
    assert response.status_code == 400 and t.started == ["lab"]
    response = post(t.client, t.admin, f"{PAGE}/save", url=URL, revision="0")
    assert response.status_code == 400 and t.store.stalwart_server("lab").rev == 0


def test_a_new_server_is_added_once_whatever_the_clicks(lab):
    t = lab
    token = new_form(t.admin)
    first = post(t.client, t.admin, "/ui/stalwart/servers/new", token, **fields())
    second = post(t.client, t.admin, "/ui/stalwart/servers/new", token, **fields())
    assert first.headers["location"] == f"{BASE}/stalwart/servers/lab"
    assert second.status_code == 303 and second.headers["location"] == f"{BASE}/stalwart/servers"
    assert len(t.store.stalwart_servers()) == 1 and t.started == ["lab"]
    refused = post(t.client, t.admin, "/ui/stalwart/servers/new", token, **fields(name="x", url="nope"))
    assert refused.status_code == 303  # a used form is not checked again either


def test_cisco_pdm_still_saves_servers_when_it_cannot_reach_stalwart(bare):
    t = bare
    done = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields())
    assert done.status_code == 303 and t.store.secret("stalwart_lab") == PASSWORD
    assert page(t.client, PAGE).status == [("warning", views.NO_CONNECTION), ("info", texts.ADDED)]
    shown = page(t.client, PAGE)
    assert shown.values["State"] == "never read (Cisco PDM does not connect to Stalwart from here)"
    assert not books_menu(shown.menus)  # nothing reads it here
    assert page(t.client, "/ui/stalwart/servers").rows[0][4:6] == ["never read", ""]
    assert post(t.client, t.admin, f"{PAGE}/test").status_code == 303
    assert views.NO_CONNECTION in status_box(t)
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(password=OTHER))
    assert done.status_code == 303 and t.store.secret("stalwart_lab") == OTHER
    assert page(t.client, PAGE).status == [("warning", views.NO_CONNECTION), ("info", texts.UPDATED)]


# ----- a server's page ------------------------------------------------------------------------------


def test_a_servers_page_never_shows_its_app_password(lab):
    t = lab
    add_server(t)
    shown = page(t.client, PAGE)
    assert shown.status_code == 200 and PASSWORD not in shown.html
    field = password_input(shown)
    assert (field["type"], field["autocomplete"]) == ("password", "new-password")
    assert not field.get("value")  # empty keeps the stored one
    about = shown.root.first("input", id="password").parent.text
    assert "Set on 2026-01-01" in about and " by gbernard" in about
    assert "Leave the field empty to keep the saved one; type a new one to replace it" in page(
        t.client, "/ui/help/stalwart-servers").root.text
    assert hidden(shown, "revision") == "0"
    assert shown.values["Name"] == "lab" and shown.root.first("input", id="name") is None  # fixed once added
    assert shown.values["Stalwart Address Book Sources"] == "no sources" and shown.values["State"].startswith("never read")
    assert shown.toolbar == shown.bottom == ["Save", "Delete", "Test Connection", "Add New"]
    assert shown.related == [("servers", "Back To Find/List"), ("stalwart", "Stalwart Address Books")]


def test_a_server_without_an_app_password_says_so(lab):
    t = lab
    add_server(t)
    with t.store._write(bump=False) as db:
        db.execute("DELETE FROM secret")
    assert "None is saved: Cisco PDM cannot connect." in page(t.client, PAGE).root.text
    # One can be saved, or the other settings alone.
    assert post(t.client, t.admin, f"{PAGE}/save", **save_fields(minutes="20")).status_code == 303


def test_save_keeps_the_app_password_when_empty_and_replaces_it_when_typed(lab, caplog):
    t = lab
    add_server(t)
    t.started.clear()
    caplog.set_level(logging.INFO, logger="ciscopdm")
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(minutes="20", name="other"))
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}{PAGE[3:]}"
    row = t.store.stalwart_server("lab")
    assert row.config.refresh_seconds == 1200 and row.rev == 1 and row.updated_by == "gbernard"
    assert t.store.secret("stalwart_lab") == PASSWORD and row.password_set_at == OLD  # kept
    assert [r.config.name for r in t.store.stalwart_servers()] == ["lab"]  # the name is fixed
    assert t.started == ["lab"]  # its job restarted, every 20 minutes
    assert ("gbernard changed Stalwart server lab (https://mail.example.test, account cisco-pdm@example.test): read "
            "every 20 min") in caplog.text
    assert page(t.client, PAGE).status == [("info", texts.UPDATED)]
    assert t.made == []  # nothing new to test: not read
    post(t.client, t.admin, f"{PAGE}/save", **save_fields(rev=1, minutes="20"))
    assert page(t.client, PAGE).status == [("info", texts.NO_CHANGE)] and t.store.stalwart_server("lab").rev == 1
    t.fake.password = OTHER  # replaced in Stalwart: the old one is refused now
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(rev=1, minutes="20", password=f"  {OTHER}\n"))
    assert done.status_code == 303
    row = t.store.stalwart_server("lab")
    assert t.store.secret("stalwart_lab") == OTHER and row.rev == 2  # without the white space around it
    assert row.password_set_at != OLD and row.password_set_by == "gbernard"
    text = status_box(t)
    assert texts.UPDATED in text
    assert "Connection to Stalwart “lab” successful" in text and len(t.made) == 1  # a new client, with it
    assert "gbernard changed Stalwart server lab" in caplog.text and "new app password" in caplog.text
    assert t.state.stalwart.servers["lab"].wake.is_set()  # its sources are read again now
    assert "Set on " in page(t.client, PAGE).root.first("input", id="password").parent.text


def test_a_new_app_password_ends_the_pause_after_refused_logins(lab, monkeypatch):
    t = lab
    t.fake.password = OTHER  # Stalwart has another app password than the one saved
    add_server(t)
    assert post(t.client, t.admin, f"{PAGE}/test").status_code == 303
    server = t.state.stalwart.servers["lab"]
    assert server.paused
    text = status_box(t)
    assert ("Stalwart “lab” refuses Cisco PDM's connection (cisco-pdm@example.test): its app password "
            "was refused.") in text and "server's page (System > Stalwart Servers): that lifts this pause" in text
    assert "Stalwart “lab” refuses Cisco PDM's connection" in page(t.client, PAGE).values["State"]
    sent = len(t.fake.requests)
    server.tried_at = -float("inf")
    post(t.client, t.admin, f"{PAGE}/test")  # while the pause holds, nothing is sent
    assert len(t.fake.requests) == sent and server.paused and "refuses Cisco PDM's connection" in status_box(t)
    seen = []
    real = t.state.stalwart.reconcile

    async def reconcile(configs, passwords=None):
        seen.append(dict(passwords or {}))
        return await real(configs, passwords)

    monkeypatch.setattr(t.state.stalwart, "reconcile", reconcile)
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(password=OTHER))
    assert done.status_code == 303
    assert seen and seen[0]["lab"] != OLD  # the service saw the new password at once
    server = t.state.stalwart.servers["lab"]
    assert not server.paused and server.error is None and server.discovery is not None
    assert server.wake.is_set()  # the job, paused for an hour, reads the sources now
    assert len(t.fake.requests) > sent
    assert "Connection to Stalwart “lab” successful" in status_box(t)


def test_a_changed_account_is_read_from_nothing_and_tested_at_once(lab):
    t = lab
    add_server(t)
    post(t.client, t.admin, f"{PAGE}/test")
    assert t.state.stalwart.servers["lab"].discovery is not None  # read with Cisco PDM's account a moment ago
    sent = len(t.fake.requests)
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(user="autre@example.test"))
    assert done.status_code == 303 and t.store.stalwart_server("lab").config.user == "autre@example.test"
    assert t.store.secret("stalwart_lab") == PASSWORD  # the app password stays
    server = t.state.stalwart.servers["lab"]
    assert server.discovery is None and server.paused  # tested at once: FakeStalwart knows Cisco PDM's account only
    assert "Stalwart “lab” refuses Cisco PDM's connection (autre@example.test)" in status_box(t)
    # One try for the new login; its job, woken for the new account, meets the pause and sends nothing.
    assert len(t.fake.requests) == sent + 1


def test_a_server_saved_meanwhile_is_not_overwritten_unseen(lab):
    t = lab
    add_server(t)
    t.store.update_stalwart_server(StalwartConfig("lab", URL, USER, refresh_seconds=1800), revision=0, by="dlee")
    response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(rev=0, minutes="20", password=OTHER))
    shown = read(response)
    assert response.status_code == 409
    assert error_of(response) == texts.changed_meanwhile("This Stalwart server", "dlee")
    assert shown.values["Refresh Interval (minutes)"] == "30"  # its values now
    assert hidden(shown, "revision") == "1" and shown.problems == {"password": texts.NOT_KEPT}
    row = t.store.stalwart_server("lab")
    assert row.config.refresh_seconds == 1800 and row.rev == 1 and t.store.secret("stalwart_lab") == PASSWORD
    response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(rev="x", minutes="20"))
    assert response.status_code == 409 and t.store.stalwart_server("lab").rev == 1  # a revision that is not one
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(rev=1, minutes="20"))
    assert done.status_code == 303 and t.store.stalwart_server("lab").config.refresh_seconds == 1200


def test_a_servers_settings_are_checked_as_a_new_ones(lab):
    t = lab
    add_server(t)
    add_server(t, StalwartConfig("mail-2", "https://mail2.example.test", "pd2@example.test"), OTHER)
    for changes, message in (
        ({"url": "http://mail.example.test"}, URL_RULE),
        ({"user": "pd2@example.test"}, "The Stalwart server “mail-2” already connects with this account"),
        ({"minutes": "0"}, texts.out_of_range(MINUTES, 1, 1440)),
        ({"password": "pas-une-app"}, PASSWORD_RULE),
    ):
        response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(**changes))
        shown = read(response)
        assert response.status_code == 400 and message in " ".join(shown.problems.values()), changes
        assert hidden(shown, "revision") == "0"  # the revision it was read at
        assert not password_input(shown).get("value")
    assert t.store.stalwart_server("lab").rev == 0 and t.store.secret("stalwart_lab") == PASSWORD
    response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(url="nope", password=OTHER))
    assert read(response).problems["password"] == texts.NOT_KEPT


def test_an_account_taken_between_the_check_and_the_write(lab, monkeypatch):
    t = lab
    add_server(t)
    real = t.store.update_stalwart_server

    def another_admin_first(cfg, **kw):
        t.store.add_stalwart_server(StalwartConfig("mail-2", "https://mail2.example.test", cfg.user), OTHER, "x")
        return real(cfg, **kw)

    monkeypatch.setattr(t.store, "update_stalwart_server", another_admin_first)
    response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(user="pd2@example.test"))
    assert response.status_code == 409
    assert read(response).problems["user"] == texts.not_unique("Cisco PDM Account")
    assert t.store.stalwart_server("lab").config.user == USER


# ----- “Test Connection” --------------------------------------------------------------------


def test_test_connection_says_what_stalwart_answered(lab, monkeypatch):
    t = lab
    add_server(t)
    done = post(t.client, t.admin, f"{PAGE}/test")
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}{PAGE[3:]}"
    assert ("Connection to Stalwart “lab” successful: Cisco PDM connects to it as cisco-pdm@example.test, and 4 address "
            "books are shared with it read-only.") in status_box(t)
    server = t.state.stalwart.servers["lab"]
    server.tried_at = -float("inf")
    t.fake.status_next = [(503, {"type": "about:blank"}, {})]
    post(t.client, t.admin, f"{PAGE}/test")
    text = status_box(t)
    assert "The connection to Stalwart “lab” failed:" in text and "busy" in text
    values = page(t.client, PAGE).values
    assert "the last read failed" in values["State"] and values["Last Successful Read"]
    assert values["Shared Address Books"] == "4 read-only"  # the last good list stays
    monkeypatch.setattr(pages, "WAIT_SECONDS", 0.05)

    async def slow(name):
        await asyncio.sleep(1)

    monkeypatch.setattr(t.state.stalwart, "discover", slow)
    post(t.client, t.admin, f"{PAGE}/test")
    assert views.TEST_BUSY in status_box(t)


def test_a_test_form_acts_once(lab):
    t = lab
    add_server(t)
    token = new_form(t.admin)
    post(t.client, t.admin, f"{PAGE}/test", token)
    sent = len(t.fake.requests)
    t.state.stalwart.servers["lab"].tried_at = -float("inf")
    again = post(t.client, t.admin, f"{PAGE}/test", token)
    assert again.status_code == 303 and again.headers["location"] == f"{BASE}{PAGE[3:]}"
    assert len(t.fake.requests) == sent


def test_a_save_while_the_service_is_busy_says_it_applies_soon(lab, monkeypatch):
    t = lab
    monkeypatch.setattr(pages, "WAIT_SECONDS", 0.05)

    async def slow():
        await asyncio.sleep(1)

    monkeypatch.setattr(t.state, "reload_stalwart", slow)
    done = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields())
    assert done.status_code == 303 and t.store.stalwart_server("lab") is not None
    text = status_box(t)
    assert texts.ADDED in text and views.NOT_APPLIED in text and "Connection" not in text

    async def broken():
        raise OSError("disk full")

    monkeypatch.setattr(t.state, "reload_stalwart", broken)
    post(t.client, t.admin, f"{PAGE}/save", **save_fields(minutes="20"))
    assert "The service could not take this change into account now (disk full)" in status_box(t)
    assert t.store.stalwart_server("lab").config.refresh_seconds == 1200  # saved all the same


# ----- “Delete” ----------------------------------------------------------------------------------


def test_delete_a_server_with_its_sources_after_a_question(lab, caplog):
    t = lab
    add_server(t)
    key = t.store.add_shared("Perso")
    a = t.store.add_source(key, "stalwart", "Contacts d'Alice", settings=book_settings("lab", "b", "c1"))
    t.store.sync_contacts(a, [Contact("Bob Durand", "+33612345678", True, "mobile")])
    b = t.store.add_source("+33140000101", "stalwart", "Équipe", settings=book_settings("lab", "x", "c3"))
    other = t.store.add_source(key, "stalwart", "Ailleurs", settings=book_settings("mail-2", "b", "c1"))
    kept = t.store.add_source(key, "manual", "À la main", contacts=[Contact("SAMU", "15", False)])
    asked = page(t.client, f"{PAGE}/delete")
    text = asked.root.text
    assert asked.status_code == 200 and asked.toolbar == asked.bottom == ["Delete", "Cancel"]
    assert texts.delete_one("Stalwart Server") in text and asked.values["Name"] == "lab"
    (warning,) = [line for kind, line in asked.status if kind == "warning" and "app password" in line]
    assert "The app password is deleted too." in warning and "The address books stay in Stalwart" in warning
    assert "The 2 “Stalwart Address Book” sources below are deleted too, with their entries (1)" in warning
    assert asked.link("Contacts d'Alice") == f"{BASE}/src/{a}" and asked.link("Équipe") == f"{BASE}/src/{b}"
    assert f"Perso ({key})" in text and "+33140000101" in text and f"/src/{other}" not in asked.html
    assert hidden(asked, "count") == "2"
    assert t.store.stalwart_server("lab") is not None  # not yet
    c = t.store.add_source(key, "stalwart", "Perso", settings=book_settings("lab", "t", "c2"))  # since the question
    again = asked.press(t.client, "Delete", headers=ORIGIN)
    assert again.status_code == 409
    assert [line for kind, line in again.status if kind == "error"] == [
        "This server now has 3 “Stalwart Address Book” sources, not 2: nothing was deleted. Check below, then try again."]
    assert hidden(again, "count") == "3" and f"/src/{c}" in again.html  # asked again
    assert t.store.stalwart_server("lab") is not None and t.store.source(c) is not None
    with caplog.at_level(logging.INFO, logger="ciscopdm"):
        done = again.press(t.client, "Delete", headers=ORIGIN)
    assert done.status_code == 303
    assert t.store.stalwart_server("lab") is None and t.store.secret("stalwart_lab") is None
    assert [t.store.source(s) for s in (a, b, c)] == [None, None, None]  # with their entries
    assert t.store.source(other) is not None and t.store.source(kept) is not None
    assert t.state.stalwart.servers == {}  # the service stopped reading it at once
    assert ("gbernard deleted Stalwart server lab (https://mail.example.test, account cisco-pdm@example.test), its app "
            "password and 3 “Stalwart Address Book” source(s) with their entries") in caplog.text
    assert not any(secret in caplog.text for secret in SECRETS)
    shown = page(t.client, "/ui/stalwart/servers")
    assert shown.status == [("info", texts.DELETED)] and not books_menu(shown.menus)
    resent = again.press(t.client, "Delete", headers=ORIGIN)  # the second click
    assert resent.status_code == 303 and "meanwhile" not in status_box(t, "/ui/stalwart/servers")
    shown = page(t.client, PAGE)
    assert shown.status_code == 404 and texts.gone("lab") in shown.root.text
    assert shown.related == [("servers", "Back To Find/List")]


def test_a_server_without_sources_is_deleted_with_its_password(lab):
    t = lab
    add_server(t)
    asked = page(t.client, f"{PAGE}/delete")
    assert "Sources to Delete" not in asked.groups and "sources below" not in asked.root.text
    assert post(t.client, t.admin, f"{PAGE}/delete", action="yes").status_code == 409  # not the question's form: asked again
    assert t.store.stalwart_server("lab") is not None
    assert asked.press(t.client, "Delete", headers=ORIGIN).status_code == 303
    assert t.store.stalwart_servers() == [] and t.store.secret("stalwart_lab") is None
    assert status_box(t, "/ui/stalwart/servers") == texts.DELETED


def test_a_server_added_again_under_the_same_name_is_not_deleted_by_an_old_question(lab):
    t = lab
    add_server(t)
    alone = page(t.client, f"{PAGE}/delete")
    shown = page(t.client, "/ui/stalwart/servers")
    key = shown.root.first("input", name="selected").attrs["value"]
    several = shown.press(t.client, "Delete Selected", headers=ORIGIN, tick=[key])
    t.store.remove_stalwart_server("lab")  # another admin, and a new one with this name
    t.store.add_stalwart_server(SERVER, OTHER, by="dlee")
    refused = alone.press(t.client, "Delete", headers=ORIGIN)
    assert refused.status_code == 409 and t.store.secret("stalwart_lab") == OTHER
    assert several.press(t.client, "Delete", headers=ORIGIN).status_code == 303
    assert t.store.stalwart_server("lab") is not None and t.store.secret("stalwart_lab") == OTHER
    assert views.CHANGED_SINCE.format(record="lab") in status_box(t, "/ui/stalwart/servers")


def test_several_servers_are_deleted_after_one_question(lab, caplog):
    t = lab
    add_server(t)
    add_server(t, StalwartConfig("mail-2", "https://mail2.example.test", "pd2@example.test"), OTHER)
    add_server(t, StalwartConfig("mail-3", "https://mail3.example.test", "pd3@example.test"), OTHER)
    sid = t.store.add_source("+33140000101", "stalwart", "Équipe", settings=book_settings("lab", "x", "c3"))
    shown = page(t.client, "/ui/stalwart/servers")
    assert shown.toolbar == ["Add New", "Select All", "Clear All", "Delete Selected"]
    assert shown.press(t.client, "Delete Selected", headers=ORIGIN).status_code == 303
    shown = page(t.client, "/ui/stalwart/servers")
    assert shown.status == [("error", texts.none_selected("Stalwart Servers"))]
    keys = {lists.split_key(n.attrs["value"])[0]: n.attrs["value"] for n in shown.root.all("input", name="selected")}
    asked = shown.press(t.client, "Delete Selected", headers=ORIGIN, tick=[keys["lab"], keys["mail-2"], keys["mail-3"]])
    assert asked.status_code == 200 and asked.toolbar == ["Delete", "Cancel"]
    assert [tr.all("td")[0].text for tr in asked.groups["Stalwart Servers to Delete"].all("tr") if tr.all("td")] == [
        "lab", "mail-2", "mail-3"]
    assert "The app passwords are deleted too." in asked.root.text
    assert asked.link("Équipe") == f"{BASE}/src/{sid}" and len(t.store.stalwart_servers()) == 3  # not yet
    t.store.remove_stalwart_server("mail-2")  # another admin
    with caplog.at_level(logging.INFO, logger="ciscopdm"):
        assert asked.press(t.client, "Delete", headers=ORIGIN).status_code == 303
    assert t.store.stalwart_servers() == [] and t.store.source(sid) is None and t.state.stalwart.servers == {}
    assert page(t.client, "/ui/stalwart/servers").status == [
        ("error", texts.gone("mail-2")), ("info", texts.records_deleted(2))]
    assert caplog.text.count("gbernard deleted Stalwart server") == 2


def test_forms_of_a_server_deleted_meanwhile_lead_back_to_the_list(lab, monkeypatch):
    t = lab
    add_server(t)
    tokens = {action: new_form(t.admin) for action in ("save", "test", "delete")}
    t.store.remove_stalwart_server("lab")  # another admin, a moment before
    for action, token in tokens.items():
        response = post(t.client, t.admin, f"{PAGE}/{action}", token, **save_fields(password=OTHER), action="yes",
                        count="0")
        assert response.status_code == 303 and response.headers["location"] == f"{BASE}/stalwart/servers", action
        assert views.SERVER_GONE in status_box(t, "/ui/stalwart/servers"), action
        again = post(t.client, t.admin, f"{PAGE}/{action}", token, **save_fields(), action="yes", count="0")
        assert again.status_code == 303 and views.SERVER_GONE not in status_box(t, "/ui/stalwart/servers")
    refused = t.client.post(f"{PAGE}/save", data={"csrf": "nope", "form": new_form(t.admin)}, headers=ORIGIN)
    assert refused.status_code == 404
    assert t.store.secret("stalwart_lab") is None  # nothing saved by any of them
    add_server(t)
    real = t.store.update_stalwart_server

    def deleted_first(cfg, **kw):  # deleted between the check and the write
        t.store.remove_stalwart_server(cfg.name)
        return real(cfg, **kw)

    monkeypatch.setattr(t.store, "update_stalwart_server", deleted_first)
    response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(minutes="20"))
    assert response.status_code == 303 and response.headers["location"] == f"{BASE}/stalwart/servers"
    assert views.SERVER_GONE in status_box(t, "/ui/stalwart/servers")


# ----- forms, privacy ---------------------------------------------------------------------------------


def test_server_forms_need_this_sites_origin_and_a_valid_csrf(lab):
    t = lab
    add_server(t)

    def raw(path, data, headers=ORIGIN):
        return t.client.post(path, data=data, headers=headers)

    for path, data in (("/ui/stalwart/servers/new", fields(name="mail", user="pd@example.test")),
                       (f"{PAGE}/save", save_fields(minutes="20", password=OTHER)),
                       (f"{PAGE}/test", {}),
                       (f"{PAGE}/delete", {"action": "yes", "count": "0", "added": OLD}),
                       ("/ui/stalwart/servers/delete", {"action": "yes", "selected": "lab"})):
        good = {"csrf": csrf_of(t.admin), "form": new_form(t.admin), **data}
        assert raw(path, {**good, "csrf": "nope"}).status_code == 403, path
        assert raw(path, {k: v for k, v in good.items() if k != "csrf"}).status_code == 403, path
        assert raw(path, good, {"Origin": "https://evil.example"}).status_code == 403, path
        assert raw(path, good, {}).status_code == 403, path  # no Origin at all
        assert raw(path, good, {**ORIGIN, "Sec-Fetch-Site": "cross-site"}).status_code == 403, path
    row = t.store.stalwart_server("lab")
    assert [r.config.name for r in t.store.stalwart_servers()] == ["lab"] and row.rev == 0
    assert t.store.secret("stalwart_lab") == PASSWORD and t.made == []  # nothing saved, nothing sent to Stalwart


def test_a_save_acts_once_whatever_the_clicks(lab):
    t = lab
    add_server(t)
    token = new_form(t.admin)
    for _ in range(2):
        response = post(t.client, t.admin, f"{PAGE}/save", token, **save_fields(minutes="20"))
        assert response.status_code == 303 and response.headers["location"] == f"{BASE}{PAGE[3:]}"
    assert t.store.stalwart_server("lab").rev == 1


def test_the_app_password_is_never_shown_logged_or_echoed(lab, caplog):
    """The whole flow, every logger at DEBUG: the fixture searches every response and record."""
    t = lab
    post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(url="http://x"))  # refused for another field
    post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(name="Lab", password=OTHER))
    post(t.client, t.admin, "/ui/stalwart/servers/new", **fields())
    for path in ("/ui/stalwart/servers", "/ui/stalwart/servers/new", PAGE, "/ui/stalwart", "/ui/n/"):
        assert t.client.get(path).status_code == 200, path
    post(t.client, t.admin, f"{PAGE}/save", **save_fields(url="nope", password=OTHER))  # 400
    post(t.client, t.admin, f"{PAGE}/save", **save_fields(rev=7, password=OTHER))  # 409
    t.fake.password = OTHER
    post(t.client, t.admin, f"{PAGE}/save", **save_fields(password=OTHER))
    post(t.client, t.admin, f"{PAGE}/test")
    t.fake.password = PASSWORD
    t.state.stalwart.servers["lab"].tried_at = -float("inf")
    post(t.client, t.admin, f"{PAGE}/test")  # refused: the pause text names no password
    post(t.client, t.admin, f"{PAGE}/delete")
    page(t.client, PAGE)
    assert t.store.secret("stalwart_lab") == OTHER  # saved, as typed
    assert caplog.records and "added Stalwart server lab" in caplog.text and "changed Stalwart server" in caplog.text
    assert not any(p in caplog.text for p in PASSWORDS)


def test_server_pages_have_no_inline_style_or_script(lab):
    t = lab
    add_server(t)
    for response in (t.client.get("/ui/stalwart/servers"), t.client.get("/ui/stalwart/servers/new"),
                     t.client.get(PAGE), t.client.get(f"{PAGE}/delete"),
                     post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(name="x", url="nope"))):
        assert response.status_code in (200, 400)
        assert " style=" not in response.text and no_inline_script(response.text)


def test_the_books_page_links_each_server_to_its_settings(lab):
    t = lab
    add_server(t)
    shown = page(t.client, "/ui/stalwart")
    assert shown.link(URL) == f"{BASE}/stalwart/servers/lab"
    assert shown.related == [("servers", "Stalwart Servers")]  # its only Related Link


# ----- review fixes --------------------------------------------------------------------------


def test_a_new_address_needs_the_app_password_typed_again(lab):
    """The stored app password only ever goes to the address it was typed for."""
    t = lab
    add_server(t)
    sent = len(t.fake.requests)
    response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(url="https://elsewhere.example.test"))
    assert response.status_code == 400 and read(response).problems == {"password": views.NEW_ADDRESS}
    assert t.store.stalwart_server("lab").config.url == URL and len(t.fake.requests) == sent  # nothing sent
    # Typed again, it is saved (and sent to the new address only then).
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(url="https://mail.example.test:8443", password=OTHER))
    assert done.status_code == 303 and t.store.stalwart_server("lab").config.url == "https://mail.example.test:8443"


def test_adding_a_server_ends_an_old_pause_of_its_login(lab):
    t = lab
    from ciscopdm.stalwart.client import AuthPause

    AuthPause(t.pause, USER.casefold(), 3600, clock=__import__("time").time).refused("refused before")
    assert post(t.client, t.admin, "/ui/stalwart/servers/new", **fields()).status_code == 303
    assert AuthPause(t.pause, USER.casefold(), 3600, clock=__import__("time").time).waiting() is None


def test_refresh_survives_a_server_deleted_meanwhile(lab, monkeypatch):
    t = lab
    add_server(t)
    sync = t.state.stalwart
    real = sync.discover

    async def deleting(name):
        sync.servers.pop(name, None)  # deleted on its page while this one waited
        return await real(name)

    monkeypatch.setattr(sync, "discover", deleting)
    response = post(t.client, t.admin, "/ui/stalwart/refresh")
    assert response.status_code == 303
