"""The command line for “Stalwart Address Book” sources: source add-stalwart, source refresh/show/preview
with Stalwart sources, cisco-pdm phone, stalwart books, check and serve (moved here from
tests/test_personal_cli.py, with the "cisco-pdm personal" commands gone).

Someone's address book is their own data: their names and numbers never reach a log, and the commands
that read them print counts only ("cisco-pdm stalwart show" excepted, which is asked for).
The Stalwart servers are set on the config page (in the database, with Cisco PDM's app
password on each): no command ever prints or logs an app password.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from types import SimpleNamespace

import pytest

from ciscopdm import cli
from ciscopdm.config import ConfigError, StalwartConfig
from ciscopdm.contacts import Contact
from ciscopdm.cucm import soap
from ciscopdm.stalwart.client import StalwartError
from ciscopdm.stalwart.sync import GONE, book_settings
from ciscopdm.store import Store
from tests.conftest import K1, K2
from tests.test_cli import FailingRis, FakeContext, make, run
from tests.test_inventory import FakeAxl
from tests.test_stalwart import PASSWORD, FakeStalwart, add_server, card, forget_password, reach

SERVER = StalwartConfig("lab", "https://mail.example.test", "cisco-pdm@example.test")
NAME, NUMBER = "Bob Durand", "+33612345678"  # in Alice's book: never in a log
C = [Contact("Ligne", "+33140000999", True)]


# ----- helpers ---------------------------------------------------------------------------


@pytest.fixture
def fake(monkeypatch):
    """A Stalwart server where Alice shares her book "c1" read-only; the clients made (the
    command line's own, logging in with the app password saved in the database)."""
    server = FakeStalwart()
    server.accounts["b"]["books"]["c1"]["cards"] = [
        card("1", NAME, [{"number": "+33 6 12 34 56 78", "features": {"mobile": True}}]),
        card("2", None, [{"number": "+33140000000"}]),  # no name: skipped
    ]
    return reach(server, monkeypatch)


def setup(tmp_path, stalwart=True):
    """The configuration; with `stalwart`, the server "lab" is set on the config page (in
    the database, with Cisco PDM's app password), unless it already is."""
    cfg, _ = make(tmp_path)
    if stalwart:
        with Db(tmp_path) as store:
            known = store.stalwart_server(SERVER.name) is not None
        if not known:
            assert add_server(cfg, SERVER.name, SERVER.url, SERVER.user) == SERVER
    return cfg


def go(tmp_path, cfg, func, **kw):
    """Run one command with a fresh context, as each command line run is."""
    return run(func, cfg, FakeContext(cfg, tmp_path / "db"), **kw)


class Db:
    """The database between commands."""

    def __init__(self, tmp_path):
        self.path = tmp_path / "db"

    def __enter__(self) -> Store:
        self.store = Store(self.path)
        return self.store

    def __exit__(self, *exc):
        self.store.close()


def add_book(tmp_path, cfg, number, **kw):
    return go(tmp_path, cfg, cli.cmd_source_add_stalwart, number=number, server="lab", account=kw.get("account", "b"),
              book=kw.get("book", "c1"), name=kw.get("name"))


def shared(tmp_path, label="Contacts de David"):
    """An additional directory (the first one of a test: K1), where a person's book goes now."""
    with Db(tmp_path) as store:
        return store.add_shared(label)


def private(text):
    return NAME not in text and NUMBER not in text and "+33 6 12" not in text


# ----- parsing ---------------------------------------------------------------------------


def test_the_new_commands_parse():
    parser = cli._parser()
    args = parser.parse_args(["source", "add-stalwart", K1, "lab", "b", "c1", "--name", "Famille"])
    assert (args.func, args.number, args.server, args.account, args.book, args.name) == (
        cli.cmd_source_add_stalwart, K1, "lab", "b", "c1", "Famille")


@pytest.mark.parametrize("argv", [["personal", "list"], ["personal", "add", "Perso", "--user", "dlee"],
                                  ["personal", "remove", "u7m2q9x4tz3bk", "--yes"]])
def test_cisco_pdm_personal_is_no_command_any_more(argv, capsys):
    """The personal directories were removed: "cisco-pdm personal" is refused as any unknown
    command, by the parser, before anything is opened."""
    with pytest.raises(SystemExit) as refused:
        cli._parser().parse_args(argv)
    assert refused.value.code == 2 and "invalid choice: 'personal'" in capsys.readouterr().err
    assert not [name for name in dir(cli) if "personal" in name.lower()]


# ----- directory keys ----------------------------------------------------------------------------


def test_directory_list_says_what_each_directory_is(tmp_path, capsys):
    cfg = setup(tmp_path, stalwart=False)
    with Db(tmp_path) as store:
        store.add_source("+33140000101", "manual", "x", contacts=C)
        store.add_shared("Commun")
    assert go(tmp_path, cfg, cli.cmd_directory_list) == 0
    kinds = {line.split()[0]: line.split()[1] for line in capsys.readouterr().out.splitlines()}
    assert kinds == {"+33140000101": "line", K1: "additional"}


def test_mistyped_keys_are_never_numbers(tmp_path):
    cfg, ctx = make(tmp_path)
    with pytest.raises(cli.ConfigError, match="not an additional directory's key: see cisco-pdm additional list"):
        cli._directory_arg(cfg, ctx, "upersnkeyad2l")  # "l" is not in the alphabet
    # A personal directory's key (they were removed): no directory, never read as a number either.
    with pytest.raises(cli.ConfigError, match="'U7M2Q9X4TZ3BK' is not an additional directory's key: see cisco-pdm additional"):
        cli._directory_arg(cfg, ctx, "U7M2Q9X4TZ3BK")
    with pytest.raises(cli.ConfigError, match=f"there is no additional directory {K1}"):
        cli._directory_arg(cfg, ctx, K1.upper())
    assert ctx.store.labels() == {}  # nothing created
    ctx.store.close()


# ----- source add-stalwart ----------------------------------------------------------------------


def test_add_stalwart_reads_the_book_now(tmp_path, fake, capsys, caplog):
    cfg = setup(tmp_path)
    key = shared(tmp_path)
    with caplog.at_level(logging.DEBUG):
        assert add_book(tmp_path, cfg, key.upper()) == 0
    captured = capsys.readouterr()
    assert captured.out == (f"{key}: source 1 ('Contacts', book c1 of alice@example.test), 1 entries (ok): 1 card "
                            "without a name or a usable number was skipped.\n")
    assert captured.err == ("warning: someone's own address book: its entries are readable on every phone that can "
                            "open this directory (an additional directory: subscribe only its owner's phones to its "
                            "service in CUCM)\n")
    assert private(captured.out) and private(caplog.text)
    assert "source 1 (Stalwart): 1 entries from 2 cards" in caplog.text  # counts only
    with Db(tmp_path) as store:
        source = store.source(1)
        assert (source.kind, source.label, source.number, source.status) == ("stalwart", "Contacts", key, "ok")
        assert source.settings == book_settings("lab", "b", "c1", "alice@example.test")
        assert source.owner.endswith("(command line)")
        assert store.source_contacts(1)[1] == [Contact(NAME, NUMBER, True, "mobile")]
    assert fake.clients and all(c._http.is_closed for c in fake.clients)


def test_add_stalwart_with_a_name_and_into_a_shared_directory(tmp_path, fake, capsys, caplog):
    cfg = setup(tmp_path)
    with Db(tmp_path) as store:
        shared = store.add_shared("Commun")
    with caplog.at_level(logging.DEBUG):
        assert add_book(tmp_path, cfg, shared, name="Carnet Alice") == 0
    captured = capsys.readouterr()
    assert "source 1 ('Carnet Alice', book c1" in captured.out
    assert "warning: someone's own address book: its entries are readable on every phone" in captured.err
    assert f"added the Stalwart book b c1 of alice@example.test (source 1) to {shared}" in caplog.text
    assert private(caplog.text) and private(captured.out)


def test_add_stalwart_into_a_line_directory_names_the_lines_phones(tmp_path, fake, capsys):
    cfg = setup(tmp_path)
    assert add_book(tmp_path, cfg, "+33140000101") == 0
    assert capsys.readouterr().err == ("warning: someone's own address book: its entries are readable on every phone "
                                       "that can open this directory (every phone with the line +33140000101)\n")


@pytest.mark.parametrize("change, error", [
    (lambda f: f.accounts["b"]["books"].pop("c1"), "lab: book c1 of account b is not shared with Cisco PDM"),
    (lambda f: f.accounts["b"]["books"]["c1"]["rights"].update(mayWrite=True),
     r"\(alice@example.test\) is shared with more than read rights: Cisco PDM may also write there"),
    (lambda f: f.accounts["b"]["books"]["c1"].update(rights={"mayRead": False}), "cannot be read by Cisco PDM"),
    (lambda f: f.accounts["b"].update(fail="serverFail"), "its owner's books could not be listed now"),
])
def test_add_stalwart_refuses_a_book_it_cannot_read(tmp_path, fake, change, error):
    cfg = setup(tmp_path)
    key = shared(tmp_path)
    change(fake)
    with pytest.raises(cli.ConfigError, match=error + ".*nothing added"):
        add_book(tmp_path, cfg, key)
    with Db(tmp_path) as store:
        assert store.sources() == []
    assert all(c._http.is_closed for c in fake.clients)


def test_add_stalwart_refuses_when_the_server_cannot_be_read(tmp_path, fake, caplog):
    cfg = setup(tmp_path)
    key = shared(tmp_path)
    fake.status_next = [(503, {"type": "about:blank", "title": "Unavailable"}, {})]
    with pytest.raises(StalwartError, match="lab: the books shared with Cisco PDM could not be read .*HTTP 503.*"
                                            "nothing added"):
        add_book(tmp_path, cfg, key)
    assert fake.status_next == []
    fake.password = "app_" + "z" * 36  # Cisco PDM's app password was deleted
    with pytest.raises(StalwartError, match="refused Cisco PDM's login.*cisco-pdm stalwart reset"):
        add_book(tmp_path, cfg, key)
    with Db(tmp_path) as store:
        assert store.sources() == []


def test_add_stalwart_refuses_a_book_already_in_the_directory(tmp_path, fake):
    cfg = setup(tmp_path)
    key = shared(tmp_path)
    assert add_book(tmp_path, cfg, key) == 0
    with pytest.raises(cli.ConfigError, match=f"source 1 of {key} already reads this book"):
        add_book(tmp_path, cfg, key)
    with Db(tmp_path) as store:
        other = store.add_shared("Autre")
    assert add_book(tmp_path, cfg, other) == 0  # another directory may read it too


def test_add_stalwart_needs_a_configured_server_and_a_directory(tmp_path, fake):
    key = shared(tmp_path)
    with pytest.raises(cli.ConfigError, match=r"^no Stalwart server: add one on the config page \(System > Stalwart "
                                              r"Servers\)$"):
        add_book(tmp_path, setup(tmp_path, stalwart=False), key)
    cfg = setup(tmp_path)
    with pytest.raises(cli.ConfigError, match=r"no Stalwart server named 'x' on the config page \(there are: lab; "
                                              r"see \"cisco-pdm stalwart servers\"\)"):
        go(tmp_path, cfg, cli.cmd_source_add_stalwart, number=key, server="x", account="b", book="c1", name=None)
    with pytest.raises(cli.ConfigError, match=f"there is no additional directory {K2}"):
        add_book(tmp_path, cfg, K2)
    assert fake.requests == []  # refused before asking Stalwart
    with Db(tmp_path) as store:
        assert store.sources() == []


def test_add_stalwart_needs_an_app_password(tmp_path, fake, caplog):
    """A server whose app password is gone (or is not one): said at once, with where to set
    it; nothing is sent to Stalwart, nothing added, nothing logged."""
    cfg = setup(tmp_path)
    key = shared(tmp_path)
    forget_password(cfg, SERVER)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(cli.SecretError, match=r"^Stalwart server lab has no app password: set it on the config "
                                                  r"page \(System > Stalwart Servers\)$"):
            add_book(tmp_path, cfg, key)
    with Db(tmp_path) as store:
        store.set_secret(SERVER.secret, "app_" + "Z" * 36, by="someone")  # not an app password (upper case)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(cli.SecretError, match="is not a Stalwart app password") as refused:
            add_book(tmp_path, cfg, key)
    assert "Z" * 36 not in str(refused.value) + caplog.text
    assert fake.requests == [] and fake.clients == [] and "WARNING" not in caplog.text
    with Db(tmp_path) as store:
        assert store.sources() == []


@pytest.mark.parametrize("trouble, said", [
    ("down", "Stalwart could not be read"),
    ("refused", "refuses Cisco PDM's login"),
])
def test_add_stalwart_says_why_a_book_added_is_not_read_now(tmp_path, fake, capsys, trouble, said):
    """Shared when checked, but the server fails right after (the source is added, in error)."""
    cfg = setup(tmp_path)
    key = shared(tmp_path)
    listing = fake.AddressBook_get

    def then_fail(args):
        out = listing(args)
        fake.AddressBook_get = listing
        if trouble == "down":
            fake.status_next = [(503, {"type": "about:blank", "title": "Unavailable"}, {})] * 3
        else:
            fake.password = "app_" + "z" * 36
        return out

    fake.AddressBook_get = then_fail
    assert add_book(tmp_path, cfg, key) == 0
    captured = capsys.readouterr()
    assert f"{key}: source 1 ('Contacts', book c1 of alice@example.test), 0 entries (error): " in captured.out
    assert said in captured.out and "not read now: " in captured.err
    assert "the service reads it every 10 min" in captured.err  # the server's reading interval
    assert ("cisco-pdm stalwart reset" in captured.err) is (trouble == "refused")


def test_add_stalwart_keeps_a_book_that_fails_while_read(tmp_path, fake, capsys):
    cfg = setup(tmp_path)
    key = shared(tmp_path)

    def broken(server):
        server.accounts["b"]["fail"] = "serverFail"  # the cards cannot be read

    fake.accounts["b"]["on_query"] = broken
    assert add_book(tmp_path, cfg, key) == 0
    out = capsys.readouterr().out
    assert "0 entries (error): The address book could not be read" in out


# ----- source show, preview, refresh ---------------------------------------------------------------


def stalwart_source(tmp_path, server="lab", contacts=()):
    key = shared(tmp_path)
    with Db(tmp_path) as store:
        sid = store.add_source(key, "stalwart", "Contacts", owner="admin",
                               settings=book_settings(server, "b", "c1", "alice@example.test"))
        if contacts:
            store.sync_contacts(sid, list(contacts))
    return key, sid


def test_source_show_names_the_book_not_its_entries(tmp_path, capsys):
    cfg = setup(tmp_path)
    key, sid = stalwart_source(tmp_path, contacts=[Contact(NAME, NUMBER, True, "mobile")])
    assert go(tmp_path, cfg, cli.cmd_source_show, id=sid) == 0
    out = capsys.readouterr().out
    assert f"Source {sid}: 'Contacts' (stalwart) of {key}" in out
    assert "  Stalwart server lab, account b, book c1, owner alice@example.test\n" in out
    assert "  what it gives now: cisco-pdm stalwart show lab b c1\n" in out and private(out)
    with Db(tmp_path) as store:
        gone = store.add_source(key, "stalwart", "Ailleurs", settings=book_settings("gone", "b", "c1"))
    assert go(tmp_path, cfg, cli.cmd_source_show, id=gone) == 0
    assert ("  Stalwart server gone (not on the config page (System > Stalwart Servers) now: nothing reads it), "
            "account b, book c1\n") in capsys.readouterr().out
    with Db(tmp_path) as store:
        other = store.add_source(key, "stalwart", "Ancien", settings={"v": 9})
    assert go(tmp_path, cfg, cli.cmd_source_show, id=other) == 0
    assert "saved by another version of Cisco PDM" in capsys.readouterr().out


def test_source_preview_stays_for_cucm_and_points_to_stalwart_show(tmp_path):
    cfg = setup(tmp_path)
    _, sid = stalwart_source(tmp_path)
    with pytest.raises(cli.ConfigError, match="is not generated from CUCM.*cisco-pdm stalwart show lab b c1"):
        go(tmp_path, cfg, cli.cmd_source_preview, id=sid, limit=10)
    with pytest.raises(cli.ConfigError, match="source 99 is not generated from CUCM"):
        go(tmp_path, cfg, cli.cmd_source_preview, id=99, limit=10)


def test_refresh_reads_the_stalwart_books(tmp_path, fake, capsys, caplog):
    cfg = setup(tmp_path)
    key, sid = stalwart_source(tmp_path)
    with caplog.at_level(logging.DEBUG):
        assert go(tmp_path, cfg, cli.cmd_source_refresh) == 0
    out = capsys.readouterr().out
    assert out == ("no source generated from CUCM\n"
                   "Stalwart lab: OK, the books shared with Cisco PDM read\n"
                   f"source {sid} ('Contacts') of {key}: 1 entries (ok): 1 card without a name or a usable "
                   "number was skipped.\n")
    assert private(caplog.text) and all(c._http.is_closed for c in fake.clients)
    del fake.accounts["b"]["books"]["c1"]  # Alice stopped sharing it
    assert go(tmp_path, cfg, cli.cmd_source_refresh) == 0
    assert f"source {sid} ('Contacts') of {key}: 0 entries (error): {GONE}" in capsys.readouterr().out


def test_refresh_says_a_refused_login_and_keeps_the_entries(tmp_path, fake, capsys):
    cfg = setup(tmp_path)
    key, sid = stalwart_source(tmp_path, contacts=[Contact(NAME, NUMBER, True, "mobile")])
    fake.password = "app_" + "z" * 36
    assert go(tmp_path, cfg, cli.cmd_source_refresh) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("Stalwart lab: ERROR https://mail.example.test refused Cisco PDM's login")
    assert "nothing is sent to it for an hour" in captured.err and "cisco-pdm stalwart reset" in captured.err
    assert f"source {sid} ('Contacts') of {key}: 1 entries (error): Stalwart refuses Cisco PDM's login" in captured.out


def test_refresh_says_a_server_without_an_app_password_and_keeps_the_entries(tmp_path, fake, capsys, caplog):
    cfg = setup(tmp_path)
    key, sid = stalwart_source(tmp_path, contacts=[Contact(NAME, NUMBER, True, "mobile")])
    forget_password(cfg, SERVER)
    with caplog.at_level(logging.DEBUG):
        assert go(tmp_path, cfg, cli.cmd_source_refresh) == 1
    captured = capsys.readouterr()
    assert captured.err == ("Stalwart lab: ERROR Stalwart server lab has no app password: set it on the config page "
                            "(System > Stalwart Servers)\n")
    assert (f"source {sid} ('Contacts') of {key}: 1 entries (error): Stalwart could not be read (Stalwart server lab "
            "has no app password") in captured.out
    assert fake.requests == [] and private(caplog.text)
    with Db(tmp_path) as store:
        assert store.source(sid).contacts == 1


def test_refresh_without_stalwart_is_unchanged(tmp_path, capsys):
    cfg = setup(tmp_path, stalwart=False)
    assert go(tmp_path, cfg, cli.cmd_source_refresh) == 0
    assert capsys.readouterr().out == "no source generated from CUCM\n"
    assert go(tmp_path, setup(tmp_path), cli.cmd_source_refresh) == 0
    assert capsys.readouterr().out == "no source generated from CUCM\nno “Stalwart Address Book” source\n"


def test_refresh_marks_sources_of_a_server_no_longer_configured(tmp_path, fake, capsys):
    cfg = setup(tmp_path)
    key, sid = stalwart_source(tmp_path, server="gone", contacts=[Contact(NAME, NUMBER, True, "mobile")])
    assert go(tmp_path, cfg, cli.cmd_source_refresh) == 0
    out = capsys.readouterr().out
    assert f"source {sid} ('Contacts') of {key}: 1 entries (error): The Stalwart server “gone”" in out
    assert fake.requests == []  # lab has no source: not read


def test_refresh_says_each_source_once(tmp_path, fake, capsys):
    cfg = setup(tmp_path)
    key, sid = stalwart_source(tmp_path)
    with Db(tmp_path) as store:
        odd = store.add_source(key, "stalwart", "Ancien", settings={"v": 1, "server": "lab", "account": "b"})
    assert go(tmp_path, cfg, cli.cmd_source_refresh) == 0
    out = capsys.readouterr().out
    assert out.count(f"source {odd} ('Ancien')") == 1 and "another version of Cisco PDM" in out
    assert out.count(f"source {sid} ('Contacts') of {key}: 1 entries (ok)") == 1


def test_refresh_reads_stalwart_even_when_cucm_fails(tmp_path, fake, capsys, monkeypatch):
    async def down(axl, *, need_lines, need_users):
        raise soap.CucmError("AXL down")

    monkeypatch.setattr(cli, "load_catalog", down)
    cfg = setup(tmp_path)
    key, sid = stalwart_source(tmp_path)
    with Db(tmp_path) as store:
        store.add_source("+33140000101", "cucm_lines", "Postes", settings={"v": 1})
    with pytest.raises(soap.CucmError, match="AXL down"):  # main says it, as before
        go(tmp_path, cfg, cli.cmd_source_refresh)
    assert "Stalwart lab: OK" in capsys.readouterr().out
    with Db(tmp_path) as store:
        assert store.source(sid).contacts == 1


# ----- cisco-pdm phone ----------------------------------------------------------------------------


def test_phone_lists_its_lines_directories_and_its_users(tmp_path, capsys):
    cfg = setup(tmp_path, stalwart=False)
    with Db(tmp_path) as store:
        store.add_source("+33140000102", "manual", "x", contacts=C)
    assert go(tmp_path, cfg, cli.cmd_phone, name="SEP000000000002") == 0
    assert capsys.readouterr().out == (
        "SEP000000000002  Cisco 8845\n"
        "Users:        dlee\n"
        "Screen language: fr (fr_FR, enterprise parameter Default User Locale)\n"
        "Line directories (in button order; each its own CUCM IP Phone Service):\n"
        f"  {'+33140000102':<20} label {'-'!r:<24} 1 contacts\n"
        f"  {'+33140000900':<20} label {'-'!r:<24} 0 contacts\n"  # the shared line: listed, empty
    )
    assert go(tmp_path, cfg, cli.cmd_phone, name="SEP000000000004") == 0
    assert capsys.readouterr().out == (
        "SEP000000000004  Cisco 8845\nUsers:        -\nScreen language: fr (fr_FR, enterprise parameter Default User "
        "Locale)\nLine directories: none (no line with a +E.164 number)\n"
    )


# ----- stalwart books, check, serve -------------------------------------------------------------------


def test_stalwart_books_lists_the_sources_of_each_book(tmp_path, fake, capsys):
    cfg = setup(tmp_path)
    fake.accounts["b"]["books"]["c2"] = {"name": "Famille", "rights": {"mayRead": True}, "cards": []}
    fake.accounts["b"]["books"]["w"] = {"name": "Équipe", "rights": {"mayRead": True, "mayWrite": True}, "cards": []}
    key, sid = stalwart_source(tmp_path, contacts=[Contact(NAME, NUMBER, True, "mobile")])
    with Db(tmp_path) as store:
        store.set_label(key, "Contacts de David")
        rights = store.add_source(key, "stalwart", "Équipe", settings=book_settings("lab", "b", "w"))
        gone = store.add_source(key, "stalwart", "Ancien", settings=book_settings("lab", "b", "old"))
        store.add_source(key, "stalwart", "Ailleurs", settings=book_settings("other", "b", "c1"))
    assert go(tmp_path, cfg, cli.cmd_stalwart_books, server=None) == 0
    lines = capsys.readouterr().out.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("  b c1 "))
    assert lines[at + 1] == f"      source {sid} of {key} 'Contacts de David': 1 entries (ok)"
    assert lines[at + 2].startswith("  b c2 ")  # Famille: no source
    refused = next(i for i, line in enumerate(lines) if line.startswith("  NOT READ b w"))
    assert lines[refused + 1].startswith(f"      source {rights} of {key}")
    assert "  (1 book(s) used by no source: cisco-pdm source add-stalwart DIRECTORY lab ACCOUNT BOOK)" in lines
    no_longer = lines.index("  NO LONGER SHARED b old: the service deletes the entries read from it (remove these "
                            "sources, or ask its owner to share it again)")
    assert lines[no_longer + 1].startswith(f"      source {gone} of {key}")
    assert "Ailleurs" not in "\n".join(lines) and private("\n".join(lines))


