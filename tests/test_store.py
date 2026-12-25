import json
import pathlib
import random
import re
import sqlite3
import time
from dataclasses import replace

import pytest

from ciscopdm import config
from ciscopdm.contacts import Contact
from ciscopdm.cucm import lineapply
from ciscopdm.store import (
    _OLD_PERSONAL_GLOB,
    LINE_BY_INSTALL,
    LINE_BY_PDM,
    LINE_HELD_MAX,
    LINE_HOLD_FAULT,
    LINE_HOLD_KINDS,
    LINE_HOLD_LIMIT,
    LINE_HOLD_MODEL,
    LINE_IN_FLIGHT,
    LINE_OPS,
    LINE_STOPPED,
    MIGRATIONS,
    SHARED_ALPHABET,
    LineHold,
    LineInFlight,
    LinePass,
    LineRun,
    LineTried,
    LineWrite,
    Store,
    StoreError,
    _statements,
)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "cisco-pdm.db")
    yield s
    s.close()


def test_sources_contacts_and_version(store):
    v0 = store.data_version()
    sid = store.add_source("+33199002627", "csv", "clients.csv", settings={"file": "clients.csv"})
    assert store.data_version() == v0 + 1
    store.replace_contacts(sid, [Contact("Dupont", "+33123456789", True, "mobile"), Contact("Accueil", "2101", False)])
    store.set_label("+33199002627", "Bureau 20A")

    [d] = store.directories()
    assert (d.number, d.label, d.sources, d.contacts) == ("+33199002627", "Bureau 20A", 1, 2)
    [s] = store.sources("+33199002627")
    assert s.status == "ok" and s.settings == {"file": "clients.csv"} and s.contacts == 2
    assert store.contacts_by_directory()["+33199002627"][1] == Contact("Accueil", "2101", False, None)

    store.replace_contacts(sid, [Contact("Martin", "+33612345678", True)])  # replaces, does not add
    assert [c.name for c in store.contacts_by_directory()["+33199002627"]] == ["Martin"]

    assert store.remove_source(sid) and not store.remove_source(sid)
    assert store.contacts_by_directory() == {}
    assert store.labels() == {"+33199002627": "Bureau 20A"}  # the directory and its label stay


def test_replace_contacts_for_unknown_source(store):
    with pytest.raises(StoreError):
        store.replace_contacts(999, [])


def test_reopen_keeps_data(tmp_path):
    path = tmp_path / "cisco-pdm.db"
    s = Store(path)
    s.set_label("+33199002627", "x")
    s.close()
    s = Store(path)
    assert s.labels() == {"+33199002627": "x"}
    s.close()


def test_source_and_contacts_in_one_transaction_and_snapshot(store):
    sid = store.add_source("+33199002627", "csv", "a.csv", contacts=[Contact("Dupont", "+33123456789", True)], message="1 skipped")
    [s] = store.sources()
    assert s.id == sid and s.contacts == 1 and s.status == "ok" and s.message == "1 skipped"
    version, labels, contacts, sorts = store.snapshot()
    assert version == store.data_version() and labels == {"+33199002627": None}
    assert contacts["+33199002627"] == [(sid, Contact("Dupont", "+33123456789", True, None))]


def test_failed_write_changes_nothing(store):
    store.set_label("+33199002627", "x")
    version = store.data_version()
    with pytest.raises(Exception):
        store.add_source("+33199002627", "csv", "a.csv", contacts=[Contact(None, "+33123456789", True)])  # NOT NULL
    assert store.data_version() == version and store.sources() == []


def test_two_stores_on_one_new_file_migrate_once(tmp_path):
    a, b = Store(tmp_path / "x.db"), Store(tmp_path / "x.db")
    a.set_label("+33199002627", "x")
    assert b.labels() == {"+33199002627": "x"}
    a.close()
    b.close()


