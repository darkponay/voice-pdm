"""The “Stalwart Address Book” sources the "stalwart" jobs read (stalwart/sync.py), the Stalwart
servers and secrets in the store, and the jobs' life in the service (moved here from
tests/test_personal.py: a book is a source of an additional directory now)."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3

import pytest

from ciscopdm.config import StalwartConfig
from ciscopdm.contacts import Contact
from ciscopdm.server import State
from ciscopdm.stalwart.client import StalwartAuthError, StalwartError
from ciscopdm.stalwart.books import more_rights
from ciscopdm.stalwart.sync import GONE, NOT_READ_ONLY, StalwartSync, book_ref, book_settings, mark_unconfigured
from ciscopdm.store import Store, StoreError
from tests.test_phone import make_state
from tests.test_stalwart import PASSWORD as PASSWORD_OK
from tests.test_stalwart import FakeStalwart, card, make_client

C = [Contact("Alice", "+33612345678", True, "mobile")]


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "cisco-pdm.db")
    yield s
    s.close()


# ----- the store -----------------------------------------------------------


def test_stalwart_sources_are_filled_by_the_job_only(store):
    key = store.add_shared("Moi")
    with pytest.raises(StoreError):
        store.add_source(key, "stalwart", "Contacts", settings=book_settings("lab", "b", "c1"), contacts=C)
    sid = store.add_source(key, "stalwart", "Contacts", settings=book_settings("lab", "b", "c1", "a@m.test"))
    with pytest.raises(StoreError):
        store.replace_contacts(sid, C)
    assert store.sync_contacts(sid, C) is True
    assert [s.id for s in store.stalwart_sources("lab")] == [sid] and store.stalwart_sources("other") == []
    assert store.generated_sources() == []  # the CUCM job never sees it


def test_book_settings_are_checked():
    assert book_ref(book_settings("lab", "b", "c1", "a@m.test")).owner == "a@m.test"
    for bad in ({}, {"v": 2, "server": "lab", "account": "b", "book": "c"},
                {"v": 1, "server": "lab", "account": "b/../x", "book": "c"},
                {"v": 1, "server": "", "account": "b", "book": "c"},
                {"v": 1, "server": "lab", "account": 3, "book": "c"}):
        assert book_ref(bad) is None


# ----- the "stalwart" jobs ---------------------------------------------------

SERVER = StalwartConfig("lab", "https://mail.example.test", "cisco-pdm@example.test")


def run(coro):
    return asyncio.run(coro)


def make_sync(store, fake, **kw):
    return StalwartSync(store, [SERVER], lambda cfg: make_client(fake, **kw), region="FR", outside_prefix="0")


def _book(fake, cards):
    fake.accounts["b"]["books"]["c1"]["cards"] = cards


def _source(store, account="b", book="c1"):
    key = store.add_shared("Moi")
    return store.add_source(key, "stalwart", "Contacts", settings=book_settings("lab", account, book, "alice@example.test"))


async def _refresh(sync, name="lab"):
    try:
        await sync.refresh(name)
    finally:
        await sync.aclose()


def test_the_job_reads_a_shared_book(store):
    fake = FakeStalwart()
    _book(fake, [card("1", "Bob Durand", [{"number": "+33 6 12 34 56 78", "features": {"mobile": True}}]),
                 card("2", None, [{"number": "+33140000000"}])])  # no name: skipped
    sid = _source(store)
    sync = make_sync(store, fake)
    run(_refresh(sync))
    source = store.source(sid)
    assert source.status == "ok" and source.contacts == 1 and "1 card without" in source.message
    assert store.source_contacts(sid)[1] == [Contact("Bob Durand", "+33612345678", True, "mobile")]
    assert sync.servers["lab"].discovery.books[0].owner == "alice@example.test"


def test_an_unshared_book_is_emptied_at_once(store, caplog):
    fake = FakeStalwart()
    _book(fake, [card("1", "Bob", [{"number": "+33612345678"}])])
    sid = _source(store)
    run(_refresh(make_sync(store, fake)))
    assert store.source(sid).contacts == 1
    del fake.accounts["b"]["books"]["c1"]  # the owner stopped sharing it
    with caplog.at_level(logging.INFO):
        run(_refresh(make_sync(store, fake)))
    source = store.source(sid)
    assert source.contacts == 0 and source.status == "error" and source.message == GONE
    assert "+33612345678" not in caplog.text and "Bob" not in caplog.text  # never logged


def test_a_book_the_owner_emptied_empties_the_source(store):
    fake = FakeStalwart()
    _book(fake, [card("1", "Bob", [{"number": "+33612345678"}])])
    sid = _source(store)
    run(_refresh(make_sync(store, fake)))
    _book(fake, [])
    run(_refresh(make_sync(store, fake)))
    assert store.source(sid).contacts == 0 and store.source(sid).status == "ok"


@pytest.mark.parametrize("trouble", ["owner unknown", "more rights", "server down"])
def test_entries_are_kept_when_sharing_is_not_known(store, trouble):
    fake = FakeStalwart()
    _book(fake, [card("1", "Bob", [{"number": "+33612345678"}])])
    sid = _source(store)
    run(_refresh(make_sync(store, fake)))
    sync = make_sync(store, fake)
    if trouble == "owner unknown":
        fake.accounts["b"]["fail"] = "serverFail"
        run(_refresh(sync))
    elif trouble == "more rights":
        fake.accounts["b"]["books"]["c1"]["rights"] = {"mayRead": True, "mayWrite": True}
        run(_refresh(sync))
    else:
        fake.status_next = [(503, {"type": "about:blank"}, {})] * 3
        with pytest.raises(StalwartError):
            run(_refresh(sync))
    source = store.source(sid)
    assert source.contacts == 1 and source.status == "error" and "kept" in source.message
    if trouble == "more rights":  # the rights beyond reading, in words
        assert "shared with more rights than reading (write): Cisco PDM" in source.message


def test_a_refused_login_keeps_the_entries_and_pauses(store, tmp_path):
    fake = FakeStalwart()
    _book(fake, [card("1", "Bob", [{"number": "+33612345678"}])])
    sid = _source(store)
    run(_refresh(make_sync(store, fake)))
    fake.password = "app_" + "z" * 36  # the app password was deleted in Stalwart
    sync = make_sync(store, fake, pause_file=tmp_path / "pause.json")
    with pytest.raises(StalwartAuthError):
        run(_refresh(sync))
    assert sync.servers["lab"].paused and store.source(sid).contacts == 1
    assert "refuses Cisco PDM's login" in store.source(sid).message


def test_a_definition_saved_meanwhile_is_not_overwritten(store, monkeypatch):
    fake = FakeStalwart()
    _book(fake, [card("1", "Bob", [{"number": "+33612345678"}])])
    sid = _source(store)
    real = store.sync_contacts

    def renamed_first(source_id, *a, **kw):
        store.rename_source(source_id, "Autre", revision=0)  # an admin saved the source meanwhile
        return real(source_id, *a, **kw)

    monkeypatch.setattr(store, "sync_contacts", renamed_first)
    run(_refresh(make_sync(store, fake)))
    assert store.source(sid).contacts == 0  # built from the old settings: not written


def test_unreadable_settings_empty_the_source(store):
    key = store.add_shared("Moi")
    sid = store.add_source(key, "stalwart", "X", settings={"v": 1, "server": "lab", "account": "b"})
    store.sync_contacts(sid, C)
    run(_refresh(make_sync(store, FakeStalwart())))
    # Not of this server (no "book"): not read by its job, but marked at start-up.
    assert mark_unconfigured(store, ["lab"]) == 1
    assert store.source(sid).contacts == 0 and store.source(sid).status == "error"


def test_sources_of_a_server_no_longer_configured_keep_their_entries(store):
    key = store.add_shared("Moi")
    sid = store.add_source(key, "stalwart", "X", settings=book_settings("gone", "b", "c1"))
    store.sync_contacts(sid, C)
    assert mark_unconfigured(store, ["lab"]) == 1
    source = store.source(sid)
    assert source.contacts == 1 and source.status == "error" and "“gone”" in source.message
    assert mark_unconfigured(store, ["lab", "gone"]) == 0


def test_fill_reads_one_source_now(store):
    fake = FakeStalwart()
    _book(fake, [card("1", "Bob", [{"number": "+33612345678"}])])
    sid = _source(store)
    sync = make_sync(store, fake)

    async def go():
        try:
            return await sync.fill(sid), await sync.fill(999)
        finally:
            await sync.aclose()

    assert run(go()) == (True, None) and store.source(sid).contacts == 1


def test_discover_is_rate_limited_and_wake_once_a_minute(store):
    fake = FakeStalwart()
    sync = make_sync(store, fake)

    async def go():
        try:
            first = await sync.discover("lab")
            count = len(fake.requests)
            again = await sync.discover("lab")  # less than RELOAD_SECONDS later: not read again
            return first, again, count, len(fake.requests)
        finally:
            await sync.aclose()

    first, again, before, after = run(go())
    assert first is again and before == after
    assert sync.wake("lab") is True
    sync.servers["lab"].ran_at = __import__("time").monotonic()
    assert sync.wake("lab") is False


def test_stalwart_jobs_never_make_the_service_not_ready(tmp_path):
    state = make_state(tmp_path)
    try:
        state.jobs["stalwart lab"] = {"error": "refused", "paused": True}
        info = state.health()
        assert info["paused (Stalwart refused Cisco PDM's login, retried once an hour)"] == ["stalwart lab"]
        assert info["paused (CUCM refused the password, retried every 35 minutes)"] == []
        assert info["ready"] is (state.inventory is not None and state.registrations_loaded and state.index.version >= 0)
    finally:
        state.store.close()


def test_the_state_follows_the_servers_set_on_the_config_page(tmp_path):
    """Servers come from the database: added, changed and removed while the service runs."""
    state = make_state(tmp_path)
    try:
        assert state.stalwart is None  # no way to build clients: no Stalwart at all
        made = []

        def factory(cfg):
            made.append(cfg)
            return make_client(FakeStalwart())

        built = State(state.cfg, store=state.store, stalwart_client=factory)
        key = state.store.add_shared("Moi")
        sid = state.store.add_source(key, "stalwart", "X", settings=book_settings("lab", "b", "c1"))
        state.store.sync_contacts(sid, C)

        async def go():
            built._group = None
            await built.reload_stalwart()  # no server yet: its source says so, entries kept
            assert built.stalwart.servers == {} and "“lab”" in state.store.source(sid).message
            state.store.add_stalwart_server(SERVER, "app_" + "a" * 36, by="admin")
            await built.reload_stalwart()
            assert list(built.stalwart.servers) == ["lab"] and "stalwart lab" not in built.jobs
            assert set(built._stalwart_jobs) == {"lab"}
            await asyncio.sleep(0.05)  # the job ran once
            assert state.store.source(sid).status == "ok" and state.store.source(sid).contacts == 0
            row = state.store.stalwart_server("lab")
            changed = SERVER.__class__(**{**SERVER.__dict__, "refresh_seconds": 120})
            state.store.update_stalwart_server(changed, revision=row.rev, by="admin")
            first = built._stalwart_jobs["lab"]
            await built.reload_stalwart()
            assert first.cancelled() or first.cancelling() and built._stalwart_jobs["lab"] is not first
            assert built.stalwart.servers["lab"].cfg.refresh_seconds == 120
            assert state.store.remove_stalwart_server("lab") == 1  # its source went with it
            await built.reload_stalwart()
            assert built.stalwart.servers == {} and built._stalwart_jobs == {} and "stalwart lab" not in built.jobs
            await built.stalwart.aclose()

        run(go())
        assert state.store.source(sid) is None
    finally:
        state.store.close()


def test_a_new_app_password_gets_a_new_client_and_ends_the_pause(store, tmp_path):
    fake = FakeStalwart()
    pause = tmp_path / "stalwart-pause.json"
    sync = StalwartSync(store, (), lambda cfg: make_client(fake, pause_file=pause), region="FR", pause=pause)
    fake.password = "app_" + "z" * 36  # the app password Cisco PDM has is wrong

    async def go():
        await sync.reconcile([SERVER], {"lab": "t1"})
        with pytest.raises(StalwartAuthError):
            await sync.refresh("lab")
        assert sync.servers["lab"].paused
        old = sync.servers["lab"].client
        await sync.reconcile([SERVER], {"lab": "t1"})  # nothing changed
        assert sync.servers["lab"].client is old and sync.servers["lab"].paused
        fake.password = PASSWORD_OK  # fixed in Stalwart, and the new one saved on the page
        await sync.reconcile([SERVER], {"lab": "t2"})
        assert sync.servers["lab"].client is None and not sync.servers["lab"].paused
        await sync.refresh("lab")  # tried at once: the pause is over
        assert sync.servers["lab"].discovery is not None
        moved = SERVER.__class__(**{**SERVER.__dict__, "url": "https://other.example.test"})
        await sync.reconcile([moved], {"lab": "t2"})
        assert sync.servers["lab"].discovery is None  # another server: nothing read yet
        await sync.aclose()

    run(go())


def test_secrets_and_servers_in_the_store(store):
    assert store.secret("stalwart_lab") is None and store.stalwart_servers() == []
    store.add_stalwart_server(SERVER, "app_" + "a" * 36, by="gbernard")
    row = store.stalwart_server("lab")
    assert row.config == SERVER and row.rev == 0 and row.password_set_by == "gbernard" and row.password_set_at
    assert store.secret("stalwart_lab") == "app_" + "a" * 36
    with pytest.raises(StoreError):
        store.add_stalwart_server(SERVER, "x")  # the same name
    other = StalwartConfig("other", "https://o.example.test", "CISCO-PDM@example.test")
    with pytest.raises(StoreError):
        store.add_stalwart_server(other, "x")  # the same login, another case
    from ciscopdm.store import ServerChanged

    assert store.update_stalwart_server(SERVER, revision=0, by="dlee") == 1
    with pytest.raises(ServerChanged):
        store.update_stalwart_server(SERVER, revision=0)
    store.update_stalwart_server(SERVER, revision=1, password="app_" + "b" * 36, by="x")
    assert store.secret("stalwart_lab") == "app_" + "b" * 36 and store.stalwart_server("lab").password_set_by == "x"
    with pytest.raises(StoreError):
        store.set_secret("stalwart_lab", "")
    assert store.remove_stalwart_server("lab") == 0 and store.secret("stalwart_lab") is None
    assert store.remove_stalwart_server("lab") is None


def test_the_database_is_readable_by_cisco_pdm_only(tmp_path):
    import os
    import stat

    path = tmp_path / "cisco-pdm.db"
    Store(path).close()
    os.chmod(path, 0o644)
    s = Store(path)  # opened again: made private (it holds passwords)
    try:
        if os.name == "posix":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        s.close()


def test_old_stalwart_blocks_are_reported_not_read(tmp_path):
    from ciscopdm import config as config_mod
    from tests.test_stalwart import write_config

    block = '[[stalwart]]\nname = "lab"\nurl = "https://m.test"\nuser = "p@m.test"\n'
    cfg = config_mod.load(write_config(tmp_path, block))
    assert any("Stalwart Servers" in note for note in cfg.notes) and not hasattr(cfg, "stalwart")


@pytest.mark.parametrize("args, field", [
    (("Lab", "https://m.test", "p@m.test"), "name"),
    (("lab", "http://m.test", "p@m.test"), "url"),
    (("lab", "https://m.test/jmap", "p@m.test"), "url"),
    (("lab", "https://p:app_x@m.test", "p@m.test"), "url"),
    (("lab", "https://m.test:0", "p@m.test"), "url"),
    (("lab", "https://m.test", "p @m.test"), "user"),
    (("lab", "https://m.test", "admin%alice@m.test"), "user"),
    (("lab", "https://m.test", "p@m.test", 30), "refresh"),
])
def test_stalwart_settings_are_checked(args, field):
    from ciscopdm.config import StalwartProblem, stalwart_config

    with pytest.raises(StalwartProblem) as problem:
        stalwart_config(*args)
    assert problem.value.field == field
    assert stalwart_config("lab", " https://m.test/ ", " p@m.test ").url == "https://m.test"
    with pytest.raises(StalwartProblem):
        stalwart_config("lab", "https://m.test", "x@m.test", others=[SERVER])
    with pytest.raises(StalwartProblem):
        stalwart_config("lab2", "https://m.test", "Cisco-Pdm@Example.test", others=[SERVER])


def test_book_settings_round_trip():
    settings = book_settings("lab", "b", "c1", "a@m.test")
    assert json.loads(json.dumps(settings)) == settings and book_ref(settings).server == "lab"


# ----- the jobs in the service --------------------------------------------------


def test_a_failing_start_up_mark_never_stops_the_other_jobs(tmp_path, monkeypatch):
    from ciscopdm import server as server_module

    state = make_state(tmp_path)

    def broken(*a, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(server_module, "mark_unconfigured", broken)

    async def go():
        with pytest.raises(TimeoutError):  # still running: not an ExceptionGroup
            await asyncio.wait_for(state.run(), 0.5)

    try:
        run(go())
        assert "index" in state.jobs
    finally:
        state.store.close()


def test_a_paused_stalwart_job_wakes_on_its_event(tmp_path):
    state = make_state(tmp_path)
    runs = []
    wake = asyncio.Event()

    async def job():
        runs.append(1)
        raise StalwartAuthError("refused", retry_in=3600)

    async def go():
        task = asyncio.create_task(state._every("stalwart lab", 600, job, wake=wake, wake_paused=True))
        await asyncio.sleep(0.05)
        wake.set()
        await asyncio.sleep(0.05)
        task.cancel()

    try:
        run(go())
        assert len(runs) == 2 and state.jobs["stalwart lab"]["paused"]
    finally:
        state.store.close()


def test_a_server_named_servers_has_its_own_job(tmp_path):
    state = make_state(tmp_path)
    try:
        built = State(state.cfg, store=state.store, stalwart_client=lambda cfg: make_client(FakeStalwart()))
        named = StalwartConfig("servers", "https://mail.example.test", "cisco-pdm@example.test")
        state.store.add_stalwart_server(named, "app_" + "a" * 36)

        async def go():
            built._group = None
            await built.reload_stalwart()
            assert set(built._stalwart_jobs) == {"servers"}
            first = built._stalwart_jobs["servers"]
            built._start_stalwart_job("servers")  # never two jobs for one server
            await asyncio.sleep(0)
            assert first.cancelled() and built._stalwart_jobs["servers"] is not first
            for task in built._stalwart_jobs.values():
                task.cancel()
            await built.stalwart.aclose()

        run(go())
    finally:
        state.store.close()


def test_two_passwords_saved_within_one_second_are_both_seen(tmp_path):
    state = make_state(tmp_path)
    try:
        built = State(state.cfg, store=state.store, stalwart_client=lambda cfg: make_client(FakeStalwart()))
        state.store.add_stalwart_server(SERVER, "app_" + "a" * 36)

        async def go():
            built._group = None
            await built.reload_stalwart()
            first = built.stalwart.servers["lab"].password_at
            with state.store._write(bump=False) as db:  # the same set_at, another value
                db.execute("UPDATE secret SET value = ?", ("app_" + "b" * 36,))
            await built.reload_stalwart()
            assert built.stalwart.servers["lab"].password_at != first
            assert "app_" not in str(built.stalwart.servers["lab"].password_at)  # a digest, not the value
            for task in built._stalwart_jobs.values():
                task.cancel()
            await built.stalwart.aclose()

        run(go())
    finally:
        state.store.close()


def test_a_source_of_a_server_gone_from_the_page_says_how_to_fix_it(store):
    key = store.add_shared("Moi")
    sid = store.add_source(key, "stalwart", "X", settings=book_settings("gone", "b", "c1"))
    mark_unconfigured(store, [])
    message = store.source(sid).message
    assert "System > Stalwart Servers" in message and "[[stalwart]]" not in message


def test_a_books_extra_rights_are_named_in_words():
    note = NOT_READ_ONLY.format(reason=", ".join(more_rights({"mayRead", "mayShare", "mayWrite"})))
    assert "mayWrite" not in note and "(write, share)" in note
