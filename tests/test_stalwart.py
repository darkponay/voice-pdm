"""Stalwart address books shared with Cisco PDM (prototype): the JMAP client, the list of
shared books, reading a book, and turning JSContact cards into entries.

FakeStalwart answers as Stalwart 1.0.3-1.1.1 does (read in its source, see the design
note): the session lists every account that shares something with Cisco PDM;
AddressBook/get on an owner lists only the books shared with Cisco PDM; an owner that
shares no book answers accountNotFound, or accountNotSupportedByMethod when it still
shares a calendar; more than 500 explicit ids answer requestTooLarge; more than 16
calls in a request is a request-level error.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import re
from pathlib import Path

import httpx
import pytest

from ciscopdm import cli
from ciscopdm import config as config_mod
from ciscopdm.config import ConfigError, StalwartConfig, StalwartProblem, stalwart_config
from ciscopdm.contacts import Contact
from ciscopdm.secrets import SecretError
from ciscopdm.stalwart.books import refusal, shared_books
from ciscopdm.stalwart.cards import Gone, card_contacts, card_name, phone_kind, raw_number, read_book
from ciscopdm.stalwart.client import JmapClient, MethodError, StalwartAuthError, StalwartError, parse_session
from ciscopdm.store import Store

URL = "https://mail.example.test"
USER = "cisco-pdm@example.test"
PASSWORD = "app_" + "abcdefghijklmnopqrstuvwxyz792013abcd"  # 36 symbols of Stalwart's base32
OWN = "a"  # Cisco PDM's own account id


def card(cid, full=None, phones=None, **extra):
    c = {"id": cid, "@type": "Card", "version": "1.0"}
    if full is not None:
        c["name"] = {"full": full}
    if phones is not None:
        c["phones"] = {f"k{i}": p for i, p in enumerate(phones, 1)}
    c.update(extra)
    return c


class FakeStalwart:
    """A Stalwart server as Cisco PDM's account sees it."""

    def __init__(self):
        self.password = PASSWORD
        self.requests: list[httpx.Request] = []
        self.calls: list[str] = []
        # account id -> what Cisco PDM sees there
        self.accounts = {
            "b": {"name": "alice@example.test", "description": "Alice Martin", "read_only": True,
                  "books": {"c1": {"name": "Contacts", "rights": {"mayRead": True}, "cards": []}}},
        }
        self.state = 0  # card state per server, bumped on each change
        self.close_next = 0  # connections to drop before answering
        self.connect_fail = 0  # connections that cannot be made (the request is never sent)
        self.status_next: list[tuple[int, dict, dict]] = []  # (status, problem, headers) to answer first
        self.api_url = URL + "/jmap/"
        self.ip_allowed = True  # False: the app password's allowedIps does not match (403, counted)
        self.max_query = 5000  # maxQueryResults

    # ----- the HTTP side --------------------------------------------------

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.connect_fail:
            self.connect_fail -= 1
            raise httpx.ConnectError("connection refused", request=request)
        self.requests.append(request)
        if self.close_next:
            self.close_next -= 1
            raise httpx.RemoteProtocolError("connection closed", request=request)
        if self.status_next:
            status, problem, headers = self.status_next.pop(0)
            return httpx.Response(status, json=problem, headers=headers)
        expected = "Basic " + base64.b64encode(f"{USER}:{self.password}".encode()).decode()
        if request.headers.get("Authorization") != expected:
            return httpx.Response(401, json={"type": "about:blank", "title": "Unauthorized"})
        if not self.ip_allowed:
            return httpx.Response(403, json={"type": "about:blank", "title": "Forbidden"})
        if request.method == "GET" and request.url.path == "/jmap/session":
            return httpx.Response(200, json=self.session())
        if request.method == "POST" and request.url.path == "/jmap/":
            return self.api(json.loads(request.content))
        return httpx.Response(404, json={"type": "about:blank", "title": "Not Found"})

    def session_state(self):
        return "s" + "-".join(sorted(a for a, v in self.accounts.items() if v.get("books") or v.get("calendar")))

    def session(self):
        accounts = {OWN: {"name": USER, "isPersonal": True, "isReadOnly": False,
                          "accountCapabilities": {"urn:ietf:params:jmap:contacts": {},
                                                  "urn:ietf:params:jmap:principals:owner":
                                                      {"accountIdForPrincipal": OWN, "principalId": OWN}}}}
        for aid, acc in self.accounts.items():
            if not (acc.get("books") or acc.get("calendar") or acc.get("group")):
                continue  # shares nothing with Cisco PDM: not in the session
            accounts[aid] = {"name": acc["name"], "isPersonal": False, "isReadOnly": acc["read_only"],
                             "accountCapabilities": {"urn:ietf:params:jmap:contacts": {},
                                                     "urn:ietf:params:jmap:principals:owner":
                                                         {"accountIdForPrincipal": OWN, "principalId": aid}}}
        return {"capabilities": {"urn:ietf:params:jmap:core": {"maxCallsInRequest": 16, "maxObjectsInGet": 500},
                                 "urn:ietf:params:jmap:contacts": {}, "urn:ietf:params:jmap:principals": {}},
                "accounts": accounts, "primaryAccounts": {}, "username": USER, "apiUrl": self.api_url,
                "state": self.session_state()}

    def api(self, body):
        calls = body["methodCalls"]
        if len(calls) > 16:
            return httpx.Response(400, json={"type": "urn:ietf:params:jmap:error:limit", "limit": "maxCallsInRequest"})
        responses = []
        for name, args, cid in calls:
            self.calls.append(name)
            args = dict(args)
            for key in [k for k in args if k.startswith("#")]:
                ref = args.pop(key)
                prior = next(r for r in responses if r[2] == ref["resultOf"])
                if prior[0] == "error":
                    responses.append(["error", {"type": "invalidResultReference"}, cid])
                    break
                args[key[1:]] = prior[1][ref["path"].strip("/")]
            else:
                try:
                    responses.append([name, getattr(self, name.replace("/", "_"))(args), cid])
                except MethodFailed as exc:
                    responses.append(["error", {"type": exc.args[0]}, cid])
        return httpx.Response(200, json={"methodResponses": responses, "sessionState": self.session_state()})

    # ----- the methods ------------------------------------------------------

    def _owner(self, account_id):
        acc = self.accounts.get(account_id)
        if acc is None or not (acc.get("books") or acc.get("calendar") or acc.get("group")):
            raise MethodFailed("accountNotFound")
        if not acc.get("books"):
            raise MethodFailed("accountNotSupportedByMethod")  # still shares a calendar, no book
        if acc.get("fail"):
            raise MethodFailed(acc["fail"])
        return acc

    def AddressBook_get(self, args):
        acc = self._owner(args["accountId"])
        if acc.get("malformed"):
            return {"accountId": args["accountId"], "state": "0", "list": [{"name": "no id"}], "notFound": []}
        if acc.get("silent"):
            return {"accountId": args["accountId"], "state": "0", "list": [], "notFound": []}
        books = acc["books"]
        ids = args.get("ids")
        wanted = list(books) if ids is None else ids
        return {"accountId": args["accountId"], "state": str(self.state),
                "list": [{"id": b, "name": books[b]["name"], "myRights": books[b]["rights"]}
                         for b in wanted if b in books],
                "notFound": [b for b in (ids or ()) if b not in books]}

    def Principal_get(self, args):
        assert args["accountId"] == OWN
        assert args.get("ids") is not None, "ids null lists every account when directory queries are allowed"
        if len(args["ids"]) > 500:
            raise MethodFailed("requestTooLarge")
        visible = {OWN: {"id": OWN, "name": USER, "email": USER, "description": None}}
        for aid, acc in self.accounts.items():
            if acc.get("books") or acc.get("calendar") or acc.get("group"):
                visible[aid] = {"id": aid, "name": acc["name"], "email": acc["name"], "description": acc["description"]}
        return {"accountId": OWN, "state": "p", "list": [visible[i] for i in args["ids"] if i in visible],
                "notFound": [i for i in args["ids"] if i not in visible]}

    def ContactCard_query(self, args):
        acc = self._owner(args["accountId"])
        if acc.get("on_query"):
            acc["on_query"](self)
        book = acc["books"].get(args["filter"]["inAddressBook"])
        ids = [c["id"] for c in book["cards"]] if book else []
        pos, limit = args.get("position", 0), min(args.get("limit") or self.max_query, self.max_query)
        out = {"accountId": args["accountId"], "queryState": f"q{self.state}", "canCalculateChanges": True,
               "position": pos, "ids": ids[pos:pos + limit]}
        if limit < (args.get("limit") or 0):
            out["limit"] = limit  # Stalwart caps the page silently, and says so here
        if args.get("calculateTotal"):
            out["total"] = len(ids)
        return out

    def ContactCard_get(self, args):
        acc = self._owner(args["accountId"])
        ids = args.get("ids")
        if ids is not None and len(ids) > 500:
            raise MethodFailed("requestTooLarge")
        cards = {c["id"]: c for b in acc["books"].values() for c in b["cards"]}
        props = args.get("properties")
        listed = [cards[i] for i in (ids if ids is not None else cards) if i in cards]
        if props:
            listed = [{k: v for k, v in c.items() if k in props or k == "id"} for c in listed]
        return {"accountId": args["accountId"], "state": f"c{self.state}", "list": listed,
                "notFound": [i for i in (ids or ()) if i not in cards]}