def test_concurrent_first_opens(tmp_path):
    import threading

    errors = []

    def open_and_close(path):
        try:
            Store(path).close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    for n in range(10):
        path = tmp_path / f"c{n}.db"
        threads = [threading.Thread(target=open_and_close, args=(path,)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []


def test_database_folder_that_cannot_be_created(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    with pytest.raises(StoreError, match="cannot create the database folder"):
        Store(blocker / "cisco-pdm.db")


# ----- migrations 12 and 13: the Self Care Portal, then the personal directories removed --------------

PERSONAL = "u7m2q9x4tz3bk"
AT = "2026-11-24T13:00:00+00:00"


def replay(db, count):
    """The first `count` migrations, as an older version of Cisco PDM ran them."""
    for version, script in enumerate(MIGRATIONS[:count], start=1):
        if callable(script):
            script(db)
        else:
            for statement in _statements(script):
                db.execute(statement)
        db.execute(f"PRAGMA user_version = {version}")


def schema_11(path):
    """A database as an install had it at schema 11 (the Self Care Portal on), with
    the kinds of rows it holds: the portal's setting, a personal directory whose user typed “Phone
    Contacts” there (a source of the kind 'contacts', its contacts, the user's counter of ids), a
    Stalwart book and typed entries beside it, a line directory whose CSV source has a note stored
    as JSON (as jobs stored them before schema 14), and logins of both realms."""
    db = sqlite3.connect(path)
    replay(db, 11)
    db.executemany("INSERT INTO setting (key, value, set_at, set_by) VALUES (?, ?, ?, ?)",
                   [("web.self_care_portal", "true", AT, "gbernard"), ("phones.language", '"fr"', AT, None)])
    db.executemany("INSERT INTO directory (number, label, updated_at) VALUES (?, ?, ?)",
                   [(PERSONAL, "Contacts de David", AT), ("+33140000101", "Bureau", AT)])
    db.execute("INSERT INTO directory_user (number, userid) VALUES (?, ?)", (PERSONAL, "dlee"))
    typed = {"v": 1, "user": "dlee", "next": 3, "rev": 2,
             "contacts": [{"id": 1, "nick": "Alice", "work": "0140000999"}, {"id": 2, "nick": "Bob"}]}
    sources = [
        (PERSONAL, "stalwart", "Carnet", json.dumps({"v": 1, "server": "lab", "account": "b", "book": "c1"}), 1),
        (PERSONAL, "contacts", "Phone Contacts", json.dumps(typed), 2),
        (PERSONAL, "manual", "Saisie", "{}", 3),
        ("+33140000101", "csv", "clients.csv", '{"file": "clients.csv"}', 1),
    ]
    ids = {}
    for number, kind, label, settings, position in sources:
        ids[kind] = db.execute(
            "INSERT INTO source (number, kind, label, settings, created_at, position) VALUES (?, ?, ?, ?, ?, ?)",
            (number, kind, label, settings, AT, position)).lastrowid
    note = json.dumps({"m": "{n} lines of the file were skipped.", "a": {"n": 3}}, ensure_ascii=False)
    db.execute("UPDATE source SET message = ? WHERE id = ?", (note, ids["csv"]))
    db.executemany("INSERT INTO contact (source_id, name, number, e164, kind) VALUES (?, ?, ?, ?, ?)", [
        (ids["stalwart"], "Carole", "+33140000888", 1, None),
        (ids["contacts"], "Alice", "+33140000999", 1, "work"),
        (ids["contacts"], "Alice", "+33140000998", 1, "home"),
        (ids["manual"], "Denis", "+33140000777", 1, None),
        (ids["csv"], "Dupont", "+33123456789", 1, "mobile"),
    ])
    db.execute("INSERT INTO meta (key, value) VALUES ('next_phone_contact:dlee', 3)")
    db.executemany("INSERT INTO last_login (realm, userid, at, address) VALUES (?, ?, ?, ?)", [
        ("admin", "gbernard", "2026-11-24T08:00:00+00:00", "192.0.2.7"),
        ("selfcare", "gbernard", "2026-11-24T09:00:00+00:00", "192.0.2.8"),
        ("selfcare", "dlee", "2026-11-24T10:00:00+00:00", "192.0.2.9"),
    ])
    # A failure streak is kept by user ID alone: an admin's and an end user's (counted by the portal's
    # sign-in) cannot be told apart. Both are left: each ends with its throttle window (login_failures).
    db.executemany("INSERT INTO login_failure (userid, count, last_at) VALUES (?, ?, ?)",
                   [("gbernard", 1, 2e9), ("dlee", 2, 2e9)])
    version = db.execute("SELECT value FROM meta WHERE key = 'data_version'").fetchone()[0]
    db.commit()
    db.close()
    return ids, version


def table_sql(db, name):
    row = db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return None if row is None else " ".join(row[0].split())


def test_schema_11_upgrades_to_14_as_an_installed_database(tmp_path):
    """An install's path: 12 removes the Self Care Portal's data, 13 the personal directory (its Stalwart
    book and its typed entries with it), 14 turns the notes stored as JSON into their sentences."""
    path = tmp_path / "cisco-pdm.db"
    ids, version = schema_11(path)
    store = Store(path)
    try:
        db = store._db
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        # The portal's setting is gone (the service would refuse it), the others are kept.
        assert store.settings() == {"phones.language": "fr"}
        assert set(store.settings()) <= set(config.PAGE_SETTINGS)
        # 12: the “Phone Contacts” source and its contacts are gone. 13: the personal directory too, with
        # its Stalwart book and its typed entries; its key is a deleted one. The line directory is kept.
        assert store.sources(PERSONAL) == [] and PERSONAL not in store.labels()
        assert PERSONAL in store.gone_shared()
        assert [(s.kind, s.contacts) for s in store.sources("+33140000101")] == [("csv", 1)]
        # 14: the CSV source's note is its English sentence, in the database too.
        assert store.source(ids["csv"]).message == "3 lines of the file were skipped."
        assert db.execute("SELECT message FROM source WHERE id = ?", (ids["csv"],)).fetchone()[0] == (
            "3 lines of the file were skipped.")
        assert [r[0] for r in db.execute("SELECT source_id FROM contact")] == [ids["csv"]]
        assert db.execute("SELECT COUNT(*) FROM source WHERE kind = 'contacts'").fetchone()[0] == 0
        assert table_sql(db, "directory_user") is None
        # The users' counters of contact ids are gone; the phones' index is rebuilt (once by 12 and once
        # by 13; not by 14: phones do not show notes).
        assert db.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'next%phone%'").fetchone()[0] == 0
        assert store.data_version() == version + 2
        # 20: the logins are cisco-apps'.
        assert table_sql(db, "last_login_by_realm") is None and table_sql(db, "last_login") is None
    finally:
        store.close()
    fresh, upgraded = Store(tmp_path / "new.db"), sqlite3.connect(path)  # a new database: through 11 and 12 too
    try:
        schema = "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        assert [tuple(r) for r in fresh._db.execute(schema)] == list(upgraded.execute(schema))
    finally:
        fresh.close()
        upgraded.close()


def test_schema_10_upgrades_without_the_logins_of_the_config_page(tmp_path):
    """An install at schema 10 (before the portal) goes through 11, 12 and 13, which move its last logins
    from table to table; they go at last (20): the login is cisco-apps'."""
    path = tmp_path / "head.db"
    db = sqlite3.connect(path)
    replay(db, 10)
    db.executemany("INSERT INTO last_login (userid, at, address) VALUES (?, ?, ?)", [
        ("gbernard", "2026-11-20T08:00:00+00:00", "192.0.2.7"),
        ("dlee", "2026-11-20T09:00:00+00:00", "192.0.2.8"),
    ])
    db.commit()
    db.close()
    store = Store(path)
    try:
        db = store._db
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        assert table_sql(db, "last_login_by_realm") is None
        assert table_sql(db, "last_login") is None
    finally:
        store.close()


# ----- migration 13: the personal directories deleted, from a database at schema 12 -----------------

SHARED = "k7m2q9x4tz3b"  # an additional directory's key (12 characters)
LIKE_PERSONAL = "u7m2q9x4tz3b"  # an additional directory's key that starts with "u" (12 characters): not a personal one
GONE_BEFORE = "u22222222222z"  # a personal directory deleted before 13: its key is already in shared_gone


def schema_12(path):
    """A database at schema 12 (an install's after step 1), with what hangs off a personal directory: its
    users (directory_user), a Stalwart book and typed entries (their contacts), beside an additional
    directory (one of its keys starting with "u") and a line directory that 13 must leave alone."""
    db = sqlite3.connect(path)
    replay(db, 12)
    db.executemany("INSERT INTO directory (number, label, updated_at, settings) VALUES (?, ?, ?, ?)", [
        (PERSONAL, "Contacts de David", AT, '{"v": 1, "sort": "number"}'),
        (SHARED, "Fournisseurs", AT, "{}"),
        (LIKE_PERSONAL, "Urgences", AT, "{}"),
        ("+33140000101", "Bureau", AT, "{}"),
    ])
    db.executemany("INSERT INTO directory_user (number, userid) VALUES (?, ?)",
                   [(PERSONAL, "dlee"), (PERSONAL, "asmith")])
    db.execute("INSERT INTO shared_gone (key, gone_at) VALUES (?, ?)", (GONE_BEFORE, "2026-11-20T10:00:00+00:00"))
    sources = [
        (PERSONAL, "stalwart", "Carnet", json.dumps({"v": 1, "server": "lab", "account": "b", "book": "c1"}), 1),
        (PERSONAL, "manual", "Saisie", json.dumps({"v": 1, "text": "Denis;0140000777"}), 2),
        (SHARED, "stalwart", "Carnet d'Alice", json.dumps({"v": 1, "server": "lab", "account": "a", "book": "c9"}), 1),
        (LIKE_PERSONAL, "manual", "SAMU", "{}", 1),
        ("+33140000101", "csv", "clients.csv", '{"file": "clients.csv"}', 1),
    ]
    ids = []
    for number, kind, label, settings, position in sources:
        ids.append(db.execute(
            "INSERT INTO source (number, kind, label, settings, created_at, position) VALUES (?, ?, ?, ?, ?, ?)",
            (number, kind, label, settings, AT, position)).lastrowid)
    db.executemany("INSERT INTO contact (source_id, name, number, e164, kind) VALUES (?, ?, ?, ?, ?)", [
        (ids[0], "Carole", "+33140000888", 1, None),
        (ids[0], "Carole", "+33612345678", 1, "mobile"),
        (ids[1], "Denis", "+33140000777", 1, None),
        (ids[2], "Alice", "+33140000555", 1, "work"),
        (ids[3], "SAMU", "15", 0, None),
        (ids[4], "Dupont", "+33123456789", 1, "mobile"),
    ])
    version = db.execute("SELECT value FROM meta WHERE key = 'data_version'").fetchone()[0]
    db.commit()
    db.close()
    return ids, version


def rows(db, sql):
    return [tuple(r) for r in db.execute(sql)]


def test_schema_12_upgrades_to_13_deleting_the_personal_directories_only(tmp_path):
    path = tmp_path / "cisco-pdm.db"
    ids, version = schema_12(path)
    before = sqlite3.connect(path)
    kept = {table: rows(before, f"SELECT * FROM {table} WHERE {where} ORDER BY 1") for table, where in (
        ("directory", "number != 'u7m2q9x4tz3bk'"),
        ("source", "number != 'u7m2q9x4tz3bk'"),
        ("contact", f"source_id NOT IN ({ids[0]}, {ids[1]})"),
    )}
    before.close()
    store = Store(path)
    try:
        db = store._db
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        # The personal directory, its sources, their contacts and its users are gone.
        assert PERSONAL not in store.labels() and store.sources(PERSONAL) == []
        assert rows(db, f"SELECT COUNT(*) FROM contact WHERE source_id IN ({ids[0]}, {ids[1]})") == [(0,)]
        assert table_sql(db, "directory_user") is None
        assert rows(db, "SELECT name FROM sqlite_master WHERE name LIKE 'directory_user%'") == []  # its index too
        # Its key is a deleted directory's (never used again, and phones are told it is gone); a key
        # already there keeps its date.
        gone = dict(rows(db, "SELECT key, gone_at FROM shared_gone"))
        assert set(gone) == {PERSONAL, GONE_BEFORE} and gone[GONE_BEFORE] == "2026-11-20T10:00:00+00:00"
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", gone[PERSONAL])  # as store._now() writes it
        # Everything else is exactly as it was: the additional directories (one with a key starting with
        # "u"), the line directory, their sources (same ids) and their contacts.
        for table, where in (("directory", "1"), ("source", "1"), ("contact", "1")):
            assert rows(db, f"SELECT * FROM {table} WHERE {where} ORDER BY 1") == kept[table], table
        assert {s.number for s in store.sources()} == {SHARED, LIKE_PERSONAL, "+33140000101"}
        assert [s.id for s in store.stalwart_sources("lab")] == [ids[2]]  # the additional directory's book: still read
        assert rows(db, "PRAGMA foreign_key_check") == []
        # The phones' index is rebuilt.
        assert store.data_version() == version + 1
        # The store works on as before: a new additional directory never takes a deleted key.
        assert store.add_shared("Nouveau") not in (PERSONAL, GONE_BEFORE)
    finally:
        store.close()
    fresh, upgraded = Store(tmp_path / "new.db"), sqlite3.connect(path)  # a new database: the same schema
    try:
        tables = "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index') AND sql IS NOT NULL ORDER BY name"
        assert [(n, " ".join(s.split())) for n, s in rows(fresh._db, tables)] == [
            (n, " ".join(s.split())) for n, s in rows(upgraded, tables)]
    finally:
        fresh.close()
        upgraded.close()


def test_migration_13_matches_exactly_the_old_personal_keys(tmp_path):
    """The GLOB that 13 deletes with is the regular expression personal keys were checked with,
    "u[a-km-np-z2-9]{12}" (store.PERSONAL_RE, removed): never a line's "+" number, an additional directory's key, or
    anything near one."""
    old = re.compile(r"u[a-km-np-z2-9]{12}")
    glob = "u" + "[a-km-np-z2-9]" * 12  # written again here: 13 is history, its GLOB never changes
    assert _OLD_PERSONAL_GLOB == glob and MIGRATIONS[12].count(f"GLOB '{glob}'") == 4
    db = sqlite3.connect(":memory:")
    chance = random.Random(13)
    samples = ["u7m2q9x4tz3bk", "U7M2Q9X4TZ3BK", "u7m2q9x4tz3b", "u7m2q9x4tz3bkk", "u7m2q9x4tz3bl", "u7m2q9x4tz3b0",
               "u7m2q9x4tz3b1", "u7m2q9x4tz3bo", "k7m2q9x4tz3bk", "+33140000101", "+u7m2q9x4tz3b", "u7m2q9x4tz3b ",
               " u7m2q9x4tz3b", "u7m2q9x4tz3b*", "u7m2q9x4tz3b?", "u7m2q9x4tz3b[", "uuuuuuuuuuuuu", "u222222222222",
               "u", "", "s12", "u7m2q9x4tz3bK", "u7m2q9x4tz3bé", "u7m2q9x4tz3b\n"]
    alphabet = SHARED_ALPHABET + "+0145lo-_ UK"
    for _ in range(3000):
        samples.append("u" + "".join(chance.choice(alphabet) for _ in range(chance.choice((11, 12, 12, 12, 13)))))
        samples.append("u" + "".join(chance.choice(SHARED_ALPHABET) for _ in range(12)))
    for key in samples:
        matched = db.execute("SELECT ? GLOB ?", (key, glob)).fetchone()[0]
        assert bool(matched) == bool(old.fullmatch(key)), key
    db.close()


def test_a_phone_with_a_deleted_personal_directory_gets_the_deleted_screen(tmp_path):
    """A phone that still shows a personal directory, or still has its URL, gets “Directory deleted”
    once 13 deleted it (its key is in shared_gone, read whatever the key's form), not “Access denied”."""
    from tests.test_phone import get, make_state

    schema_12(tmp_path / "db")  # the database make_state opens
    state = make_state(tmp_path)
    try:
        state.index = state._build_index()
        assert PERSONAL in state.index.gone
        for page in ("dir", "search"):
            screen = get(state, f"/phone/{page}?name=SEP000000000002&d={PERSONAL}", ip="10.1.1.2")  # its user's phone
            assert screen.find("Title").text == "Répertoire supprimé", page
            assert screen.find("Text").text == "Ce répertoire n'existe plus."
        other = get(state, f"/phone/dir?name=SEP000000000001&d={PERSONAL}&p=2")  # any phone: the same
        assert other.find("Title").text == "Répertoire supprimé"
        never = get(state, "/phone/dir?name=SEP000000000002&d=u33333333333z", ip="10.1.1.2")  # never existed
        assert never.find("Title").text == "Accès refusé"
    finally:
        state.store.close()


# ----- migration 15: the line services job ---------------------------------------------------------

T0 = 1_795_950_000.0  # a time.time() on 2026-11-29: the job's clock is given, as its tests give a fake one
DAY = 86400
JOB = "job"
CLI = "command line (dlee)"
RUN_FILE = "/var/lib/cisco-pdm/line-services-runs/20261129T1200Z-job.json"
U1 = "803576ce-6f0e-4a8b-9c3d-2a1b0c9d8e7f"  # a service's uuid
PHONE, OTHER = "SEP00AA00000002", "SEP00BB00000001"
LIMIT_REASON = ("written 2 times in 24 hours (the limit on System > Phone Settings): something undoes Cisco PDM's "
                "writes (Self Care, a change in CUCM, or a bug)")


def line_tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name GLOB 'line_*'")}


def test_a_new_database_has_the_line_services_job_stopped_by_install(store):
    job = store.line_job()
    assert (job.state, job.changed_by, job.reason) == (LINE_STOPPED, LINE_BY_INSTALL, None)
    assert not job.started and not job.braked and not store.line_job_started()
    assert abs(job.changed_at - time.time()) < 300  # when the migration ran
    assert (job.started_at, job.installation, job.heartbeat, job.next_pass_at, job.running_since, job.in_flight,
            job.crash_at, job.last_pass, job.error_at, job.error, job.activated_at, job.activated_by,
            job.run_once_at) == (None,) * 13
    assert store.line_writes(0) == [] and store.line_holds() == [] and store.line_tried() == []
    assert store.line_runs() == [] and not store.line_job_runs()
    assert line_tables(store._db) == {"line_job", "line_write", "line_hold", "line_tried", "line_run"}


def schema_14(path):
    """A database at schema 14, an install's before step 9: a directory, its source, a setting."""
    db = sqlite3.connect(path)
    replay(db, 14)
    db.execute("INSERT INTO directory (number, label, updated_at) VALUES ('+33140000101', 'Bureau', ?)", (AT,))
    db.execute("INSERT INTO source (number, kind, label, created_at, position) VALUES ('+33140000101', 'csv', "
               "'clients.csv', ?, 1)", (AT,))
    db.execute("INSERT INTO setting (key, value, set_at) VALUES ('phones.language', '\"fr\"', ?)", (AT,))
    version = db.execute("SELECT value FROM meta WHERE key = 'data_version'").fetchone()[0]
    db.commit()
    db.close()
    return version


def test_schema_18_upgrades_to_20_deleting_what_is_cisco_apps_now(tmp_path):
    """The Login Domain setting is gone (19); so are Cisco PDM's own CUCM settings, RisPort70 nodes, administrators,
    time zone, CUCM password, setup codes and logins (20): cisco-apps', shared by the host's applications. config.py refuses
    a setting the config page may not set, so none may stay. The rest does, a Stalwart password included, and the
    phones see nothing of it."""
    path = tmp_path / "cisco-pdm.db"
    db = sqlite3.connect(path)
    replay(db, 18)
    gone = {"web.login_domain": '"example.net"', "cucm.publisher": '"cucm-pub.example.net"', "cucm.api_user": '"api"',
            "cucm.axl_version": '"14.0"', "cucm.ca_pem": '"PEM"', "web.timezone": '"Europe/Paris"',
            "web.admin_groups": '["G"]', "web.admin_users": '["u"]', "web.admin_refresh_seconds": "60",
            "cucm.risport_nodes": '["sub.example.net"]'}
    kept = {"phones.language": '"fr"', "web.phone_base_url": '"http://svc.example.net/pdm"'}
    for key, value in {**gone, **kept}.items():
        db.execute("INSERT INTO setting (key, value, set_at, set_by) VALUES (?, ?, ?, 'axluser')", (key, value, AT))
    for name in ("cucm_password", "stalwart_lab"):
        db.execute("INSERT INTO secret (name, value, set_at, set_by) VALUES (?, 'pw', ?, 'axluser')", (name, AT))
    version = db.execute("SELECT value FROM meta WHERE key = 'data_version'").fetchone()[0]
    db.commit()
    db.close()
    store = Store(path)
    try:
        assert store._db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        assert store.settings() == {k: json.loads(v) for k, v in kept.items()}
        assert set(store.settings()) <= set(config.PAGE_SETTINGS)
        assert store.secret("cucm_password") is None and store.secret("stalwart_lab") == "pw"
        tables = {row[0] for row in store._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert not tables & {"setup_code", "login_failure", "last_login"} and "shared" in tables
        assert store.shared_settings() is None and store.data_version() == version
        assert store.old_publisher() == "cucm-pub.example.net"  # until cisco-apps gives its own
        store.keep_shared_settings("its settings")
        assert store.shared_settings() == "its settings" and store.old_publisher() == ""
    finally:
        store.close()


def test_what_cisco_apps_last_gave_is_kept_without_waking_the_phones(tmp_path):
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        version = store.data_version()
        store.keep_shared_settings("one")
        store.keep_shared_settings("two")
        assert store.shared_settings() == "two" and store.data_version() == version
    finally:
        store.close()


def test_schema_14_upgrades_to_15_with_the_job_stopped_by_install(tmp_path):
    """The deploy of step 9 writes nothing to CUCM: the upgrade leaves the job stopped, as on a new
    database, and changes nothing else (phones see nothing of it)."""
    path = tmp_path / "cisco-pdm.db"
    version = schema_14(path)
    store = Store(path)
    try:
        db = store._db
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        job = store.line_job()
        assert (job.state, job.changed_by, job.reason, job.in_flight, job.last_pass) == (
            LINE_STOPPED, LINE_BY_INSTALL, None, None, None)
        assert abs(job.changed_at - time.time()) < 300 and not store.line_job_started()
        assert rows(db, "SELECT COUNT(*) FROM line_job") == [(1,)]
        assert store.line_writes(0) == [] and store.line_holds() == [] and store.line_tried() == []
        assert store.labels() == {"+33140000101": "Bureau"} and store.settings() == {"phones.language": "fr"}
        assert [s.label for s in store.sources("+33140000101")] == ["clients.csv"]
        assert store.data_version() == version
        store.start_line_job("gbernard", "inst-a", now=T0)
    finally:
        store.close()
    again = Store(path)  # 15 ran once: the job's state is kept
    try:
        assert again.line_job_started() and again.line_job().changed_by == "gbernard"
    finally:
        again.close()
    fresh, upgraded = Store(tmp_path / "new.db"), sqlite3.connect(path)  # a new database: the same schema
    try:
        tables = ("SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index') AND sql IS NOT NULL "
                  "ORDER BY name")
        assert [(n, " ".join(s.split())) for n, s in rows(fresh._db, tables)] == [
            (n, " ".join(s.split())) for n, s in rows(upgraded, tables)]
    finally:
        fresh.close()
        upgraded.close()


def test_schema_15_upgrades_to_16_keeping_the_jobs_state_with_no_run_and_no_pass_asked(tmp_path):
    """The deploy of the Job Scheduler rework: the job's state as it was (Started stays Started), no
    pass asked, an empty run history; a new database gets the same schema."""
    path = tmp_path / "cisco-pdm.db"
    db = sqlite3.connect(path)
    replay(db, 15)
    db.execute("UPDATE line_job SET state = 'started', changed_at = ?, changed_by = 'gbernard', started_at = ?, "
               "installation = 'inst-a', heartbeat = ? WHERE id = 1", (T0, T0, T0 + 60))
    db.execute("INSERT INTO line_write (actor, op, device, at, outcome) VALUES ('job', 'phone', ?, ?, 'done')",
               (PHONE, T0 + 30))
    db.commit()
    db.close()
    store = Store(path)
    try:
        assert store._db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        job = store.line_job()
        assert (job.state, job.changed_by, job.started_at, job.installation, job.heartbeat) == (
            "started", "gbernard", T0, "inst-a", T0 + 60)
        assert (job.activated_at, job.activated_by, job.run_once_at) == (None, None, None)
        assert job.last_user == (T0, "gbernard")
        assert store.line_runs() == [] and [w.device for w in store.line_writes(0)] == [PHONE]
        assert store.line_job_runs() and store.line_job_started()
    finally:
        store.close()
    fresh, upgraded = Store(tmp_path / "new.db"), sqlite3.connect(path)
    try:
        tables = ("SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index') AND sql IS NOT NULL "
                  "ORDER BY name")
        assert [(n, " ".join(s.split())) for n, s in rows(fresh._db, tables)] == [
            (n, " ".join(s.split())) for n, s in rows(upgraded, tables)]
    finally:
        fresh.close()
        upgraded.close()


def test_schema_16_upgrades_to_17_keeping_the_run_history_its_rows_with_no_end_time(tmp_path):
    """The deploy of the runs listed as jobs (System > Directory Sync Jobs): the runs stored before keep their
    ids (their Job Ids) and have no end time; the next run gets the next id, never one given before,
    with its end stored; a new database gets the same schema."""
    path = tmp_path / "cisco-pdm.db"
    db = sqlite3.connect(path)
    replay(db, 16)
    db.executemany("INSERT INTO line_run (kind, at, result, processed, failed, total, who) "
                   "VALUES (?, ?, 'Success', 1, 0, 1, ?)", [("pass", T0, None), ("apply", T0 + 60, "root")])
    db.execute("DELETE FROM line_run WHERE kind = 'apply'")  # gone: its id is never given again
    db.commit()
    db.close()
    store = Store(path)
    try:
        assert store._db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        (old,) = store.line_runs()
        assert (old.id, old.kind, old.at, old.ended) == (1, "pass", T0, None)
        assert store.next_line_run_id() == 3
        assert store.add_line_run("restore", T0 + 120, "Success", processed=1, total=1, who="root",
                                  ended=T0 + 130) == 3
        assert store.line_runs()[0].ended == T0 + 130 and store.next_line_run_id() == 4
    finally:
        store.close()
    fresh, upgraded = Store(tmp_path / "new.db"), sqlite3.connect(path)
    try:
        assert fresh.next_line_run_id() == 1  # no run yet
        tables = ("SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index') AND sql IS NOT NULL "
                  "ORDER BY name")
        assert [(n, " ".join(s.split())) for n, s in rows(fresh._db, tables)] == [
            (n, " ".join(s.split())) for n, s in rows(upgraded, tables)]
    finally:
        fresh.close()
        upgraded.close()


def test_schema_17_upgrades_to_18_keeping_the_runs_with_no_submit_time(tmp_path):
    """The deploy of Submit Date Time as CUCM's, on a database as an install has it (schema 17, the
    job started, runs stored): the runs keep their ids, launch, end and Last User, with no submit time
    (the pages show their launch); the job's state is as it was; a new run stores its own; it runs
    once; a new database gets the same schema."""
    path = tmp_path / "cisco-pdm.db"
    db = sqlite3.connect(path)
    replay(db, 17)
    db.execute("UPDATE line_job SET state = 'started', changed_at = ?, changed_by = 'axladmin', started_at = ?, "
               "installation = 'inst-a', heartbeat = ?, next_pass_at = ? WHERE id = 1", (T0, T0, T0 + 660, T0 + 1260))
    db.executemany("INSERT INTO line_run (kind, at, result, processed, failed, total, who, run_file, ended) "
                   "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)",
                   [("pass", T0, "Success", 0, 3, None, None, T0 + 60),
                    ("pass", T0 + 300, "Incomplete", 1, 4, "axladmin", "20261130T100500Z-job.json", T0 + 330),
                    ("pass", T0 + 630, "Success", 0, 3, None, None, T0 + 660)])
    db.commit()
    db.close()
    store = Store(path)
    try:
        assert store._db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        third, second, first = store.line_runs()
        assert [(r.id, r.at, r.ended, r.submitted) for r in (first, second, third)] == [
            (1, T0, T0 + 60, None), (2, T0 + 300, T0 + 330, None), (3, T0 + 630, T0 + 660, None)]
        assert (second.who, second.run_file, second.result) == ("axladmin", "20261130T100500Z-job.json", "Incomplete")
        job = store.line_job()
        assert (job.state, job.started_at, job.next_pass_at) == ("started", T0, T0 + 1260)
        assert store.next_line_run_id() == 4
        assert store.add_line_run("pass", T0 + 1260, "Success", total=3, ended=T0 + 1270, submitted=T0 + 660) == 4
        assert (store.line_runs()[0].submitted, store.line_runs()[0].ended) == (T0 + 660, T0 + 1270)
        assert store.add_line_run("apply", T0 + 1400, "Success", who="root") == 5
        assert store.line_runs()[0].submitted is None  # not given: not known
    finally:
        store.close()
    again = Store(path)  # 18 ran once: the runs and their submit times stay
    try:
        assert [r.submitted for r in again.line_runs()] == [None, T0 + 660, None, None, None]
    finally:
        again.close()
    fresh, upgraded = Store(tmp_path / "new.db"), sqlite3.connect(path)
    try:
        tables = ("SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index') AND sql IS NOT NULL "
                  "ORDER BY name")
        assert [(n, " ".join(s.split())) for n, s in rows(fresh._db, tables)] == [
            (n, " ".join(s.split())) for n, s in rows(upgraded, tables)]
        assert "submitted REAL" in table_sql(upgraded, "line_run")
    finally:
        fresh.close()
        upgraded.close()


def test_the_run_history_keeps_the_last_20_runs_newest_first(store):
    version = store.data_version()
    before = time.time()
    for i in range(25):
        store.add_line_run("pass" if i % 2 else "apply", T0 + i * 600, "Success", processed=i, failed=0, total=i + 3,
                           who=None if i % 2 else "root", run_file=f"run-{i}.json" if i % 3 == 0 else None)
    runs = store.line_runs()
    assert len(runs) == 20 and [r.processed for r in runs] == list(range(24, 4, -1))
    assert runs[0] == LineRun(runs[0].id, "apply", T0 + 24 * 600, "Success", 24, 0, 27, "root", "run-24.json",
                              runs[0].ended)
    assert before <= runs[0].ended <= time.time()  # ended when stored, by default
    assert (runs[1].kind, runs[1].who, runs[1].run_file) == ("pass", None, None)
    assert rows(store._db, "SELECT COUNT(*) FROM line_run") == [(20,)]  # pruned in the database itself
    # The next id (the Job Id of the run not executed yet): after the last given, pruned rows or not.
    assert [r.id for r in runs] == list(range(25, 5, -1)) and store.next_line_run_id() == 26
    # By id, the order they ended in: a run launched earlier that ends later is the newest.
    store.add_line_run("restore", T0, "Stopped", processed=0, failed=1, total=1, who="root", ended=T0 + 5)
    assert store.line_runs()[0].kind == "restore" and len(store.line_runs()) == 20
    assert store.line_runs()[0].ended == T0 + 5
    assert store.data_version() == version  # phones see nothing of it
    for kind, result, counts in (("rename", "Success", {}), ("pass", "Done", {}), ("pass", "Success", {"total": -1})):
        with pytest.raises(StoreError, match="unknown line services run|never negative"):
            store.add_line_run(kind, T0, result, **counts)
    with pytest.raises(sqlite3.IntegrityError):
        store._db.execute("INSERT INTO line_run (kind, at, result, processed, failed, total) "
                          "VALUES ('pass', 0, 'Pending', 0, 0, 0)")


def test_activate_selected_asks_one_pass_while_stopped_and_any_stop_or_start_ends_it(store):
    t1 = time.time() + 3600  # after the migration's Stop by install
    # Stopped (as installed): a pass asked once; who and when are the Last User.
    assert not store.line_job_runs()
    assert store.activate_line_job("gbernard", now=t1)
    job = store.line_job()
    assert (job.state, job.activated_at, job.activated_by, job.run_once_at) == (LINE_STOPPED, t1, "gbernard", t1)
    assert job.last_user == (t1, "gbernard") and store.line_job_runs() and not store.line_job_started()
    # Its end clears it, only when it is the one asked then.
    assert not store.end_line_once(t1 - 1) and store.line_job().run_once_at == t1
    assert store.end_line_once(t1) and store.line_job().run_once_at is None and not store.line_job_runs()
    # A stop from the command line ends a pass asked: it counts as a stop, by its user.
    store.activate_line_job("gbernard", now=t1 + 60)
    assert store.stop_line_job(CLI, now=t1 + 70)
    job = store.line_job()
    assert (job.run_once_at, job.changed_by, job.changed_at, job.last_user) == (None, CLI, t1 + 70, (t1 + 70, CLI))
    assert not store.stop_line_job(CLI, now=t1 + 80)  # nothing more to stop
    # A brake during the pass asked: its reason is kept, and the pass ends.
    store.activate_line_job("gbernard", now=t1 + 100)
    assert store.stop_line_job(LINE_BY_PDM, f"{PHONE} not registered again within 3 minutes", now=t1 + 110)
    job = store.line_job()
    assert job.braked and job.run_once_at is None
    # A stop with a reason held already: a pass asked ends, the stop and its reason stay.
    store._db.execute("UPDATE line_job SET run_once_at = ? WHERE id = 1", (t1 + 120,))
    assert store.stop_line_job("gbernard", now=t1 + 130)
    job = store.line_job()
    assert (job.run_once_at, job.changed_by, job.changed_at) == (None, LINE_BY_PDM, t1 + 110) and job.braked
    # Started: Activate Selected brings the next pass forward, and asks no pass of its own.
    store.activate_line_job("gbernard", now=t1 + 140)
    store._db.execute("UPDATE line_job SET run_once_at = ? WHERE id = 1", (t1 + 140,))
    store.start_line_job("dlee", "inst-a", now=t1 + 150)  # a Start ends a pass asked, too
    assert store.line_job().run_once_at is None
    assert not store.activate_line_job("gbernard", now=t1 + 160)
    job = store.line_job()
    assert (job.run_once_at, job.activated_by, job.last_user) == (None, "gbernard", (t1 + 160, "gbernard"))
    # A clean shutdown ends one asked; service start clears whichever is left (end_line_once()).
    store.stop_line_job("gbernard", now=t1 + 170)
    store.activate_line_job("gbernard", now=t1 + 180)
    store.mark_line_shutdown()
    assert store.line_job().run_once_at is None
    store.activate_line_job("gbernard", now=t1 + 190)
    assert store.end_line_once() and not store.end_line_once()
    for by in ("", LINE_BY_PDM, LINE_BY_INSTALL):
        with pytest.raises(StoreError):
            store.activate_line_job(by)


def test_the_tables_check_what_the_engine_and_the_job_name():
    """The CHECKs of migration 15 accept exactly the operations the engine writes and the kinds of
    holds the job keeps until the next Start, and the write log's "in flight" is the run file's."""
    assert LINE_OPS == (lineapply.ADD, lineapply.UPDATE, lineapply.REMOVE, lineapply.PHONE_WRITE)
    assert LINE_IN_FLIGHT == lineapply.IN_FLIGHT
    assert "CHECK (op IN (" + ", ".join(f"'{op}'" for op in LINE_OPS) + "))" in MIGRATIONS[14]
    assert "CHECK (kind IN (" + ", ".join(f"'{kind}'" for kind in LINE_HOLD_KINDS) + "))" in MIGRATIONS[14]
    db = sqlite3.connect(":memory:")
    replay(db, 15)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO line_write (actor, op, device, at, outcome) VALUES ('job', 'rename', 'SEP1', 0, 'x')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO line_hold (kind, reason, at) VALUES ('fault', 'x', 0)")  # holds nothing
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO line_job (id, state, changed_at, changed_by) VALUES (2, 'stopped', 0, 'x')")  # one row
    db.close()


def test_start_and_stop(store):
    version = store.data_version()
    store.add_line_hold(LINE_HOLD_FAULT, "SOAP fault: Could not update", device=PHONE, now=T0 - 30 * DAY)
    store.add_line_tried("Cisco 8845", "SIP", PHONE, now=T0 - DAY)
    write = store.record_line_write(JOB, "phone", device=PHONE, now=T0 - 60)
    store.start_line_job("gbernard", "inst-a", now=T0)
    job = store.line_job()
    assert job.started and store.line_job_started() and not job.braked
    assert (job.changed_at, job.changed_by, job.reason, job.started_at, job.installation, job.heartbeat) == (
        T0, "gbernard", None, T0, "inst-a", T0)
    # The holds until the next Start go; the write log (the 60-minute spacing) and the tried models stay.
    assert store.line_holds() == []
    assert [w.id for w in store.line_writes(0)] == [write]
    assert [t.model for t in store.line_tried()] == ["Cisco 8845"]
    # An admin's Stop; a second stop changes nothing.
    assert store.stop_line_job("gbernard", now=T0 + 60)
    assert not store.stop_line_job(CLI, now=T0 + 120)
    job = store.line_job()
    assert (job.state, job.changed_at, job.changed_by, job.reason, job.started_at) == (
        LINE_STOPPED, T0 + 60, "gbernard", None, T0)
    assert not job.braked and not store.line_job_started()
    # A brake that comes while the stopped pass ends is kept, to be read before the next Start; the first
    # brake's reason is never replaced, nor by an admin's Stop: the brake holds until a Start.
    assert store.stop_line_job(LINE_BY_PDM, f"{PHONE} not registered again within 3 minutes", now=T0 + 180)
    assert not store.stop_line_job(LINE_BY_PDM, "the 3rd SOAP fault since the last Start", now=T0 + 190)
    assert not store.stop_line_job("gbernard", now=T0 + 200)
    job = store.line_job()
    assert job.braked and (job.changed_at, job.changed_by, job.reason) == (
        T0 + 180, LINE_BY_PDM, f"{PHONE} not registered again within 3 minutes")
    # A Start clears the brake.
    store.start_line_job("dlee", "inst-a", now=T0 + 300)
    job = store.line_job()
    assert job.started and not job.braked
    assert (job.changed_by, job.reason, job.started_at) == ("dlee", None, T0 + 300)
    # A brake of a started job; the installation check at service start, which is no brake.
    assert store.stop_line_job(LINE_BY_PDM, f"Cisco PDM's plan does not converge on {PHONE} (a bug)", now=T0 + 400)
    assert store.line_job().braked
    store.start_line_job("dlee", "inst-b", now=T0 + 500)
    assert store.stop_line_job(LINE_BY_INSTALL, "database moved", now=T0 + 600)
    job = store.line_job()
    assert (job.changed_by, job.reason, job.installation) == (LINE_BY_INSTALL, "database moved", "inst-b")
    assert not job.braked
    assert store.data_version() == version  # phones see nothing of the job
    for by, installation in (("", "inst-a"), ("gbernard", "")):
        with pytest.raises(StoreError, match="needs who made it"):
            store.start_line_job(by, installation)
    for by, reason in (("", None), (LINE_BY_PDM, "")):
        with pytest.raises(StoreError, match="needs who made it"):
            store.stop_line_job(by, reason)
    # Only an admin starts it (a brake is never lifted on its own), and a brake or the installation check
    # always says why: a brake without a reason would show no warning, and the next brake would replace it.
    for by in (LINE_BY_PDM, LINE_BY_INSTALL):
        with pytest.raises(StoreError, match="only an admin starts"):
            store.start_line_job(by, "inst-a")
    for by in (LINE_BY_PDM, LINE_BY_INSTALL):
        with pytest.raises(StoreError, match=f"by {by} needs its reason"):
            store.stop_line_job(by)
    assert store.line_job() == job


def test_a_stop_from_another_process_is_seen_by_the_job(tmp_path):
    """`directory-sync stop` writes Stopped through its own connection: the job's next read sees it."""
    job_store, cli_store = Store(tmp_path / "db"), Store(tmp_path / "db")
    try:
        job_store.start_line_job("gbernard", "inst-a", now=T0)
        assert cli_store.line_job_started()
        assert cli_store.stop_line_job(CLI, now=T0 + 60)
        assert not job_store.line_job_started()
        assert (job_store.line_job().changed_by, job_store.line_job().changed_at) == (CLI, T0 + 60)
    finally:
        job_store.close()
        cli_store.close()


def test_a_missing_job_row_counts_as_stopped(store):
    store._db.execute("DELETE FROM line_job")
    assert not store.line_job_started()
    with pytest.raises(StoreError, match="missing"):
        store.line_job()
    with pytest.raises(StoreError, match="missing"):
        store.record_line_write(JOB, "phone", device=PHONE, in_flight=True)
    with pytest.raises(StoreError, match="missing"):
        store.note_line_crash()
    assert store.line_writes(0) == []
    assert store.stop_line_job(CLI, now=T0)  # a stop makes it again, stopped
    assert (store.line_job().state, store.line_job().changed_by) == (LINE_STOPPED, CLI)
    store._db.execute("DELETE FROM line_job")
    store.start_line_job("gbernard", "inst-a", now=T0 + 60)  # so does a Start, started
    assert store.line_job_started() and store.line_job().installation == "inst-a"


def test_the_heartbeat_and_the_pass_times(store):
    store.start_line_job("gbernard", "inst-a", now=T0)
    store.line_pass_began(now=T0 + 5)
    job = store.line_job()
    assert (job.running_since, job.next_pass_at, job.heartbeat) == (T0 + 5, None, T0 + 5)
    store.line_pass_ended(T0 + 700, now=T0 + 100)
    job = store.line_job()
    assert (job.running_since, job.next_pass_at, job.heartbeat) == (None, T0 + 700, T0 + 100)
    store.line_heartbeat(now=T0 + 800)
    job = store.line_job()
    assert (job.heartbeat, job.next_pass_at) == (T0 + 800, T0 + 700)
    store.line_pass_ended(None, now=T0 + 900)  # stopped: no pass is due
    assert (store.line_job().next_pass_at, store.line_job().heartbeat) == (None, T0 + 900)
    store.line_heartbeat()
    assert abs(store.line_job().heartbeat - time.time()) < 300  # the wall clock, when no time is given


def test_the_write_log_and_its_pruning(store):
    version = store.data_version()
    cli = store.record_line_write(CLI, "phone", device=PHONE, now=T0)
    add = store.record_line_write(JOB, "add", number="+33199001899", now=T0 + 60)
    assert store.line_writes(0) == [LineWrite(cli, CLI, "phone", T0, LINE_IN_FLIGHT, device=PHONE),
                                    LineWrite(add, JOB, "add", T0 + 60, LINE_IN_FLIGHT, number="+33199001899")]
    assert store.line_job().in_flight is None  # no in-flight record asked: the job's is not touched
    store.settle_line_write(cli, "done")
    store.settle_line_write(add, "maybe done", service=U1)  # an add's uuid is known once it is settled
    assert [(w.outcome, w.service) for w in store.line_writes(0)] == [("done", None), ("maybe done", U1)]
    store.settle_line_write(add, "done")  # its uuid stays
    assert [(w.id, w.outcome, w.service) for w in store.line_writes(T0 + 30)] == [(add, "done", U1)]
    # The rows older than 24 hours go when a write is recorded, or when the log is pruned.
    late = store.record_line_write(JOB, "remove", service=U1, now=T0 + DAY + 30)
    assert [w.id for w in store.line_writes(0)] == [add, late]
    assert store.prune_line_writes(now=T0 + DAY + 61) == 1 and [w.id for w in store.line_writes(0)] == [late]
    assert store.prune_line_writes(now=T0 + DAY + 62) == 0
    store.settle_line_write(cli, "not done")  # a pruned row: nothing to settle
    assert [w.id for w in store.line_writes(0)] == [late]
    # A row's id is never used again (the in-flight record names its row), even once every row went.
    assert store.prune_line_writes(now=T0 + 3 * DAY) == 1 and store.line_writes(0) == []
    assert store.record_line_write(JOB, "phone", device=OTHER, now=T0 + 3 * DAY) > late
    assert store.data_version() == version


def test_the_write_log_refuses_what_is_not_a_write(store):
    with pytest.raises(StoreError, match="unknown line services write"):
        store.record_line_write(JOB, "rename", device=PHONE)
    # Each write names what the rules count it by: a phone write without its device would escape the
    # 60-minute spacing and the per-phone limit.
    refused = [
        ("phone write needs its actor and its device", dict(op="phone")),
        ("phone write needs its actor and its device", dict(op="phone", number="+33199001899", service=U1)),
        ("add write needs its actor and its number", dict(op="add", service=U1)),
        ("update write needs its actor and its service", dict(op="update", number="+33199001899")),
        ("remove write needs its actor and its service", dict(op="remove", number="+33199001899")),
    ]
    for match, write in refused:
        with pytest.raises(StoreError, match=match):
            store.record_line_write(JOB, **write)
        with pytest.raises(StoreError, match=match):
            store.record_line_write(JOB, **write, in_flight=True)
    assert store.line_writes(0) == [] and store.line_job().in_flight is None
    with pytest.raises(StoreError, match="needs its actor"):
        store.record_line_write("", "phone", device=PHONE)
    with pytest.raises(StoreError, match="only the job's in-flight record"):
        store.record_line_write(CLI, "phone", device=PHONE, run_file=RUN_FILE)
    write = store.record_line_write(CLI, "phone", device=PHONE, now=T0)
    for outcome in ("", LINE_IN_FLIGHT):
        with pytest.raises(StoreError, match="not the outcome of a settled write"):
            store.settle_line_write(write, outcome)
    assert [(w.id, w.outcome) for w in store.line_writes(0)] == [(write, LINE_IN_FLIGHT)]


def test_the_in_flight_record(store):
    """The job's write in flight is stored with its row before the POST, and cleared once that write is
    settled, matched by the row's id: one write at a time, and a record is never written over."""
    store.start_line_job("gbernard", "inst-a", now=T0)
    phone = store.record_line_write(JOB, "phone", device=PHONE, in_flight=True, registered=True,
                                    timestamp=1795949990, run_file=RUN_FILE, now=T0 + 10)
    assert store.line_job().in_flight == LineInFlight(phone, "phone", T0 + 10, device=PHONE, registered=True,
                                                      timestamp=1795949990, run_file=RUN_FILE)
    assert [(w.id, w.outcome) for w in store.line_writes(0)] == [(phone, LINE_IN_FLIGHT)]
    # A second one is refused, and nothing is stored.
    with pytest.raises(StoreError, match="not settled yet: nothing recorded"):
        store.record_line_write(JOB, "phone", device=OTHER, in_flight=True, registered=False, now=T0 + 20)
    assert [w.id for w in store.line_writes(0)] == [phone] and store.line_job().in_flight.write == phone
    # Another writer's row settled meanwhile leaves the job's record as it is.
    other = store.record_line_write(CLI, "phone", device=OTHER, now=T0 + 30)
    store.settle_line_write(other, "done")
    assert store.line_job().in_flight.write == phone
    # A clean shutdown marks it ("shutdown during a write"); settled, it goes, with its mark.
    assert store.mark_line_shutdown() and store.line_job().in_flight.shutdown
    store.settle_line_write(phone, "done")
    assert store.line_job().in_flight is None and not store.mark_line_shutdown()
    assert [w.outcome for w in store.line_writes(0)] == ["done", "done"]
    # An add: no uuid before its POST, its uuid once settled. A new record starts unmarked.
    add = store.record_line_write(JOB, "add", number="+33199001899", in_flight=True, run_file=RUN_FILE, now=T0 + 40)
    assert store.line_job().in_flight == LineInFlight(add, "add", T0 + 40, number="+33199001899", run_file=RUN_FILE)
    store.settle_line_write(add, "done", service=U1)
    assert store.line_job().in_flight is None and store.line_writes(T0 + 40)[0].service == U1
    # A phone that RisPort did not show registered before its write.
    blind = store.record_line_write(JOB, "phone", device=OTHER, in_flight=True, registered=False, now=T0 + 50)
    assert store.line_job().in_flight == LineInFlight(blind, "phone", T0 + 50, device=OTHER, registered=False)
    assert store.line_job().started  # the job's state is not touched
    # The run file as lineapply.RunFile gives it (a path): kept as its text.
    store.settle_line_write(blind, "done")
    path = store.record_line_write(JOB, "phone", device=PHONE, in_flight=True, registered=True,
                                   run_file=pathlib.PurePosixPath(RUN_FILE), now=T0 + 60)
    assert store.line_job().in_flight.run_file == RUN_FILE
    store.settle_line_write(path, "done")


def test_a_clean_shutdown_stops_showing_the_pass_it_cut_and_the_next_pass(store):
    """mark_line_shutdown, in its one database write: the record marked, and the pass's times cleared
    (`cisco-pdm check` reads them while the service is down), with a record or without; the
    heartbeat stays."""
    store.start_line_job("gbernard", "inst-a", now=T0)
    store.line_pass_began(now=T0 + 5)
    write = store.record_line_write(JOB, "phone", device=PHONE, in_flight=True, registered=True, now=T0 + 10)
    assert store.mark_line_shutdown()
    job = store.line_job()
    assert (job.running_since, job.next_pass_at, job.in_flight.shutdown, job.heartbeat) == (None, None, True, T0 + 5)
    store.settle_line_write(write, "done")
    store.line_pass_ended(T0 + 600, now=T0 + 20)  # the loop waits for its next pass
    assert not store.mark_line_shutdown()
    job = store.line_job()
    assert (job.running_since, job.next_pass_at, job.in_flight, job.heartbeat) == (None, None, None, T0 + 20)


def test_the_write_log_row_and_the_in_flight_record_are_stored_together(store):
    """Both are committed before the POST, or neither (3.18): nothing is then sent."""
    def disk_full(full):  # the job's record cannot be changed: the line_job update fails after the row's
        if full:
            store._db.execute("CREATE TEMP TRIGGER full BEFORE UPDATE OF in_flight_write ON line_job "
                              "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END")
        else:
            store._db.execute("DROP TRIGGER full")

    store.start_line_job("gbernard", "inst-a", now=T0)
    kept = store.record_line_write(JOB, "phone", device=PHONE, in_flight=True, registered=True, now=T0 + 10)
    disk_full(True)
    with pytest.raises(sqlite3.IntegrityError, match="disk is full"):  # settled: its row stays in flight too
        store.settle_line_write(kept, "done")
    assert [(w.id, w.outcome) for w in store.line_writes(0)] == [(kept, LINE_IN_FLIGHT)]
    assert store.line_job().in_flight.write == kept
    disk_full(False)
    store.settle_line_write(kept, "done")
    disk_full(True)
    with pytest.raises(sqlite3.IntegrityError, match="disk is full"):  # recorded: no row without its record
        store.record_line_write(JOB, "phone", device=OTHER, in_flight=True, registered=True, now=T0 + 20)
    assert [(w.id, w.outcome) for w in store.line_writes(0)] == [(kept, "done")]
    assert store.line_job().in_flight is None
    disk_full(False)
    assert store.record_line_write(JOB, "phone", device=OTHER, in_flight=True, registered=True, now=T0 + 30) > kept


def test_the_last_record_left_by_a_crash(store):
    """At service start, the in-flight record found: a crash's (unmarked) is noted with its write time,
    and gives the one before, for "twice in 24 hours"; one marked at a shutdown never counts."""
    store.start_line_job("gbernard", "inst-a", now=T0)
    assert store.note_line_crash() == (None, None) and store.line_job().crash_at is None  # nothing in flight
    first = store.record_line_write(JOB, "phone", device=PHONE, in_flight=True, registered=True, now=T0 + 10)
    assert store.note_line_crash() == (None, T0 + 10) and store.line_job().crash_at == T0 + 10  # the first crash
    store.settle_line_write(first, "done")
    marked = store.record_line_write(JOB, "phone", device=OTHER, in_flight=True, registered=True, now=T0 + 3600)
    assert store.mark_line_shutdown()
    assert store.note_line_crash() == (None, None)  # a clean shutdown's: not counted
    assert store.line_job().crash_at == T0 + 10
    store.settle_line_write(marked, "done")
    second = store.record_line_write(JOB, "add", number="+33199001899", in_flight=True, now=T0 + 7200)
    assert store.note_line_crash() == (T0 + 10, T0 + 7200) and store.line_job().crash_at == T0 + 7200  # the one before
    store.settle_line_write(second, "not done")
    store.start_line_job("gbernard", "inst-a", now=T0 + 9000)  # a Start keeps it: "twice in 24 hours" counts crashes
    assert store.line_job().crash_at == T0 + 7200
    # A record not settled when the process stops again without marking it counts again: the job marks
    # its record at every shutdown while there is one, so a clean one never counts. Counted already, it
    # counts with the loop's last heartbeat (the last turn before this stop), never with its own write
    # time again: before any turn (the heartbeat is the Start's), the second stop is that write's time.
    third = store.record_line_write(JOB, "phone", device=PHONE, in_flight=True, registered=True, now=T0 + 9600)
    assert store.note_line_crash() == (T0 + 7200, T0 + 9600) and store.note_line_crash() == (T0 + 9600, T0 + 9600)
    store.line_heartbeat(now=T0 + 9600 + 3 * DAY)  # the loop turned for 3 days, then the power was lost
    assert store.note_line_crash() == (T0 + 9600, T0 + 9600 + 3 * DAY)
    assert store.mark_line_shutdown() and store.note_line_crash() == (None, None)
    assert store.line_job().crash_at == T0 + 9600 + 3 * DAY and store.line_job().in_flight.write == third


def test_the_last_pass_summary_and_the_last_error(store):
    items = tuple(LineHold("not registered", "not registered: waits for the next pass", T0, device=f"SEP{n:012X}")
                  for n in range(25))
    summary = LinePass(at=T0, seconds=95.5, added=1, written=2, held=26, waiting=1, not_done=1, left=3,
                       kinds={"removals waiting": 1, "this pass": 25}, items=items, run_file="20261129T1200Z-job.json")
    store.set_line_last_pass(summary)
    stored = store.line_job().last_pass
    assert stored == replace(summary, items=items[:LINE_HELD_MAX]) and len(stored.items) == 20
    assert (stored.held, stored.kinds) == (26, {"removals waiting": 1, "this pass": 25})  # all counted
    # A service is named by its uuid: what the job gives is kept as it is, field for field.
    stale = LineHold("stale copy", "stale copy of service 803576ce: Update Subscriptions on it in CUCM first", T0,
                     device=PHONE, service=U1)
    waiting = LineHold("removal waiting", "unsubscribe from +33199001899: seen in 2 of 3 passes", T0 - 600,
                       device=OTHER, number="+33199001899", service=U1)
    store.set_line_last_pass(LinePass(at=T0 + 600, seconds=2, held=2, items=(waiting, stale)))
    assert store.line_job().last_pass == LinePass(at=T0 + 600, seconds=2, held=2, items=(waiting, stale))
    # The last error stays until the next one, whatever the passes in between.
    store.set_line_error("CucmError: HTTP 503", now=T0 + 700)
    store.set_line_last_pass(LinePass(at=T0 + 1300, seconds=1))
    job = store.line_job()
    assert (job.error_at, job.error) == (T0 + 700, "CucmError: HTTP 503")
    assert job.last_pass == LinePass(at=T0 + 1300, seconds=1)
    with pytest.raises(StoreError, match="needs its words"):
        store.set_line_error("")
    # Held items are LineHold records: lineapply's Hold (no time) would be stored as a summary that does
    # not read back, and the page would lose the last pass. Refused, and the summary before stays.
    hold = lineapply.Hold("stale copy", "stale copy of service 803576ce", device=PHONE, service=U1)
    with pytest.raises(StoreError, match="LineHold records"):
        store.set_line_last_pass(LinePass(at=T0 + 1400, seconds=1, held=2, items=(stale, hold)))
    assert store.line_job().last_pass == LinePass(at=T0 + 1300, seconds=1)
    # A summary that does not read is not shown (the job decides nothing from it): the rest of the state reads.
    for text in ('{"at": 1', '{"at": 1, "seconds": 2}', '[]', '{"at": "x"}'):
        store._db.execute("UPDATE line_job SET last_pass = ?", (text,))
        job = store.line_job()
        assert job.last_pass is None and job.error == "CucmError: HTTP 503", text
    assert store.stop_line_job(CLI) is False  # already stopped: as it was


def test_the_holds_until_the_next_start(store):
    store.start_line_job("gbernard", "inst-a", now=T0 - DAY)
    store.add_line_hold(LINE_HOLD_LIMIT, LIMIT_REASON, device=PHONE, now=T0)
    store.add_line_hold(LINE_HOLD_FAULT, "add: SOAP fault: Could not insert new row", number="+33199001899",
                        now=T0 + 10)
    store.add_line_hold(LINE_HOLD_FAULT, "remove: SOAP fault: Cannot delete", service=U1, now=T0 + 20)
    first = f"first Cisco 7925 SCCP written: {OTHER}; check its screen, then Start"
    store.add_line_hold(LINE_HOLD_MODEL, first, model="Cisco 7925", protocol="SCCP", now=T0 + 30)
    holds = store.line_holds()
    assert holds == [
        LineHold(LINE_HOLD_LIMIT, LIMIT_REASON, T0, device=PHONE),
        LineHold(LINE_HOLD_FAULT, "add: SOAP fault: Could not insert new row", T0 + 10, number="+33199001899"),
        LineHold(LINE_HOLD_FAULT, "remove: SOAP fault: Cannot delete", T0 + 20, service=U1),
        LineHold(LINE_HOLD_MODEL, first, T0 + 30, model="Cisco 7925", protocol="SCCP"),
    ]
    assert sum(1 for h in holds if h.kind == LINE_HOLD_FAULT) == 2  # the faults since the last Start
    # Never pruned, however old (the limit's hold stays after the writes are 24 hours old).
    store.record_line_write(JOB, "phone", device=OTHER, now=T0 + 40 * DAY)
    assert store.prune_line_writes(now=T0 + 40 * DAY) == 0 and store.line_holds() == holds
    # Only a Start deletes them, all of them.
    store.stop_line_job("gbernard", now=T0 + 40 * DAY)
    assert store.line_holds() == holds
    store.start_line_job("gbernard", "inst-a", now=T0 + 40 * DAY)
    assert store.line_holds() == []
    refused = [
        ("unknown line services hold", dict(kind="stale copy", reason="x", device=PHONE)),
        ("needs its reason", dict(kind=LINE_HOLD_FAULT, reason="", device=PHONE)),
        ("needs its reason", dict(kind=LINE_HOLD_FAULT, reason="x")),
        ("holds a device", dict(kind=LINE_HOLD_LIMIT, reason="x", number="+33199001899")),
        ("model and protocol", dict(kind=LINE_HOLD_MODEL, reason="x", model="Cisco 7925")),
        ("model and protocol", dict(kind=LINE_HOLD_MODEL, reason="x", device=PHONE)),
        # A device would keep out its first phone alone, and the rest of the model would be written.
        ("and no device", dict(kind=LINE_HOLD_MODEL, reason=first, model="Cisco 7925", protocol="SCCP", device=OTHER)),
    ]
    for match, hold in refused:
        with pytest.raises(StoreError, match=match):
            store.add_line_hold(**hold)
    assert store.line_holds() == []


def test_the_tried_models(store):
    assert store.add_line_tried("Cisco 8845", "SIP", PHONE, now=T0)
    assert not store.add_line_tried("Cisco 8845", "SIP", "SEP00AA00000003", now=T0 + 60)  # its first phone stays
    assert store.add_line_tried("Cisco 7925", "SCCP", OTHER, now=T0 + 120)
    assert store.add_line_tried("Cisco 8845", "SCCP", "SEP00AA00000004", now=T0 + 180)  # another protocol: another
    tried = [LineTried("Cisco 7925", "SCCP", OTHER, T0 + 120),
             LineTried("Cisco 8845", "SCCP", "SEP00AA00000004", T0 + 180),
             LineTried("Cisco 8845", "SIP", PHONE, T0)]
    assert store.line_tried() == tried
    # Kept for good: a Start, a stop and the pruning leave them.
    store.start_line_job("gbernard", "inst-a", now=T0 + 400 * DAY)
    store.stop_line_job(LINE_BY_PDM, f"{PHONE} not registered again within 3 minutes", now=T0 + 400 * DAY)
    store.prune_line_writes(now=T0 + 400 * DAY)
    assert store.line_tried() == tried
    for model, protocol, device in (("", "SIP", PHONE), ("Cisco 8845", "", PHONE), ("Cisco 8845", "SIP", "")):
        with pytest.raises(StoreError, match="needs its model, protocol and device"):
            store.add_line_tried(model, protocol, device)


def test_a_database_that_cannot_be_written_changes_nothing(tmp_path):
    """The job fails closed on its database (3.18): a write that cannot be committed (here: another
    process holds the database) raises and changes nothing. So nothing is sent (the write-log row and
    the in-flight record), the record stays unmarked (a crash's, the safe side), and a brake that
    cannot be stored leaves the database as it was (the job stays stopped in its process alone)."""
    path = tmp_path / "db"
    store = Store(path)
    other = sqlite3.connect(path, isolation_level=None)
    try:
        store.start_line_job("gbernard", "inst-a", now=T0)
        write = store.record_line_write(JOB, "phone", device=PHONE, in_flight=True, registered=True, timestamp=1,
                                        run_file=RUN_FILE, now=T0 + 10)
        before = store.line_job()
        store._db.execute("PRAGMA busy_timeout = 0")  # "database is locked" at once, not after 5 s
        other.execute("BEGIN IMMEDIATE")
        writes = [
            lambda: store.record_line_write(CLI, "phone", device=OTHER, now=T0 + 20),
            lambda: store.settle_line_write(write, "done"),
            lambda: store.mark_line_shutdown(),
            lambda: store.stop_line_job(LINE_BY_PDM, f"{PHONE} not registered again within 3 minutes"),
            lambda: store.start_line_job("dlee", "inst-b"),
            lambda: store.add_line_hold(LINE_HOLD_FAULT, "SOAP fault: Could not update", device=PHONE),
            lambda: store.add_line_tried("Cisco 8845", "SIP", PHONE),
            lambda: store.note_line_crash(),
            lambda: store.line_heartbeat(),
            lambda: store.line_pass_began(),
            lambda: store.line_pass_ended(T0 + 600),
            lambda: store.set_line_last_pass(LinePass(at=T0, seconds=1)),
            lambda: store.set_line_error("CucmError: HTTP 503"),
            lambda: store.prune_line_writes(T0 + 3 * DAY),
        ]
        for call in writes:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                call()
        other.execute("ROLLBACK")
        assert store.line_job() == before and not before.in_flight.shutdown
        assert [(w.id, w.outcome) for w in store.line_writes(0)] == [(write, LINE_IN_FLIGHT)]
        assert store.line_holds() == [] and store.line_tried() == []
    finally:
        other.close()
        store.close()
