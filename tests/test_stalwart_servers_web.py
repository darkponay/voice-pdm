"""“Stalwart Servers” (System > Stalwart Servers, /ui/stalwart/servers): the Stalwart servers
Cisco PDM reads, set on the config page with Cisco PDM's account and its app password, kept in the
database (no secret file). The service follows them at once. The app password is never shown back
(not even in a form refused for another field), never logged: every response and every log record
of these tests is searched for it."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from types import SimpleNamespace

import pytest

from ciscopdm.config import StalwartConfig
from ciscopdm.contacts import Contact
from ciscopdm.stalwart.client import JmapClient, check_app_password
from ciscopdm.stalwart.sync import book_settings
from ciscopdm.web import views
from tests.test_stalwart_web import SECRETS, Axl, accounts, follow_servers, menu_of, page, post
from tests.test_stalwart import PASSWORD, URL, USER, FakeStalwart
from tests.test_web import (  # noqa: F401 - web: a pytest fixture
    BASE,
    LOGIN,
    ORIGIN,
    csrf_of,
    login,
    new_form,
    no_inline_script,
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


def text_of(response):
    return re.sub(r"\s+", " ", html.unescape(response.text))


def status_box(t, path=PAGE):
    """The Status box of a page, as it reads (what the last action said)."""
    text = page(t.client, path)[1]
    start = text.index("<legend>Status</legend>")
    return text[start:text.index("</fieldset>", start)]


def password_input(response):
    return re.search(r'<input id="password"[^>]*>', response.text).group(0)


def under_a_field(text, message):
    """The message is said next to its field (a "problems" list under it)."""
    return re.search(r'<ul class="problems"><li>[^<]*' + re.escape(message), text) is not None


# ----- the menu, the list -------------------------------------------------------------------


def test_the_system_menu_always_offers_the_stalwart_servers(bare):
    t = bare
    text = page(t.client, "/ui/n/")[1]
    menu = menu_of(text)
    assert "Administrators" not in menu  # cisco-apps'
    assert f'<a href="{BASE}/stalwart/servers">Stalwart Servers</a>' in menu
    assert menu.index(">System<") < menu.index("Stalwart Servers") and "Stalwart Address Book" not in menu
    status, text = page(t.client, "/ui/stalwart/servers")
    assert status == 200 and "<h2>Find and List Stalwart Servers</h2>" in text
    assert "0 records found" in text and "No Stalwart server. On a Stalwart server" in text
    assert f'<a href="{BASE}/stalwart/servers/new" class="tb-item">' in text  # “Add New”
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
    status, text = page(t.client, "/ui/stalwart/servers")
    assert status == 200 and "2 records found" in text
    assert text.index(f"{BASE}/stalwart/servers/lab") < text.index(f"{BASE}/stalwart/servers/mail-2")
    lab_row = text[text.index(f'<a href="{BASE}/stalwart/servers/lab">lab</a>'):text.index("</tr>",
                                                                                         text.index("servers/lab"))]
    assert f"<td>{URL}</td> <td>{USER}</td> <td>every 10 min</td> <td>read " in lab_row
    assert '<td class="num">4</td> <td class="num">1</td>' in lab_row  # books, sources
    mail_row = text[text.index(f'<a href="{BASE}/stalwart/servers/mail-2">'):]
    assert "every 60 min</td> <td>never read</td> <td class=\"num\">?</td> <td class=\"num\">0</td>" in mail_row

    def found(**params):
        grid = html.unescape(t.client.get("/ui/stalwart/servers", params=params).text)
        grid = grid[grid.index('<table class="grid">'):]
        return [n for n in ("lab", "mail-2") if f"/stalwart/servers/{n}\"" in grid]

    assert found(field="url", op="contains", q="MAIL2") == ["mail-2"]
    assert found(field="user", op="begins", q="cisco-pdm") == ["lab"]
    assert found(field="nope", op="begins", q="mail") == ["mail-2"]  # by name
    assert found(field="name", op="ends", q="b") == ["lab"]
    assert "No Stalwart server matches the search." in page(t.client, "/ui/stalwart/servers?q=zzz")[1]


def test_the_list_says_a_pause_or_an_error(lab):
    t = lab
    add_server(t)
    server = t.state.stalwart.servers["lab"]
    server.error, server.paused = "HTTP 401", True
    text = page(t.client, "/ui/stalwart/servers")[1]
    assert "paused: Stalwart refuses the app password" in text
    server.paused, server.read_at = False, 1_700_000_000.0
    text = page(t.client, "/ui/stalwart/servers")[1]
    assert "error: HTTP 401" in text and "(read 2023-11-14" in text


# ----- “Add New” ------------------------------------------------------------------------


def test_add_a_server_the_service_follows_it_and_tests_it(lab, caplog):
    t = lab
    response = t.client.get("/ui/stalwart/servers/new")
    text = text_of(response)
    assert response.status_code == 200 and "<h2>Stalwart Server Configuration</h2>" in text
    assert 'name="name" type="text" value=""' in text and 'name="minutes" type="text" value="10"' in text
    field = password_input(response)
    assert 'type="password"' in field and 'autocomplete="new-password"' in field and " required" in field
    assert "value" not in field and "Account > Credentials > App Passwords" in text
    assert 'value="servers" selected' in text and 'form="deleteform"' not in text  # nothing to delete yet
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
    status, text = page(t.client, PAGE)
    assert status == 200
    assert ("Stalwart server “lab” added." in text and "Connection to Stalwart “lab” successful: Cisco PDM connects to it "
            "as cisco-pdm@example.test, and 4 address books are shared with it read-only.") in text
    assert text.index("“lab” added.") < text.index("Connection to Stalwart")
    assert "<th>Account Seen by Stalwart:</th><td><b>cisco-pdm@example.test</b>" in text
    assert f'<th>Shared Address Books:</th><td>4 read-only (<a href="{BASE}/stalwart">Stalwart Address Books</a>)' in text
    assert "<th>State:</th><td>read " in text and "then every 15 minutes" in text
    assert "App password: set " in text and " by gbernard." in text
    assert f'<a href="{BASE}/stalwart">Stalwart Address Book</a>' in menu_of(text)  # now that there is a server
    assert '<option value="stalwart">Stalwart Address Books</option>' in text  # “Related Links”
    assert "Stalwart Address Book" in page(t.client, "/ui/n/33140000101/src/new")[1]  # the source kind too


@pytest.mark.parametrize("changes, field, message", [
    ({"name": "Lab"}, "name", "The name must have 1 to 32 characters among a-z, 0-9 and “-”"),
    ({"name": ""}, "name", "The name must have 1 to 32 characters"),
    ({"name": "-lab"}, "name", "starting with a letter or a digit"),
    ({"name": "a" * 33}, "name", "The name must have 1 to 32 characters"),
    ({"name": "new"}, "name", "The name “new” is reserved: choose another one."),
    ({"url": "http://mail.example.test"}, "url", "The address must be https://server or https://server:port"),
    ({"url": URL + "/jmap"}, "url", "without a path or a user name"),
    ({"url": "https://cisco-pdm:x@mail.example.test"}, "url", "without a path or a user name"),
    ({"url": "https://mail.example.test:0"}, "url", "The address must be"),
    ({"url": "https://mail.example.test:abc"}, "url", "The address must be"),
    ({"url": ""}, "url", "The address must be"),
    ({"user": ""}, "user", "The account must be Cisco PDM's own on this server"),
    ({"user": "admin%alice@example.test"}, "user", "without a space, “:” or “%”"),
    ({"user": "cisco-pdm:x@example.test"}, "user", "The account must be"),
    ({"user": "cisco pdm@example.test"}, "user", "The account must be"),
    ({"minutes": "0"}, "refresh", "The reading interval must be 1 to 1440 minutes."),
    ({"minutes": "1441"}, "refresh", "The reading interval must be 1 to 1440 minutes."),
    ({"minutes": "dix"}, "refresh", "The reading interval must be"),
    ({"minutes": "-5"}, "refresh", "The reading interval must be"),
    ({"minutes": ""}, "refresh", "The reading interval must be"),
    ({"password": ""}, "password", "Type the app password of Cisco PDM's account on this server."),
    ({"password": "MotDePasseAD!"}, "password", "This is not a Stalwart app password: “app_” "
                                                "followed by 36 characters"),
    ({"password": PASSWORD.upper()}, "password", "This is not a Stalwart app password"),
    ({"password": PASSWORD + "x"}, "password", "Account > Credentials > App Passwords."),
    ({"password": "app_" + "8" * 36}, "password", "This is not a Stalwart app password"),
])
def test_a_new_server_is_refused_until_each_field_is_right(lab, changes, field, message):
    t = lab
    typed = fields(**changes)
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", **typed)
    text = text_of(response)
    assert response.status_code == 400 and under_a_field(text, message)
    assert "1 value to correct (shown under the fields): nothing was saved." in text
    assert t.store.stalwart_servers() == [] and t.store.secret("stalwart_lab") is None and t.started == []
    for name in ("name", "url", "user", "minutes"):  # what was typed is shown again...
        assert f'name="{name}" type="text" value="{typed[name]}"' in text, name
    assert "value" not in password_input(response)  # ...never the app password
    assert (views.PASSWORD_NOT_KEPT in text) == (bool(typed["password"]) and field != "password")


def test_every_problem_found_is_said_at_once(lab):
    t = lab
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(url="http://x", password="nope"))
    text = text_of(response)
    assert response.status_code == 400 and "2 values to correct" in text
    assert "The address must be https://server" in text and "This is not a Stalwart app password" in text


def test_a_name_or_an_account_another_server_has_is_refused(lab, monkeypatch):
    t = lab
    add_server(t)
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(password=OTHER))
    assert response.status_code == 400 and "Another Stalwart server already has this name." in text_of(response)
    response = post(t.client, t.admin, "/ui/stalwart/servers/new",
                    **fields(name="other", url="https://other.example.test", user=USER.upper(), password=OTHER))
    assert response.status_code == 400
    assert ("The Stalwart server “lab” already connects with this account: an account serves only one server "
            "(Stalwart counts refused connections per account).") in text_of(response)
    assert [r.config.name for r in t.store.stalwart_servers()] == ["lab"] and t.store.secret("stalwart_lab") == PASSWORD
    real = t.store.add_stalwart_server

    def another_admin_first(cfg, password, by=None):  # the same name, a moment before
        real(StalwartConfig(cfg.name, "https://x.example.test", "someone@example.test"), OTHER, "dlee")
        return real(cfg, password, by)

    monkeypatch.setattr(t.store, "add_stalwart_server", another_admin_first)
    response = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(name="mail", user="pd@example.test"))
    text = text_of(response)
    assert response.status_code == 409 and views.SERVER_TAKEN in text and views.PASSWORD_NOT_KEPT in text
    assert t.store.stalwart_server("mail").config.user == "someone@example.test"  # theirs, untouched
    assert t.store.secret("stalwart_mail") == OTHER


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
    text = status_box(t)
    assert "Stalwart server “lab” added." in text and views.NO_CONNECTION in text
    text = page(t.client, PAGE)[1]
    assert "never read (Cisco PDM does not connect to Stalwart from here)" in text
    assert "Stalwart Address Book</a>" not in menu_of(text)  # nothing reads it here
    assert "<td>never read</td> <td class=\"num\">?</td>" in page(t.client, "/ui/stalwart/servers")[1]
    assert post(t.client, t.admin, f"{PAGE}/test").status_code == 303
    assert views.NO_CONNECTION in status_box(t)
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(password=OTHER))
    assert done.status_code == 303 and t.store.secret("stalwart_lab") == OTHER
    text = status_box(t)
    assert "“lab” saved." in text and views.NO_CONNECTION in text and "pause" not in text


# ----- a server's page ------------------------------------------------------------------------------


def test_a_servers_page_never_shows_its_app_password(lab):
    t = lab
    add_server(t)
    response = t.client.get(PAGE)
    text = text_of(response)
    assert response.status_code == 200 and PASSWORD not in response.text
    field = password_input(response)
    assert 'type="password"' in field and 'autocomplete="new-password"' in field
    assert "value" not in field and "required" not in field  # empty keeps the stored one
    assert "App password: set 2026-01-01" in text and " by gbernard." in text
    assert "Leave the field empty to keep it; type a new one to replace it" in text
    assert '<input type="hidden" name="revision" value="0">' in text
    assert "<b>lab</b>" in text and 'name="name"' not in text  # fixed once added
    assert "<th>Stalwart Address Book Sources:</th><td>no sources</td>" in text and "<th>State:</th><td>never read" in text
    for button in ("pageform", "deleteform", "testform"):
        assert f'form="{button}"' in text
    assert 'value="servers" selected' in text and '<option value="stalwart">Stalwart Address Books</option>' in text


def test_a_server_without_an_app_password_says_so(lab):
    t = lab
    add_server(t)
    with t.store._write(bump=False) as db:
        db.execute("DELETE FROM secret")
    text = page(t.client, PAGE)[1]
    assert "App password: none is saved, Cisco PDM cannot connect." in text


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
    text = status_box(t)
    assert "Stalwart server “lab” saved." in text and "Connection" not in text and "password" not in text
    assert t.made == []  # nothing new to test: not read
    post(t.client, t.admin, f"{PAGE}/save", **save_fields(rev=1, minutes="20"))
    box = status_box(t)
    assert "Update successful" in box and "Nothing changed." in box and t.store.stalwart_server("lab").rev == 1
    t.fake.password = OTHER  # replaced in Stalwart: the old one is refused now
    done = post(t.client, t.admin, f"{PAGE}/save", **save_fields(rev=1, minutes="20", password=f"  {OTHER}\n"))
    assert done.status_code == 303
    row = t.store.stalwart_server("lab")
    assert t.store.secret("stalwart_lab") == OTHER and row.rev == 2  # without the white space around it
    assert row.password_set_at != OLD and row.password_set_by == "gbernard"
    text = status_box(t)
    assert ("The new app password is used from now on, and the pause after refused connections is "
            "lifted.") in text
    assert "Connection to Stalwart “lab” successful" in text and len(t.made) == 1  # a new client, with it
    assert "gbernard changed Stalwart server lab" in caplog.text and "new app password" in caplog.text
    assert t.state.stalwart.servers["lab"].wake.is_set()  # its sources are read again now
    assert "App password: set " in page(t.client, PAGE)[1]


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
    assert "<th>State:</th><td><span class=\"ci24 ci-warning\"></span> Stalwart “lab” refuses" in page(t.client, PAGE)[1]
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
    text = status_box(t)
    assert "the pause after refused connections is lifted" in text and "Connection to Stalwart “lab” successful" in text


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
    text = text_of(response)
    assert response.status_code == 409
    assert ("This Stalwart server was changed meanwhile by dlee: nothing was saved. The page shows its "
            "current settings") in text
    assert 'name="minutes" type="text" value="30"' in text  # its values now
    assert '<input type="hidden" name="revision" value="1">' in text and views.PASSWORD_NOT_KEPT in text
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
        ({"url": "http://mail.example.test"}, "The address must be https://server"),
        ({"user": "pd2@example.test"}, "The Stalwart server “mail-2” already connects with this account"),
        ({"minutes": "0"}, "The reading interval must be 1 to 1440 minutes."),
        ({"password": "pas-une-app"}, "This is not a Stalwart app password"),
    ):
        response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(**changes))
        text = text_of(response)
        assert response.status_code == 400 and under_a_field(text, message), changes
        assert '<input type="hidden" name="revision" value="0">' in text  # the revision it was read at
        assert "value" not in password_input(response)
    assert t.store.stalwart_server("lab").rev == 0 and t.store.secret("stalwart_lab") == PASSWORD
    response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(url="nope", password=OTHER))
    assert views.PASSWORD_NOT_KEPT in text_of(response)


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
    assert "Another Stalwart server now connects with this account: nothing was saved." in text_of(response)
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
    text = page(t.client, PAGE)[1]
    assert "the last read failed" in text and "<th>Last Successful Read:</th>" in text
    assert "<th>Shared Address Books:</th><td>4 read-only" in text  # the last good list stays
    monkeypatch.setattr(views, "REFRESH_WAIT_SECONDS", 0.05)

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
    monkeypatch.setattr(views, "REFRESH_WAIT_SECONDS", 0.05)

    async def slow():
        await asyncio.sleep(1)

    monkeypatch.setattr(t.state, "reload_stalwart", slow)
    done = post(t.client, t.admin, "/ui/stalwart/servers/new", **fields())
    assert done.status_code == 303 and t.store.stalwart_server("lab") is not None
    text = status_box(t)
    assert "Stalwart server “lab” added." in text and views.NOT_APPLIED in text and "Connection" not in text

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
    asked = post(t.client, t.admin, f"{PAGE}/delete")
    text = text_of(asked)
    assert asked.status_code == 200
    assert "You are about to permanently delete the Stalwart server “lab” and its app password." in text
    assert ("Its 2 “Stalwart Address Book” sources, listed below, will be deleted too, with their entries "
            "(1)") in text and "The address books stay in Stalwart" in text
    assert f'<a href="{BASE}/src/{a}">Contacts d\'Alice</a>' in text and f'<a href="{BASE}/src/{b}">Équipe</a>' in text
    assert f"Perso ({key})" in text and "+33140000101" in text and f"/src/{other}" not in text
    assert '<input type="hidden" name="count" value="2">' in text
    assert t.store.stalwart_server("lab") is not None  # not yet
    c = t.store.add_source(key, "stalwart", "Perso", settings=book_settings("lab", "t", "c2"))  # since the question
    again = post(t.client, t.admin, f"{PAGE}/delete", confirm="1", count="2")
    text = text_of(again)
    assert again.status_code == 409
    assert "This server now has 3 “Stalwart Address Book” sources, not 2: nothing was deleted." in text
    assert '<input type="hidden" name="count" value="3">' in text and f"/src/{c}" in text  # asked again
    assert t.store.stalwart_server("lab") is not None and t.store.source(c) is not None
    token = new_form(t.admin)
    with caplog.at_level(logging.INFO, logger="ciscopdm"):
        done = post(t.client, t.admin, f"{PAGE}/delete", token, confirm="1", count="3")
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/stalwart/servers"
    assert t.store.stalwart_server("lab") is None and t.store.secret("stalwart_lab") is None
    assert [t.store.source(s) for s in (a, b, c)] == [None, None, None]  # with their entries
    assert t.store.source(other) is not None and t.store.source(kept) is not None
    assert t.state.stalwart.servers == {}  # the service stopped reading it at once
    assert ("gbernard deleted Stalwart server lab (https://mail.example.test, account cisco-pdm@example.test), its app "
            "password and 3 “Stalwart Address Book” source(s) with their entries") in caplog.text
    assert not any(secret in caplog.text for secret in SECRETS)
    text = page(t.client, "/ui/stalwart/servers")[1]
    assert "Stalwart server “lab” deleted, with its 3 “Stalwart Address Book” sources and their entries." in text
    assert "Stalwart Address Book" not in menu_of(text)
    resent = post(t.client, t.admin, f"{PAGE}/delete", token, confirm="1", count="3")  # the second click
    assert resent.status_code == 303 and resent.headers["location"] == f"{BASE}/stalwart/servers"
    assert "meanwhile" not in status_box(t, "/ui/stalwart/servers")
    status, text = page(t.client, PAGE)
    assert status == 404 and "This Stalwart server does not exist (or no longer exists)." in text and 'value="servers" selected' in text


def test_a_server_without_sources_is_deleted_with_its_password(lab):
    t = lab
    add_server(t)
    text = text_of(post(t.client, t.admin, f"{PAGE}/delete"))
    assert "listed below, will be deleted too" not in text and "Sources Deleted with the Server" not in text
    assert post(t.client, t.admin, f"{PAGE}/delete", confirm="1").status_code == 409  # no count: asked again
    assert post(t.client, t.admin, f"{PAGE}/delete", confirm="1", count="0").status_code == 303
    assert t.store.stalwart_servers() == [] and t.store.secret("stalwart_lab") is None
    assert "Stalwart server “lab” deleted." in status_box(t, "/ui/stalwart/servers")


def test_forms_of_a_server_deleted_meanwhile_lead_back_to_the_list(lab, monkeypatch):
    t = lab
    add_server(t)
    tokens = {action: new_form(t.admin) for action in ("save", "test", "delete")}
    t.store.remove_stalwart_server("lab")  # another admin, a moment before
    for action, token in tokens.items():
        response = post(t.client, t.admin, f"{PAGE}/{action}", token, **save_fields(password=OTHER), confirm="1",
                        count="0")
        assert response.status_code == 303 and response.headers["location"] == f"{BASE}/stalwart/servers", action
        assert views.SERVER_GONE in status_box(t, "/ui/stalwart/servers"), action
        again = post(t.client, t.admin, f"{PAGE}/{action}", token, **save_fields(), confirm="1", count="0")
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
                       (f"{PAGE}/delete", {"confirm": "1", "count": "0"})):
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
                     t.client.get(PAGE), post(t.client, t.admin, f"{PAGE}/delete"),
                     post(t.client, t.admin, "/ui/stalwart/servers/new", **fields(name="x", url="nope"))):
        assert response.status_code in (200, 400)
        assert " style=" not in response.text and no_inline_script(response.text)


def test_the_books_page_links_each_server_to_its_settings(lab):
    t = lab
    add_server(t)
    text = page(t.client, "/ui/stalwart")[1]
    assert f'<a href="{BASE}/stalwart/servers/lab">Stalwart Server “lab”</a>' in text
    assert '<option value="servers" selected>Stalwart Servers</option>' in text  # its only Related Link


# ----- review fixes --------------------------------------------------------------------------


def test_a_new_address_needs_the_app_password_typed_again(lab):
    """The stored app password only ever goes to the address it was typed for."""
    t = lab
    add_server(t)
    sent = len(t.fake.requests)
    response = post(t.client, t.admin, f"{PAGE}/save", **save_fields(url="https://elsewhere.example.test"))
    assert response.status_code == 400 and "For a new address, type the app password again" in text_of(response)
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