class MethodFailed(Exception):
    pass


def make_client(fake, **kw):
    return JmapClient(URL, USER, PASSWORD, transport=fake.transport(), **kw)


def run(coro):
    return asyncio.run(coro)


async def _with(fake, fn, **kw):
    async with make_client(fake, **kw) as client:
        return await fn(client)


# ----- configuration -----------------------------------------------------------
# The Stalwart servers are set on the config page (store.stalwart_servers, their app
# passwords in the database): [[stalwart]] blocks are not read any more, and the checks
# of a server's settings (config.stalwart_config) are tested in tests/test_stalwart_sync.py.


def write_config(tmp_path, extra=""):
    """A bootstrap file (its database here), and `extra`."""
    path = tmp_path / "config.toml"
    path.write_text(f"""
[database]
path = "{(tmp_path / 'db.sqlite').as_posix()}"
{extra}
""", encoding="utf-8")
    return path


def add_server(cfg, name="lab", url=URL, user=USER, refresh_seconds=600, *, password=PASSWORD, by="gbernard"):
    """A Stalwart server as the config page saves it: checked, with its app password."""
    store = Store(cfg.database.path)
    try:
        server = stalwart_config(name, url, user, refresh_seconds, others=cli.configured_stalwart(store))
        store.add_stalwart_server(server, password, by=by)
    finally:
        store.close()
    return server


def forget_password(cfg, server):
    """The app password of a server is gone from the database (nothing else is changed)."""
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(cfg.database.path)) as db, db:
        db.execute("DELETE FROM secret WHERE name = ?", (server.secret,))


def test_what_the_blocks_took_is_still_taken_by_the_config_page(tmp_path):
    """The settings the [[stalwart]] blocks accepted, now checked by stalwart_config, and the
    database finds the app password of a name with "-" (its secret name has "_")."""
    cfg = config_mod.load(write_config(tmp_path))
    server = add_server(cfg, "other-office", "https://mail2.example.test:8443/", "cisco-pdm@example2.test", 300)
    assert (server.url, server.refresh_seconds, server.secret) == ("https://mail2.example.test:8443", 300,
                                                                   "stalwart_other_office")
    store = Store(cfg.database.path)
    try:
        row = store.stalwart_server("other-office")
        assert row.config == server and row.password_set_at and store.secret(server.secret) == PASSWORD
    finally:
        store.close()
    for url in ("https://m.test:abc", "https://m.test:0", "http://m.test", "https://m.test/jmap"):
        with pytest.raises(StalwartProblem) as problem:
            stalwart_config("lab", url, "p@m.test")
        assert problem.value.field == "url"
    with pytest.raises(StalwartProblem, match="already logs in as cisco-pdm@example2.test"):
        add_server(cfg, "other", "https://10.0.0.5", "CISCO-PDM@example2.test")  # one login, another spelling


def test_old_blocks_and_their_secret_files_are_never_read(tmp_path, monkeypatch):
    """A [[stalwart]] block is reported, never read: nothing logs in with its secret file
    (or variable), and the command line names the config page instead."""
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "stalwart_lab").write_text(PASSWORD, encoding="utf-8")
    monkeypatch.setenv("CISCO_PDM_STALWART_LAB", PASSWORD)
    cfg = config_mod.load(write_config(tmp_path, f'[[stalwart]]\nname = "lab"\nurl = "{URL}"\nuser = "{USER}"\n'))
    assert any("System > Stalwart Servers" in note for note in cfg.notes)
    with pytest.raises(ConfigError, match=r"no Stalwart server: add one on the config page \(System > Stalwart "
                                          r"Servers\)"):
        run_cli(cli.cmd_stalwart_books, cfg, server=None)
    server = add_server(cfg)
    forget_password(cfg, server)
    with pytest.raises(SecretError, match="has no app password: set it on the config page"):
        run_cli(cli.cmd_stalwart_show, cfg, server="lab", account="b", book="c1")


# ----- the client ----------------------------------------------------------------


def test_session_and_basic_login():
    fake = FakeStalwart()
    session = run(_with(fake, lambda c: c.session()))
    assert fake.requests[0].url == URL + "/jmap/session"
    assert fake.requests[0].headers["Authorization"].startswith("Basic ")
    assert session.own.id == OWN and session.own.principal_id == OWN
    assert [a.id for a in session.shared()] == ["b"]
    assert session.accounts["b"].name == "alice@example.test" and session.accounts["b"].is_read_only


def test_requests_stay_on_the_configured_server():
    fake = FakeStalwart()
    fake.api_url = "https://elsewhere.example.test/jmap/"  # a session naming another host
    run(_with(fake, lambda c: c.call([("AddressBook/get", {"accountId": "b", "ids": None}, "0")])))
    assert {r.url.host for r in fake.requests} == {"mail.example.test"}


def test_a_refused_login_is_not_tried_again_for_an_hour():
    fake = FakeStalwart()
    fake.password = "app_OTHER"  # Cisco PDM's app password was deleted or changed
    now = [1000.0]

    async def go(client):
        with pytest.raises(StalwartAuthError) as first:
            await client.session()
        assert first.value.retry_in == 3600
        for _ in range(5):  # the next jobs: nothing is sent
            with pytest.raises(StalwartAuthError, match="not sent again for 60 minute"):
                await client.session()
        assert len(fake.requests) == 1
        now[0] += 3600
        with pytest.raises(StalwartAuthError):  # one try after the pause, refused again
            await client.session()
        assert len(fake.requests) == 2
        now[0] += 3600
        fake.password = PASSWORD
        await client.session()  # accepted again
        assert client.refused is None and client.retry_in() is None

    run(_with(fake, go, clock=lambda: now[0]))


def test_busy_server_and_dropped_connection():
    fake = FakeStalwart()
    fake.status_next = [(429, {"type": "about:blank", "title": "Too Many Requests"}, {"Retry-After": "30"})]
    now = [5000.0]

    async def busy(client):
        with pytest.raises(StalwartError, match="busy .*tried again in 30 s"):
            await client.session()
        with pytest.raises(StalwartError, match="asked Cisco PDM to wait"):
            await client.session()  # not sent: the server asked for 30 s
        assert len(fake.requests) == 1
        now[0] += 31
        await client.session()
        assert client.refused is None  # a busy server is not a refused login

    run(_with(fake, busy, clock=lambda: now[0]))
    fake.requests.clear()
    fake.status_next = [(400, {"type": "urn:ietf:params:jmap:error:limit", "limit": "maxConcurrentRequests"}, {})]
    with pytest.raises(StalwartError, match="busy"):
        run(_with(fake, lambda c: c.session()))
    async def dropped(client):
        await client.session()  # the login works
        fake.close_next = 1  # Stalwart closes idle connections: tried once more
        assert (await client.session(refresh=True)).own.id == OWN
        fake.close_next = 2
        with pytest.raises(StalwartError, match="connection closed"):
            await client.session(refresh=True)

    run(_with(fake, dropped))
    fake.close_next = 1  # before any answer (the login not known to work): not tried again
    with pytest.raises(StalwartError, match="connection closed"):
        run(_with(fake, lambda c: c.session()))
    fake.status_next = [(500, {"type": "about:blank", "detail": "oops"}, {})]
    with pytest.raises(StalwartError, match="HTTP 500 oops"):
        run(_with(fake, lambda c: c.session()))