def test_stalwart_books_keeps_unknown_owners_apart(tmp_path, fake, capsys):
    cfg = setup(tmp_path)
    _, sid = stalwart_source(tmp_path)
    fake.accounts["b"]["fail"] = "serverFail"
    assert go(tmp_path, cfg, cli.cmd_stalwart_books, server="lab") == 0
    out = capsys.readouterr().out
    assert "  UNKNOWN b: " in out and f"      source {sid} of" in out and "NO LONGER SHARED" not in out


class CheckAxl(FakeAxl):
    url = "https://cucm.example.test:8443/axl/"

    async def ccm_version(self):
        return "15.0.1"

    async def sql(self, query):
        return []


def check(tmp_path, cfg, monkeypatch, capsys) -> list[str]:
    """cisco-pdm check's lines, CUCM answering as little as it can."""
    async def services(axl):
        raise soap.CucmError("not read in this test")

    async def probe(axl):
        return []

    class Ris:
        async def select(self, names):
            return SimpleNamespace(devices={}, complete=True, problems=[])

    monkeypatch.setattr(cli, "load_services", services)
    monkeypatch.setattr(cli, "probe_catalog", probe)
    cfg = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, admin_base_url=""))
    ctx = FakeContext(cfg, tmp_path / "db")
    ctx._axl, ctx._ris = CheckAxl(), Ris()
    assert run(cli.cmd_check, cfg, ctx) == 0
    return capsys.readouterr().out.splitlines()