def test_a_changed_session_state_makes_the_session_read_again():
    fake = FakeStalwart()

    async def go(client):
        await client.session()
        await client.call([("AddressBook/get", {"accountId": "b", "ids": None}, "0")])
        assert sum(r.url.path == "/jmap/session" for r in fake.requests) == 1
        fake.accounts["e"] = {"name": "eve@example.test", "description": "", "read_only": True,
                              "books": {"x": {"name": "Eve", "rights": {"mayRead": True}, "cards": []}}}
        await client.call([("AddressBook/get", {"accountId": "b", "ids": None}, "0")])  # its sessionState differs
        session = await client.session()
        assert "e" in session.accounts
        assert sum(r.url.path == "/jmap/session" for r in fake.requests) == 2

    run(_with(fake, go))


def test_too_many_calls_are_refused_before_sending():
    fake = FakeStalwart()
    calls = [("AddressBook/get", {"accountId": "b", "ids": None}, str(i)) for i in range(17)]
    with pytest.raises(StalwartError, match="17 method calls"):
        run(_with(fake, lambda c: c.call(calls)))


def test_parse_session_tolerates_missing_parts():
    s = parse_session({"accounts": {"x": {"name": "me", "isPersonal": True}}}, URL)
    assert s.own.id == "x" and s.max_calls == 16 and s.max_objects == 500 and s.api_path == "/jmap/"
    with pytest.raises(StalwartError, match="no accounts"):
        parse_session({}, URL)


# ----- shared books -----------------------------------------------------------------


def test_shared_books_with_owners_and_rights():
    fake = FakeStalwart()
    fake.accounts["b"]["books"]["c2"] = {"name": "Famille", "rights": {"mayRead": True, "mayWrite": False}, "cards": []}
    fake.accounts["g"] = {"name": "equipe@example.test", "description": "", "read_only": False, "group": True,
                          "books": {"t": {"name": "Équipe", "rights": {"mayRead": True, "mayWrite": True}, "cards": []}}}
    fake.accounts["k"] = {"name": "bob@example.test", "description": "Bob", "read_only": True, "calendar": True}
    found = run(_with(fake, lambda c: shared_books(c, "lab")))
    assert found.own_id == OWN and found.own_name == USER
    assert [(b.account_id, b.book_id, b.name, b.owner, b.owner_name) for b in found.books] == [
        ("b", "c1", "Contacts", "alice@example.test", "Alice Martin"),
        ("b", "c2", "Famille", "alice@example.test", "Alice Martin"),
    ]
    assert found.books[0].rights == frozenset({"mayRead"})
    # the group Cisco PDM belongs to (owner rights): reported, never read
    assert [(r.account_id, r.owner) for r in found.refused] == [("g", "equipe@example.test")]
    assert "AddressBook/get" in fake.calls and found.unknown == {}  # bob shares a calendar only: no book, no error
    assert found.still_shared("b", "c1") is True
    assert found.still_shared("b", "zz") is False  # removed
    assert found.still_shared("gone", "c1") is False  # the owner shares nothing any more
    assert found.still_shared("g", "t") is None  # not read: not known


def test_an_owner_that_cannot_be_listed_now_is_unknown_not_unshared():
    fake = FakeStalwart()
    fake.accounts["b"]["fail"] = "serverFail"
    found = run(_with(fake, lambda c: shared_books(c, "lab")))
    assert found.books == [] and "serverFail" in found.unknown["b"]
    assert found.still_shared("b", "c1") is None  # its entries are kept


def test_many_owners_are_listed_sixteen_per_request():
    fake = FakeStalwart()
    for i in range(40):
        fake.accounts[f"o{i:02}"] = {"name": f"o{i:02}@example.test", "description": "", "read_only": True,
                                     "books": {"b": {"name": "B", "rights": {"mayRead": True}, "cards": []}}}
    found = run(_with(fake, lambda c: shared_books(c, "lab")))
    assert len(found.books) == 41
    posts = [json.loads(r.content) for r in fake.requests if r.method == "POST"]
    assert max(len(p["methodCalls"]) for p in posts) <= 16


# ----- reading a book -----------------------------------------------------------------


def test_read_book_in_pages_of_500():
    fake = FakeStalwart()
    fake.accounts["b"]["books"]["c1"]["cards"] = [
        card(f"id{i}", f"Contact {i:04}", [{"number": f"+3314{i:07d}", "contexts": {"work": True}}])
        for i in range(1203)
    ]
    read = run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))
    assert isinstance(read, type(read)) and read.cards == 1203 and len(read.contacts) == 1203
    assert read.contacts[0] == Contact("Contact 0000", "+33140000000", True, "work")
    gets = [c for p in (json.loads(r.content) for r in fake.requests if r.method == "POST")
            for c in p["methodCalls"] if c[0] == "ContactCard/query"]
    assert [g[1]["position"] for g in gets] == [0, 500, 1000] and all(g[1]["limit"] == 500 for g in gets)


def test_read_book_says_gone_when_unshared():
    fake = FakeStalwart()
    fake.accounts["b"]["books"]["c2"] = {"name": "Famille", "rights": {"mayRead": True}, "cards": []}
    # one of two books unshared: the book is no longer listed
    del fake.accounts["b"]["books"]["c1"]
    assert isinstance(run(_with(fake, lambda c: read_book(c, "b", "c1", "FR"))), Gone)
    # the owner's last book unshared: the account is gone
    fake.accounts["b"]["books"] = {}
    assert isinstance(run(_with(fake, lambda c: read_book(c, "b", "c2", "FR"))), Gone)
    # the owner still shares a calendar only
    fake.accounts["b"]["calendar"] = True
    assert isinstance(run(_with(fake, lambda c: read_book(c, "b", "c2", "FR"))), Gone)


def test_read_book_other_errors_are_not_gone():
    fake = FakeStalwart()
    fake.accounts["b"]["fail"] = "serverFail"
    with pytest.raises(MethodError, match="serverFail"):
        run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))


def test_read_book_starts_again_when_the_book_changes_while_read():
    fake = FakeStalwart()
    book = fake.accounts["b"]["books"]["c1"]
    book["cards"] = [card(f"id{i}", f"C {i}", [{"number": f"+3314{i:07d}"}]) for i in range(600)]
    changes = [1]

    def change_once(server):
        if changes and len([c for c in server.calls if c == "ContactCard/query"]) == 2:
            changes.pop()
            server.state += 1  # the owner edits a card between page 1 and page 2

    fake.accounts["b"]["on_query"] = change_once
    read = run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))
    assert read.cards == 600
    assert [c for c in fake.calls if c == "ContactCard/query"] == ["ContactCard/query"] * 4  # 1 page wasted, 2 kept


# ----- JSContact cards -> entries ----------------------------------------------------------


def test_card_names():
    assert card_name({"name": {"full": "  Élodie   Durand "}}) == "Élodie Durand"
    assert card_name({"name": {"components": [{"kind": "surname", "value": "Durand"},
                                              {"kind": "given", "value": "Élodie"},
                                              {"kind": "title", "value": "Dr"}]}}) == "Élodie Durand"
    assert card_name({"organizations": {"k1": {"name": "Mairie de Nice", "units": [{"name": "Accueil"}]}}}) == (
        "Mairie de Nice")
    assert card_name({"name": {"full": ""}}) == ""


def test_phone_kinds():
    assert phone_kind({"features": {"mobile": True}, "contexts": {"work": True}}) == "mobile"
    assert phone_kind({"contexts": {"private": True}, "features": {"voice": True}}) == "home"
    assert phone_kind({"contexts": {"work": True}}) == "work"
    assert phone_kind({"label": "_$!<Mobile>!$_"}) == "mobile"  # Apple's label, unwrapped
    assert phone_kind({"label": "Bureau"}) == "work"
    assert phone_kind({"contexts": {"pref": True}}) is None  # vCard 3 TYPE=pref: no kind


def test_raw_numbers():
    assert raw_number("tel:+33-1-23-45-67-89;ext=12") == "+33-1-23-45-67-89"
    assert raw_number("TEL:+33140000000") == "+33140000000"
    assert raw_number(" 01 40 00 00 00 ") == "01 40 00 00 00"


def test_card_contacts():
    c = card("1", "Dupont Jean", [
        {"number": "tel:+33-6-12-34-56-78", "features": {"mobile": True}},
        {"number": "01 40 00 00 00", "contexts": {"work": True}, "features": {"voice": True}},
        {"number": "+33 1 40 00 00 01", "features": {"fax": True}},  # fax only: left out
        {"number": "+33 6 00 00 00 01", "features": {"pager": True}},  # pager only: left out
        {"number": "+33140000002", "features": {"fax": True, "voice": True}},  # also voice: kept
        {"number": "06 12 34 56 78"},  # the same number again
        {"number": "2101"},  # an internal number
        {"number": "not a number"},
    ])
    assert card_contacts(c, "FR") == [
        Contact("Dupont Jean", "+33612345678", True, "mobile"),
        Contact("Dupont Jean", "+33140000000", True, "work"),
        Contact("Dupont Jean", "+33140000002", True, None),
        Contact("Dupont Jean", "2101", False, None),
    ]
    assert card_contacts({"id": "g", "kind": "group", "name": {"full": "Équipe"}, "phones": {
        "k1": {"number": "+33140000000"}}}, "FR") == []
    assert card_contacts(card("2", None, [{"number": "+33140000000"}]), "FR") == []  # no name
    # with the outside-line prefix as users dial: "0 01 40 ..." is +33 1 40 ...
    assert card_contacts(card("3", "X", [{"number": "0 01 40 00 00 00"}]), "FR", "0")[0].number == "+33140000000"


def test_card_phones_keep_the_cards_order():
    c = {"id": "1", "name": {"full": "A"}, "phones": {
        "k10": {"number": "+33140000010"}, "k2": {"number": "+33140000002"}, "home-1": {"number": "+33140000099"}}}
    assert [x.number for x in card_contacts(c, "FR")] == ["+33140000010", "+33140000002", "+33140000099"]


def test_cards_are_bounded():
    many = card("1", "N" * 500, [{"number": f"+3314000{i:04d}"} for i in range(30)])
    out = card_contacts(many, "FR")
    assert len(out) == 10 and len(out[0].name) == 100
    assert card_name({"name": {"full": "A\u0000B\u202eC"}}) == "ABC"  # control characters removed


def test_a_name_in_another_language():
    # FN;LANGUAGE=fr:... with no LANGUAGE property: Stalwart puts it in localizations
    assert card_name({"localizations": {"fr": {"name/full": "Élodie Durand"}}}) == "Élodie Durand"


# ----- the command line -------------------------------------------------------------------


@pytest.fixture
def stalwart_cfg(tmp_path, monkeypatch):
    """A Stalwart server set on the config page with Cisco PDM's app password; the command
    line's own clients (cli.stalwart_client, reading it from the database) reach `fake`."""
    cfg = config_mod.load(write_config(tmp_path))
    add_server(cfg)
    fake = FakeStalwart()
    reach(fake, monkeypatch)
    return cfg, fake


def reach(fake, monkeypatch):
    """Every JMAP client the command line makes talks to `fake` (kept in fake.clients); the
    rest is as it is: the app password read from the database, the pause file next to it.
    FakeStalwart refuses any other password than PASSWORD."""
    fake.clients = []

    def client(*args, **kw):
        made = JmapClient(*args, transport=fake.transport(), **kw)
        fake.clients.append(made)
        return made

    monkeypatch.setattr(cli, "JmapClient", client)
    return fake


def run_cli(fn, cfg, **kw):
    import argparse

    async def go():
        ctx = cli.Context(cfg)
        try:
            return await fn(cfg, argparse.Namespace(**kw), ctx)
        finally:
            await ctx.aclose()

    return asyncio.run(go())


def check_line(cfg, name="lab"):
    store = Store(cfg.database.path)
    try:
        return asyncio.run(cli.stalwart_check_line(cfg, store.stalwart_server(name).config, store))
    finally:
        store.close()


def test_cli_books_and_show(stalwart_cfg, capsys):
    cfg, fake = stalwart_cfg
    fake.accounts["b"]["books"]["c1"]["cards"] = [
        card("1", "Dupont Jean", [{"number": "+33612345678", "features": {"mobile": True}}]),
        card("2", None, [{"number": "+33140000000"}]),
    ]
    assert run_cli(cli.cmd_stalwart_books, cfg, server=None) == 0
    out = capsys.readouterr().out
    assert "Cisco PDM's account: cisco-pdm@example.test (id a" in out
    assert "b c1" in out and "'Contacts'" in out and "alice@example.test (Alice Martin)" in out
    assert run_cli(cli.cmd_stalwart_show, cfg, server="lab", account="b", book="c1") == 0
    out = capsys.readouterr().out
    assert "2 card(s), 1 entries, 1 card(s) without a name" in out and "+33612345678" in out and "mobile" in out
    del fake.accounts["b"]["books"]["c1"]
    fake.accounts["b"]["books"]["c9"] = {"name": "Other", "rights": {"mayRead": True}, "cards": []}
    assert run_cli(cli.cmd_stalwart_show, cfg, server="lab", account="b", book="c1") == 1
    assert "no longer shared" in capsys.readouterr().err
    assert len(fake.clients) == 3 and all(c._http.is_closed for c in fake.clients)


def test_cli_check_line(stalwart_cfg):
    cfg, fake = stalwart_cfg
    line = check_line(cfg)
    assert line == "lab (https://mail.example.test): OK as cisco-pdm@example.test, 1 book(s) shared by 1 owner(s)"
    fake.password = "app_WRONG"
    line = check_line(cfg)
    assert "ERROR" in line and "refused Cisco PDM's login" in line and PASSWORD not in line
    # what to do: a new app password on the config page, or the reset once fixed in Stalwart
    assert ("a new app password saved on the config page (System > Stalwart Servers) ends the pause; once fixed in "
            "Stalwart otherwise: cisco-pdm stalwart reset") in line


def test_cli_books_says_what_to_do_after_a_refused_login(stalwart_cfg, capsys):
    cfg, fake = stalwart_cfg
    fake.password = "app_" + "k" * 36
    assert run_cli(cli.cmd_stalwart_books, cfg, server="lab") == 1
    err = capsys.readouterr().err
    assert err.startswith("lab: https://mail.example.test refused Cisco PDM's login")
    assert "a new app password saved on the config page (System > Stalwart Servers) ends the pause" in err
    assert run_cli(cli.cmd_stalwart_books, cfg, server="lab") == 1  # paused: said once, by the client's message
    assert capsys.readouterr().err.count("cisco-pdm stalwart reset") == 1 and len(fake.requests) == 1


def test_cli_unknown_server(stalwart_cfg):
    cfg, fake = stalwart_cfg
    there = r"no Stalwart server named 'x' on the config page \(there are: lab; see \"cisco-pdm stalwart servers\"\)"
    with pytest.raises(ConfigError, match=there):
        run_cli(cli.cmd_stalwart_books, cfg, server="x")
    with pytest.raises(ConfigError, match=there):
        run_cli(cli.cmd_stalwart_show, cfg, server="x", account="b", book="c1")
    with pytest.raises(ConfigError, match=there):
        run_cli(cli.cmd_stalwart_reset, cfg, server="x")
    with pytest.raises(ConfigError, match="named 'Lab'"):  # names are exact, as the sources keep them
        run_cli(cli.cmd_stalwart_books, cfg, server="Lab")
    assert fake.requests == []