def test_check_adds_one_line_and_keeps_the_others(tmp_path, fake, capsys, monkeypatch):
    cfg = setup(tmp_path)
    shared(tmp_path)
    lines = check(tmp_path, cfg, monkeypatch, capsys)
    at = lines.index(f"Database       {cfg.database.path}:1 directories")  # as before
    assert lines[at - 1].startswith("Stalwart       lab (https://mail.example.test): OK as cisco-pdm@example.test")
    assert sum(line.startswith("Stalwart") for line in lines) == 1  # one line for the one server
    assert not [line for line in lines if "ersonal" in line]  # no line for the personal directories any more
    assert lines[at + 1:] == ["", 'Run "cisco-pdm report" to see the problems.']  # the inventory's, as before
    assert PASSWORD not in "\n".join(lines)


def test_check_has_one_line_per_server_of_the_config_page(tmp_path, fake, capsys, monkeypatch):
    cfg = setup(tmp_path, stalwart=False)
    lines = check(tmp_path, cfg, monkeypatch, capsys)
    assert not [line for line in lines if line.startswith("Stalwart")]  # no server: no line
    other = add_server(cfg, "archives", "https://old.example.test", "cisco-pdm@old.example.test")
    forget_password(cfg, other)
    setup(tmp_path)
    lines = [line for line in check(tmp_path, cfg, monkeypatch, capsys) if line.startswith("Stalwart")]
    assert lines == [
        "Stalwart       archives (https://old.example.test): ERROR Stalwart server archives has no app password: set "
        "it on the config page (System > Stalwart Servers)",
        "Stalwart       lab (https://mail.example.test): OK as cisco-pdm@example.test, 1 book(s) shared by 1 owner(s)",
    ]
    assert {r.url.host for r in fake.requests} == {"mail.example.test"}  # nothing sent without a password