def test_cli_servers_lists_what_the_config_page_set(stalwart_cfg, capsys, caplog):
    import logging

    from ciscopdm.stalwart.sync import book_settings

    cfg, fake = stalwart_cfg
    assert run_cli(cli.cmd_stalwart_servers, cfg) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("lab              https://mail.example.test  Cisco PDM's account: cisco-pdm@example.test, "
                               "read every 10 min, app password set 20")
    assert lines[0].endswith(" by gbernard, 0 “Stalwart Address Book” source(s)")
    assert lines[1:] == ["(set on the config page (System > Stalwart Servers); the books shared with Cisco PDM: "
                         "cisco-pdm stalwart books)"]
    other = add_server(cfg, "other-office", "https://mail2.example.test:8443", "cisco-pdm@example2.test", 90, by=None)
    forget_password(cfg, other)
    store = Store(cfg.database.path)
    try:
        key = store.add_shared("Perso")
        ids = [store.add_source(key, "stalwart", "C", settings=book_settings(name, "b", "c1"))
               for name in ("lab", "lab", "gone")]
        store.add_source(key, "manual", "Saisie", settings={})  # not a Stalwart source
    finally:
        store.close()
    with caplog.at_level(logging.DEBUG):
        assert run_cli(cli.cmd_stalwart_servers, cfg) == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[0].startswith("lab ")  # by name
    assert lines[0].endswith(" by gbernard, 2 “Stalwart Address Book” source(s)")
    assert lines[1].startswith("other-office     https://mail2.example.test:8443  Cisco PDM's account: "
                               "cisco-pdm@example2.test, read every 90 s, no app password: set it on the config page, "
                               "0 “Stalwart Address Book” source(s)")
    assert lines[2] == (f"gone             not on the config page: 1 “Stalwart Address Book” source(s) read by nothing "
                        f"(source {ids[2]}): remove them, or add the server again")
    assert len(lines) == 4
    assert PASSWORD not in captured.out + captured.err + caplog.text
    assert fake.requests == []  # nothing asked of Stalwart


def test_cli_help_sends_to_the_config_page(capsys):
    """No command adds or changes a server, and the help says where it is done; nothing
    speaks of [[stalwart]] blocks or secret files any more."""
    parser = cli._parser()
    assert parser.parse_args(["stalwart", "servers"]).func is cli.cmd_stalwart_servers
    with pytest.raises(SystemExit):
        parser.parse_args(["stalwart", "servers", "lab"])
    helps = []
    for argv in (["stalwart"], ["stalwart", "servers"], ["stalwart", "books"], ["stalwart", "show"],
                 ["stalwart", "reset"], ["source", "add-stalwart"]):
        with pytest.raises(SystemExit):
            parser.parse_args([*argv, "--help"])
        helps.append(" ".join(capsys.readouterr().out.split()))
    assert "Servers are added and changed on the config page only" in helps[1]
    assert "no command adds or changes a server" in helps[0] and "System > Stalwart Servers" in helps[0]
    assert all('as set on the config page (see "cisco-pdm stalwart servers")' in h for h in helps[2:])
    for text in [*helps, cli.__doc__]:
        assert "[[stalwart]]" not in text and "secret file" not in text and "refresh_seconds" not in text
    assert "cisco-pdm stalwart servers" in cli.__doc__ and "System > Stalwart Servers" in cli.__doc__


def test_cli_servers_without_any(tmp_path, capsys):
    cfg = config_mod.load(write_config(tmp_path))
    assert run_cli(cli.cmd_stalwart_servers, cfg) == 0
    assert capsys.readouterr().out == "no Stalwart server: add one on the config page (System > Stalwart Servers)\n"
    for fn, kw in ((cli.cmd_stalwart_books, {"server": None}), (cli.cmd_stalwart_reset, {"server": None}),
                   (cli.cmd_stalwart_show, {"server": "lab", "account": "b", "book": "c1"})):
        with pytest.raises(ConfigError, match=r"^no Stalwart server: add one on the config page \(System > "
                                              r"Stalwart Servers\)$"):
            run_cli(fn, cfg, **kw)


def test_cli_a_server_without_an_app_password(stalwart_cfg, capsys):
    """Saved on the config page, but its app password is gone: each command says so and
    where to set it, and nothing is sent to Stalwart."""
    cfg, fake = stalwart_cfg
    forget_password(cfg, StalwartConfig("lab", URL, USER))
    said = "Stalwart server lab has no app password: set it on the config page (System > Stalwart Servers)"
    assert check_line(cfg) == f"lab (https://mail.example.test): ERROR {said}"
    assert run_cli(cli.cmd_stalwart_books, cfg, server=None) == 1
    assert capsys.readouterr().err == f"lab: {said}\n"
    with pytest.raises(SecretError, match=re.escape(said)):
        run_cli(cli.cmd_stalwart_show, cfg, server="lab", account="b", book="c1")
    assert run_cli(cli.cmd_stalwart_reset, cfg, server="lab") == 0  # needs no password
    assert fake.requests == [] and fake.clients == []


# ----- review fixes: refused logins, limits, hostile answers -------------------------------


@pytest.mark.parametrize("setup, why", [
    (lambda f: setattr(f, "ip_allowed", False), "HTTP 403, Cisco PDM's address is not allowed"),
    (lambda f: f.status_next.append((429, {"type": "about:blank", "title": "Too Many Authentication Attempts"}, {})),
     "HTTP 429, too many failed logins"),
])
def test_403_and_auth_bans_pause_like_401(setup, why):
    """Stalwart answers 403 when the app password's allowedIps does not match, and
    counts it toward the ban: it must pause like a wrong password."""
    fake = FakeStalwart()
    setup(fake)
    now = [1000.0]

    async def go(client):
        with pytest.raises(StalwartAuthError, match=why):
            await client.session()
        with pytest.raises(StalwartAuthError, match="not sent again"):
            await client.session()
        assert len(fake.requests) == 1

    run(_with(fake, go, clock=lambda: now[0]))


def test_the_pause_is_shared_by_every_cisco_pdm_process(tmp_path):
    fake = FakeStalwart()
    fake.password = "app_" + "B2" * 18
    pause = tmp_path / "stalwart-pause.json"
    now = [1000.0]
    with pytest.raises(StalwartAuthError):
        run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: now[0]))
    # a second process (cisco-pdm check, a restart): nothing is sent during the pause
    with pytest.raises(StalwartAuthError, match="not sent again"):
        run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: now[0] + 600))
    assert len(fake.requests) == 1
    # after the pause, one try; a server error does not end the pause...
    fake.password = PASSWORD
    fake.status_next = [(500, {"detail": "oops"}, {})]
    with pytest.raises(StalwartError, match="HTTP 500"):
        run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: now[0] + 3601))
    assert "refused" in pause.read_text()
    # ...only a real answer does
    run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: now[0] + 3602))
    assert json.loads(pause.read_text())[USER]["state"] == "ok"


@pytest.mark.parametrize("api_url, path", [
    ("@evil.example.test/jmap/", "/jmap/"), ("//evil.example.test/jmap/", "/jmap/"), ("jmap/", "/jmap/"),
    ("/jmap/ x", "/jmap/"), ("https://evil.example.test@/x/", "/x/"), ("https://elsewhere.test/api/", "/api/"),
])
def test_a_hostile_api_url_never_moves_the_credentials(api_url, path):
    fake = FakeStalwart()
    fake.api_url = api_url
    try:  # the fake serves /jmap/ only: other paths answer 404, and that is fine here
        run(_with(fake, lambda c: c.call([("AddressBook/get", {"accountId": "b", "ids": None}, "0")])))
    except StalwartError as exc:
        assert "HTTP 404" in str(exc) and path != "/jmap/"
    assert all(r.url.host == "mail.example.test" and not r.url.userinfo for r in fake.requests)
    assert fake.requests[-1].url.path == path


def test_answers_too_large_or_not_json():
    fake = FakeStalwart()
    with pytest.raises(StalwartError, match="answer too large"):
        run(_with(fake, lambda c: c.session(), max_answer_bytes=100))

    def nested(request):
        return httpx.Response(200, content=b"[" * 100_000 + b"]" * 100_000)

    async def go():
        async with JmapClient(URL, USER, PASSWORD, transport=httpx.MockTransport(nested)) as client:
            await client.session()

    with pytest.raises(StalwartError, match="not JSON"):
        run(go())


def test_rights_are_decided_per_book():
    fake = FakeStalwart()
    fake.accounts["b"]["read_only"] = False  # alice also lets Cisco PDM write in a calendar
    fake.accounts["b"]["books"]["w"] = {"name": "Équipe", "rights": {"mayRead": True, "mayWrite": True}, "cards": []}
    found = run(_with(fake, lambda c: shared_books(c, "lab")))
    assert [b.book_id for b in found.books] == ["c1"]  # the read-only book is read
    assert [(r.book_id, r.book_name) for r in found.refused] == [("w", "Équipe")]
    assert found.still_shared("b", "c1") is True and found.still_shared("b", "w") is None
    del fake.accounts["b"]["books"]["c1"]  # unshared later: it is emptied although the account is not read-only
    found = run(_with(fake, lambda c: shared_books(c, "lab")))
    assert found.still_shared("b", "c1") is False


def test_cisco_pdm_without_contact_rights_knows_nothing():
    fake = FakeStalwart()
    session = fake.session
    fake.session = lambda: {**session(), "capabilities": {"urn:ietf:params:jmap:core": {}}}
    with pytest.raises(StalwartError, match="may not read address books"):
        run(_with(fake, lambda c: shared_books(c, "lab")))


def test_a_malformed_listing_is_unknown_not_unshared():
    fake = FakeStalwart()
    fake.accounts["b"]["malformed"] = True
    found = run(_with(fake, lambda c: shared_books(c, "lab")))
    assert found.still_shared("b", "c1") is None and "without an id" in found.unknown["b"]


def test_owner_names_are_asked_by_id_in_chunks():
    fake = FakeStalwart()
    for i in range(600):
        fake.accounts[f"o{i:03}"] = {"name": f"o{i:03}@example.test", "description": f"Owner {i}", "read_only": True,
                                     "books": {"b": {"name": "B", "rights": {"mayRead": True}, "cards": []}}}
    found = run(_with(fake, lambda c: shared_books(c, "lab")))
    assert len(found.books) == 601 and {b.owner_name for b in found.books if b.account_id == "o599"} == {"Owner 599"}
    assert fake.calls.count("Principal/get") == 2


def test_read_book_refuses_more_than_read_rights_and_unclear_answers():
    from ciscopdm.stalwart.cards import NotReadOnly

    fake = FakeStalwart()
    fake.accounts["b"]["books"]["c1"]["rights"] = {"mayRead": True, "mayShare": True}
    with pytest.raises(NotReadOnly, match="may also share there") as refused:  # in words, not "mayShare"
        run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))
    assert refused.value.words == ["share"]
    fake.accounts["b"]["books"]["c1"]["rights"] = {"mayRead": True}
    fake.accounts["b"]["silent"] = True  # neither listed nor not found: never "gone"
    with pytest.raises(StalwartError, match="neither lists it nor says it is gone"):
        run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))


def test_read_book_when_the_server_caps_query_pages():
    fake = FakeStalwart()
    fake.max_query = 200  # maxQueryResults below 500: Stalwart cuts each page and says so in "limit"
    fake.accounts["b"]["books"]["c1"]["cards"] = [card(f"i{i}", f"C {i}", [{"number": f"+3314{i:07d}"}])
                                                  for i in range(1203)]
    read = run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))
    assert read.cards == 1203


def test_secrets_must_be_app_passwords(tmp_path):
    from ciscopdm.stalwart.client import check_app_password

    assert check_app_password(PASSWORD, "s") == PASSWORD
    for bad in ("hunter2", PASSWORD + " ", "app_short", " " + PASSWORD, PASSWORD[:-1], PASSWORD + "a",
                PASSWORD.upper(), "app_" + "4" * 36):
        with pytest.raises(SecretError, match="not a Stalwart app password"):
            check_app_password(bad, "stalwart_lab")
    cfg = config_mod.load(write_config(tmp_path))
    server = add_server(cfg, password="the AD password")  # saved by hand: the config page refuses it
    store = Store(cfg.database.path)
    try:
        with pytest.raises(SecretError, match=r"the app password saved for the Stalwart server lab is not a "
                                              r"Stalwart app password .*: set it again on the config page") as refused:
            cli.stalwart_client(cfg, server, store)
        assert "the AD password" not in str(refused.value)  # never shown, even when wrong
        line = asyncio.run(cli.stalwart_check_line(cfg, server, store))
        assert "ERROR the app password saved" in line and "the AD password" not in line
        store.set_secret(server.secret, PASSWORD, by="gbernard")  # as the config page saves a new one
        client = cli.stalwart_client(cfg, server, store)
        asyncio.run(client.aclose())
    finally:
        store.close()


# ----- second review: the pause file, exact secrets, odd answers ------------------------------


def test_nothing_is_sent_when_the_pause_cannot_be_shared(tmp_path):
    """A pause file that cannot be written (a missing folder, files left by root) would let
    every process try a refused login: Cisco PDM sends nothing then."""
    fake = FakeStalwart()
    pause = tmp_path / "missing-dir" / "stalwart-pause.json"
    with pytest.raises(StalwartError, match="nothing is sent"):
        run(_with(fake, lambda c: c.session(), pause_file=pause))
    assert fake.requests == []


def test_a_corrupt_pause_file_pauses_one_hour_then_is_replaced(tmp_path):
    import os

    fake = FakeStalwart()
    pause = tmp_path / "stalwart-pause.json"
    pause.write_text("{", encoding="utf-8")
    os.utime(pause, (1000.0, 1000.0))
    with pytest.raises(StalwartAuthError, match="could not be read"):
        run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: 1000.0 + 60))
    assert fake.requests == [] and (tmp_path / "stalwart-pause.json.bad").read_text() == "{"
    run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: 1000.0 + 3601))
    assert json.loads(pause.read_text())[USER]["state"] == "ok"


def test_reset_after_the_app_password_is_fixed(tmp_path, capsys):
    fake = FakeStalwart()
    pause = tmp_path / "stalwart-pause.json"
    old_secret = "app_" + "c" * 36

    async def old_login():
        async with JmapClient(URL, USER, old_secret, transport=fake.transport(), pause_file=pause) as client:
            await client.session()

    with pytest.raises(StalwartAuthError):
        run(old_login())  # the app password was deleted in Stalwart
    with pytest.raises(StalwartAuthError, match="System > Stalwart Servers, ends the pause"):
        run(_with(fake, lambda c: c.session(), pause_file=pause))  # a new secret waits too (one login, one pause)
    from ciscopdm.stalwart.client import reset_pause

    assert reset_pause(pause, "https://MAIL.example.test/", USER) is True  # the admin fixed it
    run(_with(fake, lambda c: c.session(), pause_file=pause))
    assert len(fake.requests) == 2 and reset_pause(pause, URL, USER) is False


def test_a_pause_stamped_in_the_future_lasts_an_hour_from_now(tmp_path):
    from ciscopdm.stalwart.client import AuthPause

    path = tmp_path / "p.json"
    path.write_text(json.dumps({"k": {"at": 999_999.0, "state": "refused", "reason": "x"}}))  # the clock was ahead
    now = [1000.0]
    pause = AuthPause(path, "k", 3600, clock=lambda: now[0])
    assert pause.waiting()[0] == 3600
    assert json.loads(path.read_text())["k"]["at"] == 1000.0  # stored back as now
    now[0] += 3601
    assert pause.waiting() is None


def test_one_pause_per_server_whatever_its_url_spelling(tmp_path):
    fake = FakeStalwart()
    wrong = "app_" + "d" * 36
    pause = tmp_path / "stalwart-pause.json"

    async def login(url, user):
        async with JmapClient(url, user, wrong, transport=fake.transport(), pause_file=pause) as client:
            await client.session()

    with pytest.raises(StalwartAuthError):
        run(login(URL, USER))
    with pytest.raises(StalwartAuthError, match="not sent again"):  # same server and login, other spelling
        run(login("https://MAIL.example.test:443", USER.upper()))
    assert len(fake.requests) == 1