def test_no_command_shows_or_logs_an_app_password(tmp_path, fake, capsys, caplog, monkeypatch):
    """Every Stalwart command, as run from the shell (main), whatever happens: the app
    password saved on the config page (nor its Basic header) is never printed nor logged."""
    import base64

    from ciscopdm import config as config_mod

    cfg = setup(tmp_path)
    monkeypatch.setattr(config_mod, "load", lambda path: cfg)
    key = shared(tmp_path)
    header = base64.b64encode(f"{SERVER.user}:{PASSWORD}".encode()).decode()
    printed = []

    def shell(*argv):
        with caplog.at_level(logging.DEBUG):
            status = cli.main(["-v", *argv])
        captured = capsys.readouterr()
        printed.append(captured.out + captured.err)
        return status

    commands = [("stalwart", "servers"), ("stalwart", "books"), ("stalwart", "books", "--server", "lab"),
                ("stalwart", "show", "lab", "b", "c1"), ("stalwart", "reset"), ("source", "list"),
                ("additional", "list"), ("stalwart", "show", "nope", "b", "c1")]
    assert shell("source", "add-stalwart", key, "lab", "b", "c1") == 0
    assert [shell(*c) for c in commands] == [0, 0, 0, 0, 0, 0, 0, 2]
    assert shell("source", "refresh") == 0 and shell("source", "show", "1") == 0
    fake.password = "app_" + "y" * 36  # deleted in Stalwart: refused, then paused
    assert [shell(*c) for c in [("stalwart", "books"), ("source", "refresh"), ("stalwart", "show", "lab", "b", "c1")]
            ] == [1, 1, 2]
    assert shell("stalwart", "reset", "--server", "lab") == 0
    with Db(tmp_path) as store:
        store.set_secret(SERVER.secret, PASSWORD.upper(), by="someone")  # not an app password
    assert [shell(*c) for c in [("stalwart", "books"), ("source", "refresh"), ("stalwart", "servers")]] == [1, 1, 0]
    forget_password(cfg, SERVER)
    assert shell("stalwart", "books") == 1 and shell("source", "refresh") == 1
    assert len(fake.requests) >= 5  # Stalwart was asked: the password was sent there, and only there
    everything = "\n".join(printed) + caplog.text
    assert "refused Cisco PDM's login" in everything and "has no app password" in everything
    for secret in (PASSWORD, PASSWORD.upper(), header):
        assert secret not in everything