def test_busy_is_honoured_after_a_pause_ended(tmp_path):
    fake = FakeStalwart()
    fake.password = "app_" + "e" * 36
    pause = tmp_path / "stalwart-pause.json"
    now = [1000.0]
    with pytest.raises(StalwartAuthError):
        run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: now[0]))
    now[0] += 3601
    fake.status_next = [(429, {"title": "Too Many Requests"}, {"Retry-After": "120"})]

    async def go(client):
        with pytest.raises(StalwartError, match="busy"):
            await client.session()
        with pytest.raises(StalwartError, match="asked Cisco PDM to wait"):
            await client.session()

    run(_with(fake, go, pause_file=pause, clock=lambda: now[0]))


def test_no_compressed_answers():
    fake = FakeStalwart()
    run(_with(fake, lambda c: c.session()))
    assert fake.requests[0].headers["Accept-Encoding"] == "identity"


def test_a_malformed_session_account_decides_nothing():
    fake = FakeStalwart()
    session = fake.session
    fake.session = lambda: {**session(), "accounts": {**session()["accounts"], "z": "not an object"}}
    with pytest.raises(StalwartError, match="malformed account"):
        run(_with(fake, lambda c: shared_books(c, "lab")))


def test_an_unparsable_api_url():
    s = parse_session({"accounts": {"x": {"name": "me", "isPersonal": True}}, "apiUrl": "https://[x/jmap/"}, URL)
    assert s.api_path == "/jmap/"
    s = parse_session({"accounts": {"x": {"name": "me", "isPersonal": True}}, "apiUrl": "/" + "a" * 5000}, URL)
    assert s.api_path == "/jmap/"


def test_a_listed_book_cisco_pdm_cannot_read_is_not_unshared():
    fake = FakeStalwart()
    fake.accounts["b"]["books"]["c1"]["rights"] = {"mayRead": False}  # Read without ReadItems (a CardDAV ACL)
    found = run(_with(fake, lambda c: shared_books(c, "lab")))
    assert found.books == [] and found.still_shared("b", "c1") is None
    assert "may not read it (rights: none)" in found.refused[0].reason  # the CLI and the page


def test_a_refusal_names_the_rights_in_words():
    rights = frozenset({"mayRead", "mayShare", "mayWrite", "maySetMetadata"})
    assert refusal("rights", rights).startswith("Cisco PDM may also write, share, change metadata there (")


def test_the_phone_cap_counts_kept_numbers_only():
    phones = [{"number": f"+3314000{i:04d}", "features": {"fax": True}} for i in range(12)]
    phones.append({"number": "+33612345678", "features": {"mobile": True}})
    assert [c.number for c in card_contacts(card("1", "A", phones), "FR")] == ["+33612345678"]


def test_cards_missing_before_total_are_an_error():
    fake = FakeStalwart()
    fake.accounts["b"]["books"]["c1"]["cards"] = [card(f"i{i}", f"C {i}", [{"number": f"+3314{i:07d}"}])
                                                  for i in range(600)]
    query = fake.ContactCard_query

    def short_answer(args):
        out = query(args)
        if args.get("position"):
            out["ids"] = []  # the server counted 600 cards but gives none after 500
        return out

    fake.ContactCard_query = short_answer
    with pytest.raises(StalwartError, match="500 of 600 cards given"):
        run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))


def test_a_bad_ca_file_names_the_stalwart_server(tmp_path):
    cfg = config_mod.load(write_config(tmp_path))
    # not set from the config page yet (a PEM field, when a private CA is needed)
    server = dataclasses.replace(add_server(cfg), ca_file=Path("/nowhere/ca.pem"))
    store = Store(cfg.database.path)
    try:
        with pytest.raises(ConfigError, match="Stalwart server lab: cannot load ca_file"):
            cli.stalwart_client(cfg, server, store)
        line = asyncio.run(cli.stalwart_check_line(cfg, server, store))
    finally:
        store.close()
    assert "ERROR Stalwart server lab: cannot load ca_file" in line and "[[stalwart]]" not in line


# ----- third review: one try per hour across processes and secrets ----------------------------


def test_two_wrong_secrets_in_turn_both_wait(tmp_path):
    fake = FakeStalwart()
    pause = tmp_path / "stalwart-pause.json"

    async def login(secret):
        async with JmapClient(URL, USER, secret, transport=fake.transport(), pause_file=pause) as client:
            await client.session()

    x, y = "app_" + "x" * 36, "app_" + "y" * 36
    for secret in (x, y, x, y, x, y):  # e.g. an old secret left in a cron job's environment
        with pytest.raises(StalwartAuthError):
            run(login(secret))
    assert len(fake.requests) == 1  # one login, one pause, whatever the secret


def test_only_one_process_makes_the_try_after_the_pause(tmp_path):
    from ciscopdm.stalwart.client import AuthPause, PauseWaiting

    path = tmp_path / "p.json"
    now = [1000.0]
    first = AuthPause(path, "k", 3600, clock=lambda: now[0])
    first.refused("refused")
    now[0] += 3601
    second = AuthPause(path, "k", 3600, clock=lambda: now[0])
    claim = first.begin()  # the hour is over: this process claims the try
    assert claim is not None
    with pytest.raises(PauseWaiting):
        second.begin()  # the other one waits another hour
    first.release(claim)  # the try never reached the server: given back
    assert second.begin() is not None


def test_a_release_never_undoes_another_refusal(tmp_path):
    from ciscopdm.stalwart.client import AuthPause, PauseWaiting

    path = tmp_path / "p.json"
    now = [1000.0]
    a = AuthPause(path, "k", 3600, clock=lambda: now[0])
    a.refused("refused")
    now[0] += 3601
    claim = a.begin()
    now[0] += 1
    AuthPause(path, "k", 3600, clock=lambda: now[0]).refused("refused again")  # another process, meanwhile
    a.release(claim)  # not this claim any more: left as it is
    with pytest.raises(PauseWaiting):
        AuthPause(path, "k", 3600, clock=lambda: now[0]).begin()


def test_a_try_that_never_left_is_given_back(tmp_path):
    fake = FakeStalwart()
    pause = tmp_path / "stalwart-pause.json"
    wrong = "app_" + "w" * 36
    now = [1000.0]

    async def login():
        async with JmapClient(URL, USER, wrong, transport=fake.transport(), pause_file=pause,
                              clock=lambda: now[0]) as client:
            await client.session()

    with pytest.raises(StalwartAuthError):
        run(login())
    now[0] += 3601
    fake.connect_fail = 1  # the one try cannot connect: it never reached the server
    with pytest.raises(StalwartError, match="connection refused"):
        run(login())
    assert len(fake.requests) == 1
    with pytest.raises(StalwartAuthError, match="HTTP 401") as again:  # so another try is made at once
        run(login())
    assert len(fake.requests) == 2 and "not sent again" not in str(again.value)


def test_read_book_refuses_incomplete_card_answers():
    fake = FakeStalwart()
    fake.accounts["b"]["books"]["c1"]["cards"] = [card("1", "A", [{"number": "+33140000000"}])]
    get = fake.ContactCard_get
    fake.ContactCard_get = lambda args: {**get(args), "list": None}  # no list: never "no cards"
    with pytest.raises(StalwartError, match="malformed ContactCard/get"):
        run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))
    fake.ContactCard_get = lambda args: {**get(args), "list": []}  # fewer cards than the query listed
    with pytest.raises(StalwartError, match="gave 0 of 1 cards"):
        run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))
    query = fake.ContactCard_query
    fake.ContactCard_get = get
    fake.ContactCard_query = lambda args: {k: v for k, v in query(args).items() if k != "total"}
    with pytest.raises(StalwartError, match="malformed ContactCard/query answer .total."):
        run(_with(fake, lambda c: read_book(c, "b", "c1", "FR")))


def test_check_line_counts_kinds_and_notes(stalwart_cfg):
    cfg, fake = stalwart_cfg
    fake.accounts["b"]["books"]["u"] = {"name": "U", "rights": {"mayRead": False}, "cards": []}
    fake.accounts["b"]["read_only"] = False
    line = check_line(cfg)
    assert "1 book(s) listed but not readable" in line and "1 note(s)" in line and "cisco-pdm stalwart books" in line
    assert "more than read rights" not in line


def test_a_full_disk_sends_nothing(tmp_path, monkeypatch):
    from ciscopdm.stalwart.client import AuthPause

    def no_space(self, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(AuthPause, "_replace", no_space)
    fake = FakeStalwart()
    with pytest.raises(StalwartError, match="nothing is sent"):
        run(_with(fake, lambda c: c.session(), pause_file=tmp_path / "stalwart-pause.json"))
    assert fake.requests == []


def test_an_unreadable_file_pauses_every_server(tmp_path):
    import os

    from ciscopdm.stalwart.client import AuthPause, PauseWaiting

    path = tmp_path / "p.json"
    path.write_text("", encoding="utf-8")  # emptied by a crash
    os.utime(path, (1000.0, 1000.0))
    lab = AuthPause(path, "https://lab x", 3600, clock=lambda: 1100.0)
    with pytest.raises(PauseWaiting):
        lab.begin()
    other = AuthPause(path, "https://branch y", 3600, clock=lambda: 1100.0)
    with pytest.raises(PauseWaiting):  # the other server's pause was lost with the file: it waits too
        other.begin()
    assert (tmp_path / "p.json.bad").exists()


def test_no_retry_during_the_one_try_after_a_pause(tmp_path):
    fake = FakeStalwart()
    pause = tmp_path / "stalwart-pause.json"
    now = [1000.0]
    fake.password = "app_" + "q" * 36
    with pytest.raises(StalwartAuthError):
        run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: now[0]))
    now[0] += 3601
    fake.password = PASSWORD
    fake.close_next = 1  # the one try is cut after it was sent: it may have been refused
    with pytest.raises(StalwartError, match="connection closed"):
        run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: now[0]))
    with pytest.raises(StalwartAuthError, match="not sent again"):  # so the try is used: wait another hour
        run(_with(fake, lambda c: c.session(), pause_file=pause, clock=lambda: now[0]))
    assert len(fake.requests) == 2


def test_cli_reset(stalwart_cfg, capsys):
    cfg, fake = stalwart_cfg
    assert run_cli(cli.cmd_stalwart_reset, cfg, server=None) == 0
    assert capsys.readouterr().out == "lab: no pause\n"
    fake.password = "app_" + "r" * 36  # the app password was deleted in Stalwart
    assert check_line(cfg).startswith("lab (https://mail.example.test): ERROR")
    fake.password = PASSWORD  # fixed in Stalwart
    assert "not sent again" in check_line(cfg)  # the pause, shared through the file next to the database
    assert run_cli(cli.cmd_stalwart_reset, cfg, server="lab") == 0
    assert capsys.readouterr().out == "lab: the pause after a refused login is ended: the next request tries again\n"
    assert ": OK as cisco-pdm@example.test" in check_line(cfg)


def test_the_stalwart_commands_want_an_absolute_database_path(tmp_path):
    """The service and every command line run must find the same pause file, next to the
    database: a relative database.path is refused as soon as a server is used."""
    cfg = config_mod.load(write_config(tmp_path))
    add_server(cfg)
    relative = dataclasses.replace(cfg, database=dataclasses.replace(cfg.database, path=Path("cisco-pdm.db")))
    with pytest.raises(ConfigError, match="database.path must be an absolute path"):
        cli.stalwart_pause_file(relative)
    store = Store(cfg.database.path)
    try:
        line = asyncio.run(cli.stalwart_check_line(relative, store.stalwart_server("lab").config, store))
    finally:
        store.close()
    assert line == ("lab (https://mail.example.test): ERROR database.path must be an absolute path to use Stalwart "
                    "servers")


def test_an_answer_never_ends_a_refusal_stored_after_it_was_sent(tmp_path):
    """Process A (good secret) has a request in flight; process B (an old secret) is refused
    meanwhile. A's answer must not end B's pause: only a claimed try's answer does."""
    from ciscopdm.stalwart.client import AuthPause, PauseWaiting

    path = tmp_path / "p.json"
    now = [1000.0]
    a = AuthPause(path, USER, 3600, clock=lambda: now[0])
    b = AuthPause(path, USER, 3600, clock=lambda: now[0])
    assert a.begin() is None  # A sends: no pause
    now[0] += 1
    b.refused("refused")  # B is refused while A waits for its answer
    now[0] += 1
    assert a.cleared(None) is False  # A's answer proves nothing about B's later refusal
    assert b.waiting() is not None
    with pytest.raises(PauseWaiting):
        a.begin()  # A's next request waits too
    now[0] += 3601
    claim = a.begin()  # the hour is over: A claims the try
    assert a.cleared(claim) is True and b.waiting() is None  # answered: the login works again


def test_a_claim_finds_the_pause_ended_meanwhile(tmp_path, monkeypatch):
    from ciscopdm.stalwart.client import AuthPause

    path = tmp_path / "p.json"
    now = [1000.0]
    pause = AuthPause(path, USER, 3600, clock=lambda: now[0])
    pause.refused("refused")
    now[0] += 3601
    real = AuthPause._current
    calls = []

    def reset_in_between(self):
        out = real(self)
        calls.append(1)
        if len(calls) == 2:  # after begin() saw the expired pause, before its claim
            AuthPause(path, USER, 3600, clock=lambda: now[0]).reset()
        return out

    monkeypatch.setattr(AuthPause, "_current", reset_in_between)
    assert pause.begin() is None  # no claim, no "login refused" for an hour


def test_an_unreadable_file_is_never_left_missing(tmp_path, monkeypatch):
    import os

    from ciscopdm.stalwart.client import AuthPause, PauseWaiting

    path = tmp_path / "p.json"
    path.write_text("not json", encoding="utf-8")
    os.utime(path, (1000.0, 1000.0))
    pause = AuthPause(path, "other", 3600, clock=lambda: 1100.0)
    with pytest.raises(PauseWaiting):
        pause.begin()
    assert path.exists() and "*" in json.loads(path.read_text())  # replaced, never removed
    assert (tmp_path / "p.json.bad").read_text() == "not json"


def test_after_an_unreadable_file_each_login_ends_the_pause_for_itself(tmp_path):
    import os

    from ciscopdm.stalwart.client import AuthPause, PauseWaiting

    path = tmp_path / "p.json"
    path.write_text("", encoding="utf-8")
    os.utime(path, (1000.0, 1000.0))
    clock = lambda: 4601.0  # noqa: E731
    lab = AuthPause(path, "lab", 3600, clock)
    assert lab.begin() is not None  # the hour is over: lab claims its own try
    other1, other2 = AuthPause(path, "branch", 3600, clock), AuthPause(path, "branch", 3600, clock)
    assert other1.begin() is not None  # branch still needs its own single claim
    with pytest.raises(PauseWaiting):
        other2.begin()
    lab.reset()  # reset of one login leaves the others as they are
    with pytest.raises(PauseWaiting):
        AuthPause(path, "branch", 3600, clock).begin()


def test_a_passing_read_failure_is_not_a_corrupt_file(tmp_path, monkeypatch):
    from ciscopdm.stalwart.client import AuthPause

    path = tmp_path / "p.json"
    path.write_text("{}", encoding="utf-8")
    pause = AuthPause(path, USER, 3600, clock=lambda: 1000.0)
    real = AuthPause._read
    failures = [1]

    def flaky(self):
        if failures:
            failures.pop()
            return None
        return real(self)

    monkeypatch.setattr(AuthPause, "_read", flaky)
    assert pause.waiting() is None and not (tmp_path / "p.json.bad").exists()


def test_one_pause_per_login_whatever_the_host(tmp_path):
    fake = FakeStalwart()
    pause = tmp_path / "stalwart-pause.json"
    wrong = "app_" + "h" * 36

    async def login(url):
        async with JmapClient(url, USER, wrong, transport=fake.transport(), pause_file=pause) as client:
            await client.session()

    with pytest.raises(StalwartAuthError):
        run(login(URL))
    with pytest.raises(StalwartAuthError, match="not sent again"):  # the same Stalwart through its address
        run(login("https://10.0.0.5"))
    assert len(fake.requests) == 1