def test_serve_gives_the_service_its_stalwart_clients(tmp_path, fake, monkeypatch):
    import uvicorn

    from ciscopdm import server as server_module

    built = {}

    class Server:
        def __init__(self, config):
            built["config"] = config

        def run(self):
            built["ran"] = True

    def create_app(state, *, admin=None):
        built["state"] = state
        return object()

    monkeypatch.setattr(cli, "cucm_clients", lambda cfg, store=None: (FakeAxl(), FailingRis()))
    monkeypatch.setattr(server_module, "create_app", create_app)
    monkeypatch.setattr(uvicorn, "Server", Server)
    cfg = setup(tmp_path)
    cfg = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, admin_base_url=""))
    with Db(tmp_path) as store:  # CUCM is set up (its password on the config page): not setup mode
        store.set_secret("cucm_password", "x")
    assert cli.serve(cfg) == 0 and built["ran"]
    state = built["state"]

    async def login():
        client = state.stalwart._make_client(SERVER)  # the service's own clients: cli.stalwart_client
        try:
            return client, (await client.session()).username
        finally:
            await client.aclose()

    try:
        # the servers come from the database, with the "stalwart servers" job (server.py)
        assert state.stalwart is not None and state.stalwart.servers == {}
        assert state.store.path == cfg.database.path
        client, name = asyncio.run(login())
        assert fake.clients == [client] and name == SERVER.user  # logged in with the app password of the database
        forget_password(cfg, SERVER)
        with pytest.raises(cli.SecretError, match="has no app password"):  # that job's error, not the service's
            state.stalwart._make_client(SERVER)
    finally:
        state.store.close()


def test_refresh_as_root_touches_no_source(tmp_path, fake, capsys, monkeypatch):
    """Review fix: the pause file's owner is checked before any source is written."""
    cfg = setup(tmp_path)
    key, sid = stalwart_source(tmp_path, contacts=[Contact(NAME, NUMBER, True, "mobile")])

    def as_root(cfg):
        raise ConfigError("run the Stalwart commands as the owner of /var/lib/cisco-pdm, not as root")

    monkeypatch.setattr(cli, "stalwart_pause_file", as_root)
    assert go(tmp_path, cfg, cli.cmd_source_refresh) == 1
    assert "not as root" in capsys.readouterr().err and fake.requests == []
    with Db(tmp_path) as store:
        source = store.source(sid)
    assert source.status != "error" and source.contacts == 1
