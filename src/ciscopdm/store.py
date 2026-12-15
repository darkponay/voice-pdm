"""SQLite storage: directories, their sources and the contacts read from them.

One directory per +E.164 number, plus the additional directories (keys such as
"k7m2q9x4tz3b"), each a CUCM IP Phone Service of its own that CUCM puts on the
phones it chooses. A directory has a label (its title on the phone) and
any number of sources (a CSV file, an address book...). Contacts are stored per
source and merged per directory when they are served.

Additional directories are created only by add_shared(), which draws their key at
random (new_shared_key): a phone cannot open one by guessing its key. A deleted
key is kept in shared_gone, so it is never used twice (an old phone page or
service can never open another directory) and phones are told it is gone (so are
the keys of the directories migration 13 deleted). Who may change them is not kept
here: Cisco PDM's admins are read from CUCM (cucm/admins.py).

Every write bumps a counter (data_version), so the running service notices
changes made by the command line or the config page and reloads its index.

The line services job (cucm/linejob.py) keeps its records here too (migration 15): its
state, one line_job row (started or stopped, by whom and why, the installation, the heartbeat,
the pass times, the write in flight, the last pass summary and error), the write log
(line_write: every POST of the job and of `directory-sync apply` and `restore`, kept 24 hours),
its holds until the next Start (line_hold) and the models it has tried (line_tried). Phones
see nothing of them, so those writes leave data_version as it is, and what they keep names
devices, numbers, models and services (by uuid) only, never a label, a copy name or a
service name.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ciscopdm.config import StalwartConfig
from ciscopdm.contacts import Contact, clean_text, fold

# The keys of the personal directories that migration 13 deletes: "u" and 12 symbols of SHARED_ALPHABET
# (the regular expression "u[a-km-np-z2-9]{12}" they were checked with), as an SQLite GLOB: case-sensitive,
# and it matches the whole value, so exactly 13 characters. Part of migration 13, so history like the
# migrations themselves: never edit it (tests/test_store.py checks it against its own copy).
_OLD_PERSONAL_GLOB = "u" + "[a-km-np-z2-9]" * 12

# Each entry upgrades the schema by one version (PRAGMA user_version).
MIGRATIONS = [
    """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
    INSERT INTO meta (key, value) VALUES ('data_version', 0);

    CREATE TABLE directory (
        number     TEXT PRIMARY KEY,           -- +E.164
        label      TEXT,                       -- shown on the phone menu; NULL = the number
        updated_at TEXT NOT NULL
    );

    CREATE TABLE source (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        number     TEXT NOT NULL REFERENCES directory(number) ON DELETE CASCADE,
        kind       TEXT NOT NULL,              -- 'csv', 'manual', 'cucm_lines', 'cucm_users', 'stalwart'
        label      TEXT NOT NULL,              -- file name, address book name...
        owner      TEXT,                       -- user who attached it (casefolded), NULL = administrator
        settings   TEXT NOT NULL DEFAULT '{}', -- JSON, depends on kind
        created_at TEXT NOT NULL,
        synced_at  TEXT,
        status     TEXT NOT NULL DEFAULT 'new',  -- 'new', 'ok', 'error'
        message    TEXT
    );
    CREATE INDEX source_number ON source(number);

    CREATE TABLE contact (
        source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
        name      TEXT NOT NULL,
        number    TEXT NOT NULL,
        e164      INTEGER NOT NULL,
        kind      TEXT
    );
    CREATE INDEX contact_source ON contact(source_id);
    """,
    # 2: additional directories (keys "s1", "s2"... in directory.number) and their editors.
    """
    INSERT INTO meta (key, value) VALUES ('next_shared', 1);

    CREATE TABLE shared_editor (
        userid   TEXT PRIMARY KEY,                 -- CUCM user ID, casefolded
        added_by TEXT NOT NULL,
        added_at TEXT NOT NULL
    );
    """,
    # 3: admins only. CUCM's access control groups decide who may change anything:
    # no list of editors here any more.
    """
    DROP TABLE shared_editor;
    """,
    # 4: random keys for the additional directories (see _migrate_random_keys).
    lambda db: _migrate_random_keys(db),
    # 5: the order of a directory's sources (the first source that has a number names it on
    # the phones; today's order, by id, is kept), and each directory's own settings
    # ({"v": 1, "sort": "name" or "number"}).
    """
    ALTER TABLE source ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
    UPDATE source SET position = id;
    ALTER TABLE directory ADD COLUMN settings TEXT NOT NULL DEFAULT '{}';
    """,
    # 6: the config page's failed logins that CUCM saw (an admin account, its password
    # sent), so that a restart does not clear the count that keeps CUCM from locking it.
    """
    CREATE TABLE login_failure (
        userid  TEXT PRIMARY KEY,  -- an admin's CUCM user ID, casefolded
        count   INTEGER NOT NULL,  -- failures in the current streak (sessions.LoginThrottle)
        last_at REAL NOT NULL      -- the last one, time.time()
    );
    """,
    # 7: personal directories (“Personal Directories”): the CUCM users each is linked to.
    # Their phones (owner, controlled devices, Extension Mobility user) list it.
    """
    CREATE TABLE directory_user (
        number TEXT NOT NULL REFERENCES directory(number) ON DELETE CASCADE,  -- a personal directory's key
        userid TEXT NOT NULL,                                                  -- a CUCM user ID, casefolded
        PRIMARY KEY (number, userid)
    );
    CREATE INDEX directory_user_userid ON directory_user(userid);
    """,
    # 8: the configuration set on the config page: the Stalwart servers, and the secrets
    # (passwords) Cisco PDM uses, kept here as they are: the database is Cisco PDM's alone
    # (0600). Never shown back on a page, logged or printed.
    """
    CREATE TABLE secret (
        name   TEXT PRIMARY KEY,  -- e.g. stalwart_mail
        value  TEXT NOT NULL,
        set_at TEXT NOT NULL,
        set_by TEXT               -- who set it (config page user, or "... (command line)")
    );
    CREATE TABLE stalwart_server (
        name            TEXT PRIMARY KEY,  -- a-z, 0-9, "-": in the sources' settings and the secret's name
        url             TEXT NOT NULL,     -- https://host[:port]
        user            TEXT NOT NULL,     -- Cisco PDM's own account there
        refresh_seconds INTEGER NOT NULL,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        updated_by      TEXT,
        rev             INTEGER NOT NULL DEFAULT 0
    );
    """,
    # 9: the other settings set on the config page (config.PAGE_SETTINGS).
    """
    CREATE TABLE setting (
        key    TEXT PRIMARY KEY,  -- "section.name", e.g. "cucm.publisher"
        value  TEXT NOT NULL,     -- JSON, as TOML would give it
        set_at TEXT NOT NULL,
        set_by TEXT
    );
    -- The one-time code that opens the setup wizard (cisco-pdm setup-code): only its digest.
    CREATE TABLE setup_code (
        id         INTEGER PRIMARY KEY CHECK (id = 1),  -- one code at a time
        digest     TEXT NOT NULL,                       -- sha256 of the code
        expires_at REAL NOT NULL,                       -- time.time()
        tries_left INTEGER NOT NULL                     -- not used (wrong codes are limited per address)
    );
    """,
    # 10: each admin's last successful login on the config page: the About page shows the one
    # before the current session, as CUCM's "User ... last logged in to this cluster on ...".
    """
    CREATE TABLE last_login (
        userid  TEXT PRIMARY KEY,  -- an admin's CUCM user ID, casefolded
        at      TEXT NOT NULL,     -- ISO, UTC
        address TEXT NOT NULL      -- the client's address, as Cisco PDM saw it
    );
    """,
    # 11: the last login per realm (LOGIN_REALMS): the config page's and the Self Care Portal's
    # are kept apart, as each shows its own ("last logged in" on About, "The last login was on"
    # in the portal's footer), even for one CUCM account that uses both.
    """
    CREATE TABLE last_login_by_realm (
        realm   TEXT NOT NULL,     -- 'admin' (the config page) or 'selfcare' (the Self Care Portal)
        userid  TEXT NOT NULL,     -- a CUCM user ID, casefolded
        at      TEXT NOT NULL,     -- ISO, UTC
        address TEXT NOT NULL,     -- the client's address, as Cisco PDM saw it
        PRIMARY KEY (realm, userid)
    );
    INSERT INTO last_login_by_realm (realm, userid, at, address) SELECT 'admin', userid, at, address FROM last_login;
    DROP TABLE last_login;
    ALTER TABLE last_login_by_realm RENAME TO last_login;
    """,
    # 12: the Self Care Portal was removed. Its setting goes (config.py refuses a setting
    # the config page may not set), with the “Phone Contacts” its users typed (sources of the kind
    # 'contacts', their contacts too, though the cascade would take them) and the counters of their
    # contacts' ids in meta; last_login is again as 10 made it, with the config page's logins only
    # (realm 'admin' of 11). The phones' index is rebuilt (data_version).
    """
    DELETE FROM setting WHERE key = 'web.self_care_portal';
    DELETE FROM contact WHERE source_id IN (SELECT id FROM source WHERE kind = 'contacts');
    DELETE FROM source WHERE kind = 'contacts';
    DELETE FROM meta WHERE key GLOB 'next_phone_contact:*';
    UPDATE meta SET value = value + 1 WHERE key = 'data_version';
    ALTER TABLE last_login RENAME TO last_login_by_realm;
    CREATE TABLE last_login (
        userid  TEXT PRIMARY KEY,  -- an admin's CUCM user ID, casefolded
        at      TEXT NOT NULL,     -- ISO, UTC
        address TEXT NOT NULL      -- the client's address, as Cisco PDM saw it
    );
    INSERT INTO last_login (userid, at, address) SELECT userid, at, address FROM last_login_by_realm WHERE realm = 'admin';
    DROP TABLE last_login_by_realm;
    """,
    # 13: the personal directories of 7 (“Personal Directories”) were removed. Each goes
    # with its sources (a Stalwart book goes in an additional directory now) and their contacts, and its key
    # goes to shared_gone, so that a phone still showing it is told it was deleted. Their keys were "u"
    # and 12 symbols of SHARED_ALPHABET (_OLD_PERSONAL_GLOB: 13 characters, never an additional directory's key, 12, nor
    # a "+" number). Then the table of their users goes, its index with it. The phones' index is rebuilt
    # (data_version).
    f"""
    INSERT OR IGNORE INTO shared_gone (key, gone_at)
        SELECT number, strftime('%Y-%m-%dT%H:%M:%S', 'now') || '+00:00' FROM directory
        WHERE number GLOB '{_OLD_PERSONAL_GLOB}';
    DELETE FROM contact WHERE source_id IN (SELECT id FROM source WHERE number GLOB '{_OLD_PERSONAL_GLOB}');
    DELETE FROM source WHERE number GLOB '{_OLD_PERSONAL_GLOB}';
    DELETE FROM directory_user;
    DELETE FROM directory WHERE number GLOB '{_OLD_PERSONAL_GLOB}';
    DROP TABLE directory_user;
    UPDATE meta SET value = value + 1 WHERE key = 'data_version';
    """,
    # 14: the sources' messages that jobs stored as JSON before this schema become their English
    # sentences, once (see _migrate_message_sentences).
    lambda db: _migrate_message_sentences(db),
    # 15: the line services job (cucm/linejob.py). Its state, one row, created Stopped by
    # "install" on a new database and on the upgrade alike: it writes nothing to CUCM until an admin
    # starts it on System > Directory Sync Jobs. Its write log: every POST of the job and of
    # `directory-sync apply` and `restore`, recorded before it is sent and kept 24 hours. Its holds until the next
    # Start, never pruned. The models it has written, checked and seen back, kept for good. Times are
    # time.time(). What they keep names devices, numbers, models and services (by uuid) only, never a
    # label, a copy name or a service name. Phones see none of it: data_version stays.
    """
    CREATE TABLE line_job (
        id                    INTEGER PRIMARY KEY CHECK (id = 1),  -- one row
        state                 TEXT NOT NULL CHECK (state IN ('started', 'stopped')),
        changed_at            REAL NOT NULL,
        changed_by            TEXT NOT NULL,  -- an admin, "command line (<OS user>)", "Cisco PDM" (a brake), "install"
        reason                TEXT,           -- why a brake, or the check at service start, stopped it
        started_at            REAL,           -- the last Start
        installation          TEXT,           -- the installation the last Start was made on
        heartbeat             REAL,           -- the job loop's last turn
        next_pass_at          REAL,           -- between two passes: when the next one is due
        running_since         REAL,           -- during a pass: when it began
        in_flight_write       INTEGER,        -- the job's write sent and not settled: its line_write row (NULL: none)
        in_flight_op          TEXT,
        in_flight_at          REAL,           -- recorded just before its POST
        in_flight_device      TEXT,
        in_flight_number      TEXT,
        in_flight_service     TEXT,           -- a service's uuid
        in_flight_registered  INTEGER,        -- a phone: 1 when RisPort showed it registered just before, else 0
        in_flight_timestamp   INTEGER,        -- and its RisPort TimeStamp then
        in_flight_run_file    TEXT,           -- the run file that holds its before and sent lists
        in_flight_shutdown    INTEGER NOT NULL DEFAULT 0 CHECK (in_flight_shutdown IN (0, 1)),  -- 1: shutdown
        crash_at              REAL,           -- the write time of the last in-flight record left by a crash
        last_pass             TEXT,           -- JSON: the last pass summary (LinePass)
        error_at              REAL,           -- the last read error or unforeseen exception
        error                 TEXT            -- its first words, cut as the log cuts them
    );
    INSERT INTO line_job (id, state, changed_at, changed_by)
        VALUES (1, 'stopped', CAST(strftime('%s', 'now') AS REAL), 'install');

    CREATE TABLE line_write (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,  -- never used twice: the in-flight record names its row
        actor   TEXT NOT NULL,  -- "job", or "command line (<OS user>)"
        op      TEXT NOT NULL CHECK (op IN ('add', 'update', 'remove', 'phone')),
        device  TEXT,           -- a phone write: the device
        number  TEXT,           -- the number concerned (+E.164)
        service TEXT,           -- the service uuid (an add: once CUCM gave it)
        at      REAL NOT NULL,  -- recorded just before its POST
        outcome TEXT NOT NULL   -- "in flight" until it is settled: "done", "fault", "maybe done"...
    );
    CREATE INDEX line_write_at ON line_write(at);

    CREATE TABLE line_hold (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        kind     TEXT NOT NULL CHECK (kind IN ('fault', 'limit', 'model')),
        reason   TEXT NOT NULL,  -- shown on the page: devices, numbers and 8-character uuids only
        device   TEXT,
        number   TEXT,
        service  TEXT,           -- a service uuid
        model    TEXT,           -- with protocol: the rest of a model waits for its first phone check
        protocol TEXT,
        at       REAL NOT NULL,
        CHECK (device IS NOT NULL OR number IS NOT NULL OR service IS NOT NULL OR model IS NOT NULL)
    );

    CREATE TABLE line_tried (
        model    TEXT NOT NULL,  -- "Cisco 8845"
        protocol TEXT NOT NULL,  -- "SIP", "SCCP"
        device   TEXT NOT NULL,  -- the first phone of it written, checked and seen back
        at       REAL NOT NULL,
        PRIMARY KEY (model, protocol)
    );
    """,
    # 16: System > Directory Sync Jobs as CUCM's Job Scheduler. The job's Activate Selected: who
    # asked a pass now and when, and a pass asked while the job is stopped (run_once_at), which runs once
    # and leaves it stopped. Its run history (the Job Scheduler page's Job Results): one row per pass of
    # the job, per `directory-sync apply` and `restore` run, and per write a restart cut settled as Cisco
    # PDM starts; the last LINE_RUNS_KEPT are kept. Counts, times, a user ID and a run file's name only.
    # Phones see none of it: data_version stays.
    """
    -- The last Activate Selected, and the admin who made it; a pass asked while the job is stopped,
    -- until it ran: when it was asked.
    ALTER TABLE line_job ADD COLUMN activated_at REAL;
    ALTER TABLE line_job ADD COLUMN activated_by TEXT;
    ALTER TABLE line_job ADD COLUMN run_once_at REAL;

    CREATE TABLE line_run (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,  -- the newest has the highest
        kind      TEXT NOT NULL CHECK (kind IN ('pass', 'apply', 'restore', 'settle')),
        at        REAL NOT NULL,   -- when it was launched (time.time())
        result    TEXT NOT NULL CHECK (result IN ('Success', 'Incomplete', 'Stopped', 'Braked', 'Failed')),
        processed INTEGER NOT NULL CHECK (processed >= 0),  -- writes CUCM took
        failed    INTEGER NOT NULL CHECK (failed >= 0),     -- writes not done, or maybe done
        total     INTEGER NOT NULL CHECK (total >= 0),      -- writes attempted, plus items held, plus writes left
        who       TEXT,            -- the admin who asked a pass (Activate Selected); the OS user of a command line
        run_file  TEXT             -- the run file's name (NULL: nothing written)
    );
    """,
    # 17: System > Directory Sync Jobs lists each run as a job, with its own page:
    # the run's end, its Job End Time (NULL for the rows stored before: not known).
    """
    -- When the run ended (time.time()).
    ALTER TABLE line_run ADD COLUMN ended REAL;
    """,
    # 18: a run's Submit Date Time as CUCM's: when it was submitted (queued), not when it
    # ran: a pass of the job by itself when it was scheduled (the end of the pass before, or the last
    # Start), a pass asked by Activate Selected when it was asked, a command-line run when the command
    # started, a write settled as Cisco PDM starts when Cisco PDM started. NULL for the rows stored
    # before: the pages show their launch.
    """
    -- When the run was submitted (time.time()).
    ALTER TABLE line_run ADD COLUMN submitted REAL;
    """,
    # 19: the Login Domain setting was removed: administrators type their full CUCM user ID,
    # as on Cisco Unified CM Administration (a single domain was wrong for users of several domains). Its
    # value goes (config.py refuses a setting the config page may not set).
    """
    DELETE FROM setting WHERE key = 'web.login_domain';
    """,
]
SORTS = ("name", "number")  # a directory's entries: by name (the default) or by number
# Sources Cisco PDM computes from CUCM (steps 11-12), as opposed to those an admin fills.
GENERATED_KINDS = ("cucm_lines", "cucm_users")
# A Stalwart address book shared with Cisco PDM (stalwart/), read by the "stalwart" jobs.
STALWART_KIND = "stalwart"
# The sources a job fills (sync_contacts only): an admin never gives them entries.
SYNCED_KINDS = (*GENERATED_KINDS, STALWART_KIND)

# An additional directory's key: 12 lower-case letters and digits, without the look-alikes
# 0/o and 1/l (it is copied into CUCM by hand), and with at least one letter, so
# that it can never be read as a number. 32^12 keys: not guessable.
SHARED_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"
SHARED_KEY_LENGTH = 12
SHARED_RE = re.compile(r"(?=[a-z2-9]*[a-z])[a-km-np-z2-9]{12}")
SHARED_LABEL_MAX = 32  # the phone shows the label as a title (32 characters at most)
MAX_SHARED = 50  # a sanity limit: each additional directory is also a CUCM IP Phone Service to keep
SETUP_CODE_SECONDS = 3600  # a setup code (cisco-pdm setup-code) works this long


def is_shared(key: str) -> bool:
    """True for an additional directory's key ("k7m2q9x4tz3b"), False for a number."""
    return bool(SHARED_RE.fullmatch(key))


def random_shared_key() -> str:
    while True:
        key = "".join(secrets.choice(SHARED_ALPHABET) for _ in range(SHARED_KEY_LENGTH))
        if is_shared(key):  # at least one letter
            return key


new_shared_key = random_shared_key  # tests replace it with predictable keys


def _free_shared_key(db: sqlite3.Connection) -> str:
    """A key no directory has and no deleted directory had."""
    while True:
        key = new_shared_key()
        if not is_shared(key):
            raise StoreError(f"not an additional directory key: {key!r}")
        taken = db.execute(
            "SELECT 1 FROM directory WHERE number = ? UNION ALL SELECT 1 FROM shared_gone WHERE key = ?", (key, key)
        ).fetchone()
        if taken is None:
            return key


OLD_SHARED_RE = re.compile(r"s[1-9][0-9]{0,5}")  # the keys before schema 4: s1, s2...


def _migrate_random_keys(db: sqlite3.Connection) -> None:
    """Schema 4: additional directories get random keys instead of s1, s2... Their old
    keys go to shared_gone, as do the old keys of deleted ones (below the old
    counter), so that a phone still using one is told the directory is gone."""
    db.execute("CREATE TABLE shared_gone (key TEXT PRIMARY KEY, gone_at TEXT NOT NULL)")
    now = _now()
    old = [r for r in db.execute("SELECT number, label, updated_at FROM directory").fetchall() if OLD_SHARED_RE.fullmatch(r[0])]
    for number, label, updated_at in old:
        key = _free_shared_key(db)
        db.execute("INSERT INTO directory (number, label, updated_at) VALUES (?, ?, ?)", (key, label, updated_at))
        db.execute("UPDATE source SET number = ? WHERE number = ?", (key, number))
        db.execute("DELETE FROM directory WHERE number = ?", (number,))
    row = db.execute("SELECT value FROM meta WHERE key = 'next_shared'").fetchone()
    for n in range(1, row[0] if row else 1):
        db.execute("INSERT OR IGNORE INTO shared_gone (key, gone_at) VALUES (?, ?)", (f"s{n}", now))
    db.execute("DELETE FROM meta WHERE key = 'next_shared'")


# How a source's message stored as JSON starts (migration 14).
_OLD_MESSAGE_START = '{"m":'


def _old_message_sentence(stored: str) -> str | None:
    """The English sentence of a message a job stored before schema 14: JSON, {"m": its English
    template, "a": its values} (a list value: its words joined with ", "), for the pages to
    translate it. None when it is not one, or when decoding it raises one of the errors caught
    below (it then stays as it is). Anything else (JSON nested too deep, a sentence SQLite cannot
    store) fails the upgrade, which then changes nothing: the old writers never stored such a
    message. Part of migration 14, so history like the migrations themselves: never edit it."""
    if not stored.startswith(_OLD_MESSAGE_START):
        return None
    try:
        data = json.loads(stored)
        template, args = data["m"], data.get("a") or {}
        if not isinstance(template, str) or not isinstance(args, Mapping):
            return None
        values = {k: ", ".join(str(w) for w in v) if isinstance(v, list) else v for k, v in args.items()}
        return template.format(**values)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None


def _migrate_message_sentences(db: sqlite3.Connection) -> None:
    """Schema 14: the messages (a source's “Note”) that jobs stored as JSON before schema 14
    (_old_message_sentence) are rewritten into their English sentences, once, instead of on
    every read; a message _old_message_sentence gives None for stays as it is, as do the
    sentences stored since. Phones do not show these messages: data_version stays."""
    rows = db.execute("SELECT id, message FROM source WHERE substr(message, 1, ?) = ?",
                      (len(_OLD_MESSAGE_START), _OLD_MESSAGE_START)).fetchall()
    for source_id, stored in rows:
        sentence = _old_message_sentence(stored)
        if sentence is not None and sentence != stored:
            db.execute("UPDATE source SET message = ? WHERE id = ?", (sentence, source_id))


def shared_label_problem(label: str, others: Iterable[str | None]) -> str | None:
    """Why an additional directory cannot have this label (checked as clean_text gives
    it): "empty", "long" or "taken" (the same as another additional directory's,
    ignoring case and accents); None if it can."""
    label = clean_text(label)
    if not label:
        return "empty"
    if len(label) > SHARED_LABEL_MAX:
        return "long"
    if any(fold(label) == fold(other or "") for other in others):
        return "taken"
    return None


def shared_order(key: str, label: str | None) -> tuple[str, str]:
    """The order of the additional directories, the same everywhere: on the phones, on the config page, in the CLI."""
    return fold(label or ""), key


@dataclass(frozen=True)
class DirectoryRow:
    number: str
    label: str | None
    sources: int
    contacts: int


@dataclass(frozen=True)
class StalwartServerRow:
    config: StalwartConfig
    created_at: str
    updated_at: str
    updated_by: str | None
    rev: int
    password_set_at: str | None  # when its app password was set (None: never)
    password_set_by: str | None


@dataclass(frozen=True)
class SourceRow:
    id: int
    number: str
    kind: str
    label: str
    owner: str | None
    settings: dict[str, Any]
    created_at: str
    synced_at: str | None
    status: str
    message: str | None
    contacts: int


# ----- The line services job's records (migration 15; cucm/linejob.py) -----

LINE_STARTED, LINE_STOPPED = "started", "stopped"  # line_job.state
LINE_BY_INSTALL = "install"  # who stopped the job: migration 15, and the installation check at service start
LINE_BY_PDM = "Cisco PDM"  # who stopped the job: a brake
LINE_OPS = ("add", "update", "remove", "phone")  # line_write.op: lineapply's ADD, UPDATE, REMOVE, PHONE_WRITE
# What each write must name in the write log: what the rules that read it count it by.
_LINE_OP_SUBJECT = {"add": "number", "update": "service", "remove": "service", "phone": "device"}
LINE_IN_FLIGHT = "in flight"  # a write's outcome in the write log until it is settled (lineapply.IN_FLIGHT)
# line_hold.kind, the job's holds until the next Start: a SOAP fault, a phone written N times in 24 hours
# (phones.line_writes_per_day), the rest of a model whose first phone waits for an admin's check.
LINE_HOLD_FAULT, LINE_HOLD_LIMIT, LINE_HOLD_MODEL = "fault", "limit", "model"
LINE_HOLD_KINDS = (LINE_HOLD_FAULT, LINE_HOLD_LIMIT, LINE_HOLD_MODEL)
LINE_WRITES_KEPT_SECONDS = 86400  # the write log's rows go after 24 hours: no rule looks further back
LINE_HELD_MAX = 20  # the held items a pass summary keeps (the page lists 20 at most)
_LINE_COUNTS = ("added", "updated", "removed", "written", "held", "waiting", "not_done", "maybe_done", "left")
# line_run (migrations 16 to 18): what ran, when it was submitted and ended, and how it ended, in CUCM's Job
# Result Status words.
LINE_RUN_KINDS = ("pass", "apply", "restore", "settle")  # a pass of the job, a command-line run, a write cut settled
LINE_RUN_RESULTS = ("Success", "Incomplete", "Stopped", "Braked", "Failed")
LINE_RUNS_KEPT = 20  # System > Directory Sync Jobs lists them all, each a job


@dataclass(frozen=True)
class LineInFlight:
    """The job's write sent and not settled yet (3.18): stored with its write-log row just before
    the POST, cleared once that write is settled. After a restart of Cisco PDM the job settles it
    from the run file's before and sent lists as the service starts, whatever its state (else its
    first pass once started). `shutdown`: a clean shutdown marked it
    ("shutdown during a write"); a record left unmarked is a crash's."""

    write: int  # its line_write row
    op: str  # LINE_OPS
    at: float  # recorded just before the POST (time.time())
    device: str | None = None
    number: str | None = None
    service: str | None = None  # a service's uuid
    registered: bool | None = None  # a phone: whether RisPort showed it registered just before
    timestamp: int | None = None  # and its RisPort TimeStamp then
    run_file: str | None = None  # the run file that holds its before and sent lists
    shutdown: bool = False


@dataclass(frozen=True)
class LineWrite:
    """One row of the write log: one POST of the job, or of `directory-sync apply` or `restore`."""

    id: int
    actor: str  # "job", or "command line (<OS user>)"
    op: str  # LINE_OPS
    at: float  # recorded just before its POST (time.time())
    outcome: str  # LINE_IN_FLIGHT until it is settled
    device: str | None = None
    number: str | None = None
    service: str | None = None  # a service's uuid


@dataclass(frozen=True)
class LineHold:
    """Something the job holds: a line_hold row (LINE_HOLD_KINDS, until the next Start), or one of
    the held items a pass summary keeps (any of the job's kinds). Its reason is shown on the page:
    it names devices, numbers, models and services (8-character uuids) only, never a label, a
    copy name or a service name. As lineapply.Hold, the device, else the model, else the number,
    else the service says what it keeps out."""

    kind: str
    reason: str
    at: float  # since when (time.time())
    device: str | None = None
    number: str | None = None
    service: str | None = None  # a service's uuid
    model: str | None = None
    protocol: str | None = None


@dataclass(frozen=True)
class LineTried:
    """A model and protocol Cisco PDM has written, checked and seen back (3.6): its first phone and when."""

    model: str
    protocol: str
    device: str
    at: float


@dataclass(frozen=True)
class LinePass:
    """The last pass summary (3.17 step 5), as the page, `cisco-pdm check` and /health show it:
    counts, times, held items and the run file's name, never a label, a copy name or a service
    name. `items` are its first held items other than line_hold's, in the page's order (the
    removals waiting, then that pass's holds, then CUCM's): at most LINE_HELD_MAX are kept, while
    `held` and `kinds` count them all."""

    at: float  # when it began (time.time())
    seconds: float  # how long it took
    added: int = 0  # services added
    updated: int = 0  # services updated
    removed: int = 0  # services removed
    written: int = 0  # phones written
    held: int = 0  # held items, of every kind
    waiting: int = 0  # removals waiting for their 3rd pass
    not_done: int = 0
    maybe_done: int = 0
    left: int = 0  # writes left for the next pass
    kinds: Mapping[str, int] = field(default_factory=dict)  # held items by kind (the page's count line)
    items: tuple[LineHold, ...] = ()
    run_file: str | None = None  # the run file's name (None: the pass wrote nothing)


@dataclass(frozen=True)
class LineJob:
    """The line services job's state, as line_job keeps it (3.19)."""

    state: str  # LINE_STARTED or LINE_STOPPED
    changed_at: float  # time.time()
    changed_by: str  # an admin's user ID, "command line (<OS user>)", LINE_BY_PDM (a brake), LINE_BY_INSTALL
    reason: str | None  # why a brake, or the installation check at service start, stopped it
    started_at: float | None  # the last Start
    installation: str | None  # the installation the last Start was made on
    heartbeat: float | None  # the job loop's last turn
    next_pass_at: float | None  # between two passes: when the next one is due
    running_since: float | None  # during a pass: when it began
    in_flight: LineInFlight | None  # the job's write sent and not settled yet
    crash_at: float | None  # the write time of the last in-flight record left by a crash
    last_pass: LinePass | None  # None: no pass yet, or its summary does not read
    error_at: float | None  # the last read error or unforeseen exception
    error: str | None  # its first words, cut as the log cuts them
    activated_at: float | None = None  # the last Activate Selected (a pass asked now)
    activated_by: str | None = None  # and the admin who made it
    run_once_at: float | None = None  # a pass asked while stopped, until it ran: when it was asked

    @property
    def started(self) -> bool:
        return self.state == LINE_STARTED

    @property
    def braked(self) -> bool:
        """Stopped by a brake (the warning on every admin page): not by an admin, a command or the install."""
        return self.state == LINE_STOPPED and self.changed_by == LINE_BY_PDM and self.reason is not None

    @property
    def last_user(self) -> tuple[float, str]:
        """Who last started, stopped or activated the job, and when. Not a Last User on System >
        Directory Sync Jobs: the run not executed yet has none until it ran."""
        if self.activated_at is not None and self.activated_by and self.activated_at > self.changed_at:
            return self.activated_at, self.activated_by
        return self.changed_at, self.changed_by


@dataclass(frozen=True)
class LineRun:
    """One run of the history (migration 16): a pass of the job, a `directory-sync apply` or `restore`
    run, or a write a restart cut, settled as Cisco PDM starts. Counts, times, a user ID and the
    run file's name: never a label, a copy name or a service name."""

    id: int
    kind: str  # LINE_RUN_KINDS
    at: float  # when it was launched (time.time())
    result: str  # LINE_RUN_RESULTS
    processed: int  # writes CUCM took
    failed: int  # writes not done, or maybe done
    total: int  # writes attempted, plus items held, plus writes left
    who: str | None = None  # the admin who asked a pass now; the OS user of a command-line run
    run_file: str | None = None  # the run file's name (None: nothing written)
    ended: float | None = None  # when it ended (migration 17; None: a row stored before)
    submitted: float | None = None  # when it was submitted, queued (migration 18; None: a row stored before)


class StoreError(Exception):
    pass


class ServerChanged(StoreError):
    """Someone saved the Stalwart server since the form was shown (its revision moved on)."""

    def __init__(self, by: str | None) -> None:
        super().__init__(f"the Stalwart server was changed meanwhile (by {by or 'someone'})")
        self.by = by


class SourceChanged(StoreError):
    """Someone saved the source since the form was shown (its revision moved on)."""

    def __init__(self, by: str | None) -> None:
        super().__init__(f"the source was changed meanwhile (by {by or 'someone'})")
        self.by = by


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise StoreError(f"cannot create the database folder {self.path.parent}: {exc.strerror}") from None
        try:
            self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        except sqlite3.Error as exc:
            raise StoreError(f"cannot open the database {path}: {exc}") from None
        self._lock = threading.Lock()
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA busy_timeout = 5000")
            if str(path) != ":memory:":
                self._enable_wal()
                self._protect()
            self._migrate()
        except BaseException:
            self._db.close()
            raise

    def _enable_wal(self) -> None:
        """Switch to WAL. Two processes opening a new database at once may find it
        locked for a moment (the busy timeout does not cover this pragma): retry."""
        for attempt in range(20):
            try:
                self._db.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == 19:
                    raise StoreError(f"cannot open the database {self.path}: {exc}") from None
                time.sleep(0.1)

    def _protect(self) -> None:
        """The database holds passwords (the secret table): readable by its owner only, as
        its -wal and -shm files (SQLite creates those with the database's permissions)."""
        for suffix in ("", "-wal", "-shm"):
            path = self.path.with_name(self.path.name + suffix)
            with contextlib.suppress(OSError):  # not ours (another user's), or gone: left as it is
                if path.exists() and (path.stat().st_mode & 0o077):
                    os.chmod(path, 0o600)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _migrate(self) -> None:
        """Bring the schema up to date, in one transaction that another process cannot interleave."""
        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                version = self._db.execute("PRAGMA user_version").fetchone()[0]
                if version > len(MIGRATIONS):
                    raise StoreError(f"{self.path} was created by a newer version of Cisco PDM")
                for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
                    if callable(script):  # a migration that needs Python (e.g. random keys)
                        script(self._db)
                    else:
                        for statement in _statements(script):
                            self._db.execute(statement)
                    self._db.execute(f"PRAGMA user_version = {number}")
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    @contextmanager
    def _write(self, bump: bool = True) -> Iterator[sqlite3.Connection]:
        """A write transaction that also bumps data_version (the phone index is rebuilt),
        unless `bump` is False (nothing phones see changes)."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                if bump:
                    self._db.execute("UPDATE meta SET value = value + 1 WHERE key = 'data_version'")
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def _read(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def data_version(self) -> int:
        return self._read("SELECT value FROM meta WHERE key = 'data_version'")[0][0]

    # ----- directories --------------------------------------------------

    @staticmethod
    def _check_key(db: sqlite3.Connection, key: str) -> None:
        """An additional directory's key must name an existing directory: writing to one that add_shared()
        did not create would make one by mistake."""
        if is_shared(key) and db.execute("SELECT 1 FROM directory WHERE number = ?", (key,)).fetchone() is None:
            raise StoreError(f"no additional directory {key}")
        if not (is_shared(key) or key.startswith("+")):
            raise StoreError(f"not a directory: {key!r}")

    def ensure_directory(self, number: str) -> None:
        with self._write() as db:
            self._check_key(db, number)
            db.execute(
                "INSERT INTO directory (number, label, updated_at) VALUES (?, NULL, ?) ON CONFLICT(number) DO NOTHING",
                (number, _now()),
            )

    def set_label(self, number: str, label: str | None, sort: str | None = None) -> None:
        """Set a directory's name (and, with `sort`, the sort of its entries, in the same
        transaction: both are saved, or neither). Every name is kept as clean_text gives it, a
        line directory's too: no control character (a line service's name and its phones' copies
        are the directory's name, and the line services' writes refuse one)."""
        if sort is not None and sort not in SORTS:
            raise StoreError(f"unknown sort {sort!r}")
        label = clean_text(label or "")
        with self._write() as db:
            self._check_key(db, number)
            if is_shared(number):
                others = [
                    r["label"]
                    for r in db.execute("SELECT number, label FROM directory WHERE number != ?", (number,))
                    if is_shared(r["number"])
                ]
                problem = shared_label_problem(label, others)
                if problem:
                    raise StoreError(f"cannot name additional directory {number} {label!r}: {_LABEL_PROBLEMS[problem]}")
            db.execute(
                "INSERT INTO directory (number, label, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(number) DO UPDATE SET label = excluded.label, updated_at = excluded.updated_at",
                (number, label or None, _now()),
            )
            if sort is not None:
                row = db.execute("SELECT settings FROM directory WHERE number = ?", (number,)).fetchone()
                settings = {**_settings(row[0]), "v": 1, "sort": sort}
                db.execute("UPDATE directory SET settings = ? WHERE number = ?", (json.dumps(settings), number))

    # ----- additional directories ---------------------------------------

    def add_shared(self, label: str) -> str:
        """Create an additional directory; returns its new random key ("k7m2q9x4tz3b")."""
        label = clean_text(label)
        with self._write() as db:
            shared = [r for r in db.execute("SELECT number, label FROM directory") if is_shared(r["number"])]
            if len(shared) >= MAX_SHARED:
                raise StoreError(f"there are already {MAX_SHARED} additional directories (Cisco PDM's limit)")
            problem = shared_label_problem(label, [r["label"] for r in shared])
            if problem:
                raise StoreError(f"cannot create additional directory {label!r}: {_LABEL_PROBLEMS[problem]}")
            key = _free_shared_key(db)
            db.execute("INSERT INTO directory (number, label, updated_at) VALUES (?, ?, ?)", (key, label, _now()))
            return key

    def shared_directories(self) -> list[DirectoryRow]:
        """The additional directories with their counts, in menu order (by name)."""
        rows = [r for r in self.directories() if is_shared(r.number)]
        return sorted(rows, key=lambda r: shared_order(r.number, r.label))

    def shared_labels(self) -> list[tuple[str, str]]:
        """(key, label) of the additional directories, in menu order: a light query, for menus."""
        rows = [(r["number"], r["label"] or r["number"]) for r in self._read("SELECT number, label FROM directory")]
        return sorted((row for row in rows if is_shared(row[0])), key=lambda row: shared_order(*row))

    def remove_shared(self, key: str) -> bool:
        """Delete an additional directory with its sources and contacts. Its key is kept in
        shared_gone: never used again, and phones are told the directory is gone."""
        if not is_shared(key):
            raise StoreError(f"{key} is not an additional directory")
        with self._write() as db:
            if db.execute("DELETE FROM directory WHERE number = ?", (key,)).rowcount == 0:
                return False
            db.execute("INSERT OR IGNORE INTO shared_gone (key, gone_at) VALUES (?, ?)", (key, _now()))
            return True

    def remove_directory(self, number: str) -> bool:
        """Delete a line directory (a +E.164 number) with its sources and contacts.
        The caller checks that no line carries the number any more."""
        if is_shared(number) or not number.startswith("+"):
            raise StoreError(f"{number} is not a line directory")
        with self._write() as db:
            return db.execute("DELETE FROM directory WHERE number = ?", (number,)).rowcount > 0

    def directories(self) -> list[DirectoryRow]:
        rows = self._read(
            """
            SELECT d.number, d.label,
                   (SELECT COUNT(*) FROM source s WHERE s.number = d.number) AS sources,
                   (SELECT COUNT(*) FROM contact c JOIN source s ON s.id = c.source_id
                     WHERE s.number = d.number) AS contacts
            FROM directory d ORDER BY d.number
            """
        )
        return [DirectoryRow(r["number"], r["label"], r["sources"], r["contacts"]) for r in rows]

    def directory_sort(self, number: str) -> str:
        """How a directory's entries are sorted: "name" (the default) or "number"."""
        rows = self._read("SELECT settings FROM directory WHERE number = ?", (number,))
        return _directory_sort(rows[0]["settings"]) if rows else "name"

    def set_sort(self, number: str, sort: str) -> None:
        """Sort a directory's entries by "name" or by "number" (creates the directory if needed)."""
        if sort not in SORTS:
            raise StoreError(f"unknown sort {sort!r}")
        with self._write() as db:
            self._check_key(db, number)
            row = db.execute("SELECT settings FROM directory WHERE number = ?", (number,)).fetchone()
            settings = _settings(row[0]) if row else {}
            settings.update({"v": 1, "sort": sort})
            db.execute(
                "INSERT INTO directory (number, label, updated_at, settings) VALUES (?, NULL, ?, ?) "
                "ON CONFLICT(number) DO UPDATE SET settings = excluded.settings, updated_at = excluded.updated_at",
                (number, _now(), json.dumps(settings)),
            )

    def labels(self) -> dict[str, str | None]:
        return {r["number"]: r["label"] for r in self._read("SELECT number, label FROM directory")}

    # ----- sources ------------------------------------------------------

    def add_source(
        self,
        number: str,
        kind: str,
        label: str,
        owner: str | None = None,
        settings: dict[str, Any] | None = None,
        contacts: Iterable[Contact] | None = None,
        message: str | None = None,
    ) -> int:
        """Create a source (and its directory if needed); with `contacts`, store them in the
        same transaction. A generated (or Stalwart) source starts empty: sync_contacts fills it."""
        if kind in SYNCED_KINDS and contacts is not None:
            raise StoreError(f"a {kind} source is filled by sync_contacts, not given contacts")
        with self._write() as db:
            self._check_key(db, number)
            now = _now()
            db.execute(
                "INSERT INTO directory (number, label, updated_at) VALUES (?, NULL, ?) ON CONFLICT(number) DO NOTHING",
                (number, now),
            )
            position = db.execute(  # last in the directory's order
                "SELECT COALESCE(MAX(position), 0) + 1 FROM source WHERE number = ?", (number,)
            ).fetchone()[0]
            cur = db.execute(
                "INSERT INTO source (number, kind, label, owner, settings, created_at, position) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (number, kind, label, owner, json.dumps(settings or {}), now, position),
            )
            source_id = int(cur.lastrowid)
            if contacts is not None:
                _insert_contacts(db, source_id, contacts, "ok", message)
            return source_id

    def sources(self, number: str | None = None) -> list[SourceRow]:
        sql = """
            SELECT s.*, (SELECT COUNT(*) FROM contact c WHERE c.source_id = s.id) AS contacts
            FROM source s {where} ORDER BY s.number, s.position, s.id
        """
        rows = self._read(sql.format(where="WHERE s.number = ?"), (number,)) if number else self._read(
            sql.format(where="")
        )
        return [_source_row(r) for r in rows]

    def source_kinds(self) -> frozenset[str]:
        """The kinds of the sources that exist (e.g. whether any is generated from CUCM)."""
        return frozenset(r["kind"] for r in self._read("SELECT DISTINCT kind FROM source"))

    def source(self, source_id: int) -> SourceRow | None:
        rows = self._read(
            "SELECT s.*, (SELECT COUNT(*) FROM contact c WHERE c.source_id = s.id) AS contacts "
            "FROM source s WHERE s.id = ?",
            (source_id,),
        )
        return _source_row(rows[0]) if rows else None

    def move_source(self, source_id: int, up: bool) -> bool | None:
        """Swap a source with the one before it (up) or after it in its directory's order.
        False when it is already first (or last); None when it is gone."""
        with self._write() as db:
            row = db.execute("SELECT number, position FROM source WHERE id = ?", (source_id,)).fetchone()
            if row is None:
                return None
            number, position = row[0], row[1]
            other = db.execute(
                "SELECT id, position FROM source WHERE number = ? AND id != ? AND "
                + ("(position < ? OR (position = ? AND id < ?)) ORDER BY position DESC, id DESC"
                   if up else "(position > ? OR (position = ? AND id > ?)) ORDER BY position, id")
                + " LIMIT 1",
                (number, source_id, position, position, source_id),
            ).fetchone()
            if other is None:
                return False
            if other[1] == position:  # equal positions (never written by Cisco PDM): make them distinct
                position = other[1] + (1 if up else -1)
            db.execute("UPDATE source SET position = ? WHERE id = ?", (other[1], source_id))
            db.execute("UPDATE source SET position = ? WHERE id = ?", (position, other[0]))
            return True

    def remove_source(self, source_id: int) -> bool:
        with self._write() as db:
            return db.execute("DELETE FROM source WHERE id = ?", (source_id,)).rowcount > 0

    def replace_contacts(
        self,
        source_id: int,
        contacts: Iterable[Contact],
        *,
        status: str = "ok",
        message: str | None = None,
        by: str | None = None,
        settings: dict[str, Any] | None = None,
    ) -> int:
        """Replace all contacts of a source in one transaction. Returns how many were stored.
        `by`: who replaced them, shown as the source's last editor. `settings`: the
        source's new settings (e.g. the name of the file imported), if they change."""
        with self._write() as db:
            row = db.execute("SELECT kind FROM source WHERE id = ?", (source_id,)).fetchone()
            if row is None:
                raise StoreError(f"no source with id {source_id}")
            if row[0] in SYNCED_KINDS:
                raise StoreError(f"source {source_id} is filled by a job: its entries come from sync_contacts")
            db.execute("DELETE FROM contact WHERE source_id = ?", (source_id,))
            if by is not None:
                db.execute("UPDATE source SET owner = ? WHERE id = ?", (by, source_id))
            if settings is not None:
                db.execute("UPDATE source SET settings = ? WHERE id = ?", (json.dumps(settings), source_id))
            return _insert_contacts(db, source_id, contacts, status, message)

    def rename_source(self, source_id: int, label: str, by: str | None = None, revision: int | None = None) -> None:
        """Change a source's name; `by` becomes its last editor. With `revision` (see
        update_source), only if nobody saved it since, and the revision moves on."""
        with self._write() as db:
            row = db.execute("SELECT settings, owner FROM source WHERE id = ?", (source_id,)).fetchone()
            if row is None:
                raise StoreError(f"no source with id {source_id}")
            if revision is not None:
                settings = json.loads(row[0] or "{}")
                current = settings.get("rev", 0)
                if not isinstance(current, int) or current != revision:
                    raise SourceChanged(row[1])
                db.execute("UPDATE source SET settings = ? WHERE id = ?",
                           (json.dumps({**settings, "rev": revision + 1}), source_id))
            db.execute("UPDATE source SET label = ?, owner = COALESCE(?, owner) WHERE id = ?", (label, by, source_id))

    def update_source(
        self,
        source_id: int,
        *,
        settings: dict[str, Any],
        contacts: Iterable[Contact] | None,
        revision: int,
        label: str | None = None,
        by: str | None = None,
        message: str | None = None,
    ) -> int:
        """Replace a source's settings and entries (and its name), in one transaction, if
        nobody saved it since `revision`: its settings' "rev" when the form was shown (0
        when it has none). Returns the new revision. Raises SourceChanged if someone did,
        StoreError if the source is gone. `contacts` None keeps the entries (a generated
        source: sync_contacts computes them)."""
        with self._write() as db:
            row = db.execute("SELECT settings, owner, kind FROM source WHERE id = ?", (source_id,)).fetchone()
            if row is None:
                raise StoreError(f"no source with id {source_id}")
            if contacts is not None and row[2] in SYNCED_KINDS:
                raise StoreError(f"source {source_id} is filled by a job: its entries come from sync_contacts")
            current = json.loads(row[0] or "{}").get("rev", 0)
            if not isinstance(current, int) or current != revision:
                raise SourceChanged(row[1])
            stored = {**settings, "rev": revision + 1}
            db.execute(
                "UPDATE source SET settings = ?, label = COALESCE(?, label), owner = COALESCE(?, owner) WHERE id = ?",
                (json.dumps(stored), label, by, source_id),
            )
            if contacts is not None:
                db.execute("DELETE FROM contact WHERE source_id = ?", (source_id,))
                _insert_contacts(db, source_id, contacts, "ok", message)
            return revision + 1

    def sync_contacts(
        self, source_id: int, contacts: Sequence[Contact] | None, *, status: str = "ok", message: str | None = None,
        built_from: Mapping[str, Any] | None = None,
    ) -> bool | None:
        """Store what a generated (or Stalwart) source gives now. When the entries are the same as the
        stored ones, only its status and time change and the phone index is not rebuilt
        (every 10 minutes, nothing changes most of the time). `contacts` None keeps the
        entries (they cannot be computed now) and records `status` and `message`.
        `built_from`: the settings the result was computed from; if an admin saved others
        since, nothing is written (whoever saved them computes them).
        Returns whether the entries changed; None when the source is gone."""
        with self._write(bump=False) as db:
            row = db.execute("SELECT kind, settings FROM source WHERE id = ?", (source_id,)).fetchone()
            if row is None:
                return None
            if row[0] not in SYNCED_KINDS:
                raise StoreError(f"source {source_id} is not filled by a job")
            if built_from is not None and json.loads(row[1] or "{}") != dict(built_from):
                return False
            if contacts is None:  # keep the entries and the time of the last good computation
                db.execute("UPDATE source SET status = ?, message = ? WHERE id = ?", (status, message, source_id))
                return False
            contacts = list(contacts)
            stored = [
                Contact(r[0], r[1], bool(r[2]), r[3])
                for r in db.execute("SELECT name, number, e164, kind FROM contact WHERE source_id = ? ORDER BY rowid",
                                    (source_id,))
            ]
            if contacts == stored:
                db.execute("UPDATE source SET synced_at = ?, status = ?, message = ? WHERE id = ?",
                           (_now(), status, message, source_id))
                return False
            db.execute("DELETE FROM contact WHERE source_id = ?", (source_id,))
            _insert_contacts(db, source_id, contacts, status, message)
            # A real change: the phone index is rebuilt.
            db.execute("UPDATE meta SET value = value + 1 WHERE key = 'data_version'")
            return True

    # ----- the configuration set on the config page ---------------------

    def new_setup_code(self, seconds: float = SETUP_CODE_SECONDS) -> str:
        """A new one-time code for the setup wizard (the previous one stops working). Only its
        digest is kept. Returns the code, to print once (cisco-pdm setup-code)."""
        code = "-".join("".join(secrets.choice(SHARED_ALPHABET) for _ in range(4)) for _ in range(4))
        with self._write(bump=False) as db:
            db.execute("DELETE FROM setup_code")
            db.execute("INSERT INTO setup_code (id, digest, expires_at, tries_left) VALUES (1, ?, ?, 0)",
                       (_code_digest(code), time.time() + seconds))
        return code

    def check_setup_code(self, typed: str) -> bool:
        """Is this the setup wizard's code, still valid? A wrong code changes nothing: it
        must never end the code (anyone could then end an admin's wizard by typing wrong
        ones). Guessing is limited per client address by the wizard (web/setup.py), and a
        code has 80 bits. An expired one is deleted. The code stays valid until
        use_setup_code() (the wizard's end), a new code, or its expiry."""
        with self._write(bump=False) as db:
            row = db.execute("SELECT digest, expires_at FROM setup_code WHERE id = 1").fetchone()
            if row is None:
                return False
            if row[1] < time.time():
                db.execute("DELETE FROM setup_code")
                return False
            return secrets.compare_digest(row[0], _code_digest(typed))

    def setup_code_valid(self) -> bool:
        """Is there a setup code that can still be used (without trying one)?"""
        rows = self._read("SELECT expires_at FROM setup_code WHERE id = 1")
        return bool(rows) and rows[0]["expires_at"] >= time.time()

    def use_setup_code(self) -> None:
        """The wizard is done: its code stops working."""
        with self._write(bump=False) as db:
            db.execute("DELETE FROM setup_code")

    def settings(self) -> dict[str, Any]:
        """The settings set on the config page: {"section.name": value}."""
        out = {}
        for r in self._read("SELECT key, value FROM setting"):
            try:
                out[r["key"]] = json.loads(r["value"])
            except ValueError:
                raise StoreError(f"setting {r['key']} is not readable: set it again on the config page") from None
        return out

    def setting_info(self) -> dict[str, tuple[str, str | None]]:
        """When and by whom each setting was set on the config page."""
        return {r["key"]: (r["set_at"], r["set_by"]) for r in self._read("SELECT key, set_at, set_by FROM setting")}

    def set_settings(self, values: Mapping[str, Any], by: str | None = None,
                     secrets: Mapping[str, str] | None = None) -> None:
        """Set settings (None: unset, back to the default) and secrets,
        all in one transaction. The caller has validated them (config.parse)."""
        now = _now()
        with self._write(bump=False) as db:
            for key, value in values.items():
                if value is None:
                    db.execute("DELETE FROM setting WHERE key = ?", (key,))
                else:
                    db.execute(
                        "INSERT INTO setting (key, value, set_at, set_by) VALUES (?, ?, ?, ?) ON CONFLICT (key) "
                        "DO UPDATE SET value = excluded.value, set_at = excluded.set_at, set_by = excluded.set_by",
                        (key, json.dumps(value), now, by),
                    )
            for name, secret in (secrets or {}).items():
                if not secret:
                    raise StoreError(f"secret {name} cannot be empty")
                db.execute(
                    "INSERT INTO secret (name, value, set_at, set_by) VALUES (?, ?, ?, ?) ON CONFLICT (name) DO UPDATE "
                    "SET value = excluded.value, set_at = excluded.set_at, set_by = excluded.set_by",
                    (name, secret, now, by),
                )

    def secret(self, name: str) -> str | None:
        """A secret's value (None when it was never set). Never log or show it."""
        rows = self._read("SELECT value FROM secret WHERE name = ?", (name,))
        return rows[0]["value"] if rows else None

    def secret_info(self, name: str) -> tuple[str, str | None] | None:
        """When and by whom a secret was set, without its value."""
        rows = self._read("SELECT set_at, set_by FROM secret WHERE name = ?", (name,))
        return (rows[0]["set_at"], rows[0]["set_by"]) if rows else None

    def set_secret(self, name: str, value: str, by: str | None = None) -> None:
        if not value:
            raise StoreError(f"secret {name} cannot be empty")
        with self._write(bump=False) as db:
            db.execute(
                "INSERT INTO secret (name, value, set_at, set_by) VALUES (?, ?, ?, ?) ON CONFLICT (name) DO UPDATE "
                "SET value = excluded.value, set_at = excluded.set_at, set_by = excluded.set_by",
                (name, value, _now(), by),
            )

    def stalwart_servers(self) -> list[StalwartServerRow]:
        """The Stalwart servers set on the config page, by name."""
        rows = self._read(
            "SELECT s.*, t.set_at AS password_at, t.set_by AS password_by FROM stalwart_server s "
            "LEFT JOIN secret t ON t.name = 'stalwart_' || REPLACE(s.name, '-', '_') ORDER BY s.name"
        )
        return [_server_row(r) for r in rows]

    def stalwart_server(self, name: str) -> StalwartServerRow | None:
        return next((s for s in self.stalwart_servers() if s.config.name == name), None)

    def add_stalwart_server(self, config: StalwartConfig, password: str, by: str | None = None) -> None:
        """Add a Stalwart server with its app password (checked by the caller: config.stalwart_config
        against the others, stalwart.client.check_app_password)."""
        now = _now()
        with self._write(bump=False) as db:
            taken = db.execute("SELECT name, user FROM stalwart_server").fetchall()
            if any(r[0] == config.name for r in taken):
                raise StoreError(f"there is already a Stalwart server named {config.name}")
            if any(r[1].casefold() == config.user.casefold() for r in taken):
                raise StoreError(f"another Stalwart server already logs in as {config.user}")
            db.execute(
                "INSERT INTO stalwart_server (name, url, user, refresh_seconds, created_at, updated_at, updated_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (config.name, config.url, config.user, config.refresh_seconds, now, now, by),
            )
            db.execute(
                "INSERT INTO secret (name, value, set_at, set_by) VALUES (?, ?, ?, ?) ON CONFLICT (name) DO UPDATE "
                "SET value = excluded.value, set_at = excluded.set_at, set_by = excluded.set_by",
                (config.secret, password, now, by),
            )

    def update_stalwart_server(
        self, config: StalwartConfig, *, revision: int, password: str | None = None, by: str | None = None,
    ) -> int:
        """Change a server's address, account and interval (its name stays), and its app
        password when `password` is given, if nobody saved it since `revision`. Returns
        the new revision. ServerChanged if someone did; StoreError if it is gone."""
        now = _now()
        with self._write(bump=False) as db:
            row = db.execute("SELECT rev, updated_by FROM stalwart_server WHERE name = ?", (config.name,)).fetchone()
            if row is None:
                raise StoreError(f"no Stalwart server {config.name}")
            if row[0] != revision:
                raise ServerChanged(row[1])
            for other, user in db.execute("SELECT name, user FROM stalwart_server WHERE name != ?", (config.name,)):
                if user.casefold() == config.user.casefold():
                    raise StoreError(f"the Stalwart server {other} already logs in as {config.user}")
            db.execute(
                "UPDATE stalwart_server SET url = ?, user = ?, refresh_seconds = ?, updated_at = ?, updated_by = ?, "
                "rev = rev + 1 WHERE name = ?",
                (config.url, config.user, config.refresh_seconds, now, by, config.name),
            )
            if password is not None:
                db.execute(
                    "INSERT INTO secret (name, value, set_at, set_by) VALUES (?, ?, ?, ?) ON CONFLICT (name) DO UPDATE "
                    "SET value = excluded.value, set_at = excluded.set_at, set_by = excluded.set_by",
                    (config.secret, password, now, by),
                )
            return revision + 1

    def remove_stalwart_server(self, name: str) -> int | None:
        """Delete a Stalwart server, its app password and its “Stalwart Address Book” sources
        with their entries (someone's own contacts must not stay with nothing reading
        them). Returns how many sources went; None when the server was gone."""
        with self._write() as db:
            if db.execute("DELETE FROM stalwart_server WHERE name = ?", (name,)).rowcount == 0:
                return None
            db.execute("DELETE FROM secret WHERE name = ?", (StalwartConfig(name, "", "").secret,))
            ids = [r[0] for r in db.execute("SELECT id, settings FROM source WHERE kind = ?", (STALWART_KIND,))
                   if _settings(r[1]).get("server") == name]
            for source_id in ids:
                db.execute("DELETE FROM source WHERE id = ?", (source_id,))
            return len(ids)

    # ----- the config page's failed logins (web/sessions.py) -----

    def login_failures(self, since: float) -> list[tuple[str, int, float]]:
        """The failure streaks of admin accounts whose last failure is after `since`
        (time.time()): (casefolded user ID, count, last failure). Older ones are deleted."""
        with self._write(bump=False) as db:
            db.execute("DELETE FROM login_failure WHERE last_at <= ?", (since,))
            return [(r[0], r[1], r[2]) for r in db.execute("SELECT userid, count, last_at FROM login_failure")]

    def record_login_failure(self, userid: str, count: int, last_at: float) -> None:
        """An admin account's failure streak as it is now (only for failures CUCM saw:
        a name typed on the login page is never stored, it may be a password)."""
        with self._write(bump=False) as db:
            db.execute(
                "INSERT INTO login_failure (userid, count, last_at) VALUES (?, ?, ?) "
                "ON CONFLICT (userid) DO UPDATE SET count = excluded.count, last_at = excluded.last_at",
                (userid.casefold(), count, last_at),
            )

    def clear_login_failure(self, userid: str) -> None:
        """A successful login ends the streak."""
        with self._write(bump=False) as db:
            db.execute("DELETE FROM login_failure WHERE userid = ?", (userid.casefold(),))

    def record_login(self, userid: str, at: str, address: str) -> tuple[str, str] | None:
        """An admin's successful login on the config page (`at`: ISO, UTC; the client's
        address). Returns the login before it, (at, address), as the About page shows it;
        None for the first one."""
        key = userid.casefold()
        with self._write(bump=False) as db:
            row = db.execute("SELECT at, address FROM last_login WHERE userid = ?", (key,)).fetchone()
            db.execute(
                "INSERT INTO last_login (userid, at, address) VALUES (?, ?, ?) "
                "ON CONFLICT (userid) DO UPDATE SET at = excluded.at, address = excluded.address",
                (key, at, address),
            )
            return None if row is None else (row[0], row[1])

    def generated_sources(self) -> list[SourceRow]:
        """The sources computed from CUCM, in their directories' order."""
        return [s for s in self.sources() if s.kind in GENERATED_KINDS]

    def stalwart_sources(self, server: str | None = None) -> list[SourceRow]:
        """The Stalwart address books used as sources (of one Stalwart server, by name)."""
        return [
            s for s in self.sources()
            if s.kind == STALWART_KIND and (server is None or s.settings.get("server") == server)
        ]

    def source_contacts(self, source_id: int, limit: int = 500) -> tuple[int, list[Contact]]:
        """One source's contacts sorted by name (at most `limit`), and how many there are."""
        total = self._read("SELECT COUNT(*) AS n FROM contact WHERE source_id = ?", (source_id,))[0]["n"]
        rows = self._read(
            "SELECT name, number, e164, kind FROM contact WHERE source_id = ? "
            "ORDER BY name COLLATE NOCASE, number LIMIT ?",
            (source_id, limit),
        )
        return total, [Contact(r["name"], r["number"], bool(r["e164"]), r["kind"]) for r in rows]

    def source_numbers(self, source_id: int) -> set[str]:
        """The numbers a source holds now (to say what an import changed)."""
        return {r["number"] for r in self._read("SELECT number FROM contact WHERE source_id = ?", (source_id,))}

    def set_source_status(self, source_id: int, status: str, message: str | None) -> None:
        with self._write() as db:
            db.execute("UPDATE source SET status = ?, message = ? WHERE id = ?", (status, message, source_id))

    def contacts_of(self, number: str, limit: int = 500) -> tuple[int, list[tuple[Contact, str]]]:
        """A directory's contacts with the label of their source, sorted by name
        (at most `limit`), and how many there are in all."""
        total = self._read(
            "SELECT COUNT(*) AS n FROM contact c JOIN source s ON s.id = c.source_id WHERE s.number = ?", (number,)
        )[0]["n"]
        rows = self._read(
            "SELECT c.name, c.number, c.e164, c.kind, s.label AS source FROM contact c "
            "JOIN source s ON s.id = c.source_id WHERE s.number = ? ORDER BY c.name COLLATE NOCASE, c.number LIMIT ?",
            (number, limit),
        )
        return total, [(Contact(r["name"], r["number"], bool(r["e164"]), r["kind"]), r["source"]) for r in rows]

    def directory_rows(self, number: str) -> list[tuple[Contact, int, str]]:
        """Every contact of a directory with its source (id, name), in the order the
        phone index reads them (snapshot): sources in their order, then as stored."""
        rows = self._read(
            "SELECT c.name, c.number, c.e164, c.kind, s.id AS sid, s.label FROM contact c "
            "JOIN source s ON s.id = c.source_id WHERE s.number = ? ORDER BY s.position, s.id, c.rowid",
            (number,),
        )
        return [(Contact(r["name"], r["number"], bool(r["e164"]), r["kind"]), r["sid"], r["label"]) for r in rows]

    # ----- reading everything for the phone index -------------------------

    def contacts_by_directory(self) -> dict[str, list[Contact]]:
        """All contacts, grouped by directory number (sources merged)."""
        return {number: [c for _, c in rows] for number, rows in self.snapshot()[2].items()}

    def snapshot(
        self,
    ) -> tuple[int, dict[str, str | None], dict[str, list[tuple[int, Contact]]], dict[str, str]]:
        """data_version, labels, contacts (with their source's id, in source order) and the
        directories sorted by number (sort "number"; the others by name), read
        consistently in one transaction."""
        with self._lock:
            self._db.execute("BEGIN")
            try:
                version = self._db.execute("SELECT value FROM meta WHERE key = 'data_version'").fetchone()[0]
                labels, sorts = {}, {}
                for r in self._db.execute("SELECT number, label, settings FROM directory"):
                    labels[r["number"]] = r["label"]
                    if _directory_sort(r["settings"]) != "name":
                        sorts[r["number"]] = _directory_sort(r["settings"])
                contacts: dict[str, list[tuple[int, Contact]]] = defaultdict(list)
                # In source order, then as stored: "the first source that has it" (phone.index)
                # must mean the same on every rebuild and on the config pages.
                for r in self._db.execute(
                    "SELECT s.number AS dir, s.id AS sid, c.name, c.number, c.e164, c.kind "
                    "FROM contact c JOIN source s ON s.id = c.source_id ORDER BY s.position, s.id, c.rowid"
                ):
                    contact = Contact(r["name"], r["number"], bool(r["e164"]), r["kind"])
                    contacts[r["dir"]].append((r["sid"], contact))
            finally:
                self._db.execute("COMMIT")
        return version, labels, dict(contacts), sorts

    def gone_shared(self) -> frozenset[str]:
        """The keys of deleted additional directories (including the old s1, s2... keys, and those of the
        directories that migration 13 deleted)."""
        return frozenset(r["key"] for r in self._read("SELECT key FROM shared_gone"))

    # ----- the line services job (migration 15; cucm/linejob.py) -----
    #
    # None of these writes bumps data_version: phones see nothing of them. Each is one transaction:
    # an error (sqlite3.Error: the database busy or locked, a full disk, a read-only filesystem)
    # leaves the database as it was, and the job then fails closed (3.18). Times are time.time(),
    # or the `now` given (the job's clock, so that its tests run on a fake one).

    def line_job(self) -> LineJob:
        """The job's state. StoreError when its row is missing (the job then counts as stopped)."""
        rows = self._read("SELECT * FROM line_job WHERE id = 1")
        if not rows:
            raise StoreError("the directory sync job's state is missing from the database")
        return _line_job(rows[0])

    def line_job_started(self) -> bool:
        """Whether the job is started, in one light read. A missing row counts as stopped."""
        rows = self._read("SELECT state FROM line_job WHERE id = 1")
        return bool(rows) and rows[0]["state"] == LINE_STARTED

    def line_job_runs(self) -> bool:
        """Whether a pass may go on, in one light read: the job is started, or a pass was asked
        while it is stopped (Activate Selected: run_once_at) and nothing stopped it since. The job
        asks before each item and again before each POST, so that a Stop from another process
        (`directory-sync stop`, which clears a pass asked) is seen (3.17). A missing row counts as
        stopped."""
        rows = self._read("SELECT state, run_once_at FROM line_job WHERE id = 1")
        return bool(rows) and (rows[0]["state"] == LINE_STARTED or rows[0]["run_once_at"] is not None)

    def start_line_job(self, by: str, installation: str, now: float | None = None) -> None:
        """An admin's Start Processing (3.18): Started by `by`, with the time of the Start, the
        installation it was made on and a heartbeat; the brake's reason goes, and so do the holds
        until the next Start (every line_hold row, in the same transaction) and a pass asked while
        the job was stopped (its passes come at its interval now: phones.line_sync_minutes). The
        write log stays (the 60-minute spacing counts the writes made before the Start), and so do
        the in-flight record (settled as the service starts, else by the next pass), the last
        crash's time, the tried models, the last pass summary and the run history. Only an admin
        starts it: never Cisco PDM itself (a brake is never lifted on its own) nor the installation
        check."""
        if not by or not installation:
            raise StoreError("a Start of the line services job needs who made it and the installation")
        if by in (LINE_BY_PDM, LINE_BY_INSTALL):
            raise StoreError("only an admin starts the line services job")
        at = _time(now)
        with self._write(bump=False) as db:
            db.execute("DELETE FROM line_hold")
            db.execute(
                "INSERT INTO line_job (id, state, changed_at, changed_by, reason, started_at, installation, heartbeat) "
                "VALUES (1, ?, ?, ?, NULL, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET state = excluded.state, "
                "changed_at = excluded.changed_at, changed_by = excluded.changed_by, reason = NULL, "
                "started_at = excluded.started_at, installation = excluded.installation, "
                "heartbeat = excluded.heartbeat, run_once_at = NULL",
                (LINE_STARTED, at, by, at, installation, at),
            )

    def stop_line_job(self, by: str, reason: str | None = None, now: float | None = None) -> bool:
        """Stop the job: an admin's Stop Processing, `directory-sync stop` ("command line (<OS
        user>)"), a brake (LINE_BY_PDM, with its reason) or the installation check at service start
        (LINE_BY_INSTALL, with its reason). It also ends a pass asked while the job was stopped
        (Activate Selected: run_once_at), which then counts as a stop by `by`. A job already stopped
        stays as it was, except that a stop with a reason replaces one without: a brake that comes
        while the pass of a stopped job ends is kept, to be read before the next Start, and the
        first reason is never replaced (a pass asked is still ended then). Returns whether the state
        changed. It reads nothing but the state, the reason and the pass asked, so it works
        whatever the rest of the row holds; a missing row is made again, stopped. A brake, and the
        installation check, always give their reason: a brake without one would show no warning,
        and the next brake would replace it."""
        if not by or reason == "":
            raise StoreError("a stop of the line services job needs who made it, and a reason that says something")
        if by in (LINE_BY_PDM, LINE_BY_INSTALL) and reason is None:
            raise StoreError(f"a stop of the line services job by {by} needs its reason")
        at = _time(now)
        with self._write(bump=False) as db:
            row = db.execute("SELECT state, reason, run_once_at FROM line_job WHERE id = 1").fetchone()
            stopped = row is not None and row[0] == LINE_STOPPED
            kept = stopped and row[1] is not None  # the first reason is never replaced
            asked = row is not None and row[2] is not None
            if stopped and (reason is None or kept) and not asked:
                return False
            if kept:  # a pass asked ends; the stop and its reason stay as they were
                db.execute("UPDATE line_job SET run_once_at = NULL WHERE id = 1")
                return True
            db.execute(
                "INSERT INTO line_job (id, state, changed_at, changed_by, reason) VALUES (1, ?, ?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET state = excluded.state, changed_at = excluded.changed_at, "
                "changed_by = excluded.changed_by, reason = excluded.reason, run_once_at = NULL",
                (LINE_STOPPED, at, by, reason),
            )
            return True

    def activate_line_job(self, by: str, now: float | None = None) -> bool:
        """An admin's Activate Selected (System > Directory Sync Jobs): who and when (the Last User);
        while the job is stopped, one pass asked (run_once_at), which the job runs once, leaving
        it stopped. Returns whether such a pass was asked (False: the job is started, and its next
        pass is brought forward). Only an admin asks one."""
        if not by:
            raise StoreError("an Activate Selected of the line services job needs who made it")
        if by in (LINE_BY_PDM, LINE_BY_INSTALL):
            raise StoreError("only an admin asks a pass of the line services job")
        at = _time(now)
        with self._write(bump=False) as db:
            row = db.execute("SELECT state FROM line_job WHERE id = 1").fetchone()
            if row is None:
                raise StoreError("the directory sync job's state is missing from the database")
            once = row[0] == LINE_STOPPED
            db.execute("UPDATE line_job SET activated_at = ?, activated_by = ?, run_once_at = "
                       "CASE WHEN state = ? THEN ? ELSE run_once_at END WHERE id = 1",
                       (at, by, LINE_STOPPED, at))
            return once

    def end_line_once(self, asked_at: float | None = None) -> bool:
        """The pass asked while the job was stopped is over (it ran, or could not): run_once_at
        cleared, only when it is still the one asked at `asked_at` (a later one stays); with no
        time, whichever there is (service start: one asked of a process that is gone). Returns
        whether one was cleared."""
        with self._write(bump=False) as db:
            if asked_at is None:
                found = db.execute("UPDATE line_job SET run_once_at = NULL WHERE id = 1 AND run_once_at IS NOT NULL")
            else:
                found = db.execute("UPDATE line_job SET run_once_at = NULL WHERE id = 1 AND run_once_at = ?",
                                   (asked_at,))
            return found.rowcount > 0

    def add_line_run(
        self,
        kind: str,
        at: float,
        result: str,
        *,
        processed: int = 0,
        failed: int = 0,
        total: int = 0,
        who: str | None = None,
        run_file: str | None = None,
        ended: float | None = None,
        submitted: float | None = None,
    ) -> int:
        """One run of the history (migration 16), once it ended: a pass of the job, a command-line
        `apply` or `restore`, or a write a restart cut, settled as Cisco PDM starts. Only the last
        LINE_RUNS_KEPT stay, pruned in the same transaction. `run_file` is the run file's name
        alone; `ended`, when it ended (now by default: its Job End Time); `submitted`, when it was
        submitted (queued: its Submit Date Time; None when not known, the pages then show its
        launch). Gives its id, its Job Id on System > Directory Sync Jobs."""
        if kind not in LINE_RUN_KINDS:
            raise StoreError(f"unknown line services run {kind!r}")
        if result not in LINE_RUN_RESULTS:
            raise StoreError(f"unknown line services run result {result!r}")
        if min(processed, failed, total) < 0:
            raise StoreError("a line services run's counts are never negative")
        with self._write(bump=False) as db:
            run = int(db.execute(
                "INSERT INTO line_run (kind, at, result, processed, failed, total, who, run_file, ended, submitted) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, float(at), result, int(processed), int(failed), int(total), who or None, run_file or None,
                 _time(ended), None if submitted is None else float(submitted)),
            ).lastrowid)
            db.execute("DELETE FROM line_run WHERE id NOT IN (SELECT id FROM line_run ORDER BY id DESC LIMIT ?)",
                       (LINE_RUNS_KEPT,))
            return run

    def line_runs(self) -> list[LineRun]:
        """The run history, newest first (the last LINE_RUNS_KEPT)."""
        rows = self._read("SELECT * FROM line_run ORDER BY id DESC LIMIT ?", (LINE_RUNS_KEPT,))
        return [LineRun(id=r["id"], kind=r["kind"], at=r["at"], result=r["result"], processed=r["processed"],
                        failed=r["failed"], total=r["total"], who=r["who"], run_file=r["run_file"], ended=r["ended"],
                        submitted=r["submitted"])
                for r in rows]

    def next_line_run_id(self) -> int:
        """The id the next run of the history gets: the Job Id of the run not executed yet on System >
        Directory Sync Jobs. One more than the last id given, its row pruned or not (AUTOINCREMENT never
        gives an id twice). Read it after line_runs, so that it is above every id that read gave."""
        rows = self._read("SELECT seq FROM sqlite_sequence WHERE name = 'line_run'")
        return (int(rows[0][0]) if rows and rows[0][0] is not None else 0) + 1

    def line_heartbeat(self, now: float | None = None) -> None:
        """A turn of the job's loop (3.18): a Started job whose heartbeat is older than 24 hours
        comes up Stopped at service start ("install: not run since ...")."""
        with self._write(bump=False) as db:
            db.execute("UPDATE line_job SET heartbeat = ? WHERE id = 1", (_time(now),))

    def line_pass_began(self, now: float | None = None) -> None:
        """A pass begins (3.17): it runs since now, no next pass is due while it runs, and a heartbeat."""
        at = _time(now)
        with self._write(bump=False) as db:
            db.execute("UPDATE line_job SET running_since = ?, next_pass_at = NULL, heartbeat = ? WHERE id = 1",
                       (at, at))

    def line_pass_ended(self, next_pass_at: float | None, now: float | None = None) -> None:
        """A pass ended, or the loop waits (3.17): no pass runs, the next one is due at
        `next_pass_at` (None: none is, the job being stopped), and a heartbeat."""
        with self._write(bump=False) as db:
            db.execute("UPDATE line_job SET running_since = NULL, next_pass_at = ?, heartbeat = ? WHERE id = 1",
                       (next_pass_at, _time(now)))

    def record_line_write(
        self,
        actor: str,
        op: str,
        *,
        device: str | None = None,
        number: str | None = None,
        service: str | None = None,
        in_flight: bool = False,
        registered: bool | None = None,
        timestamp: int | None = None,
        run_file: str | os.PathLike[str] | None = None,
        now: float | None = None,
    ) -> int:
        """A POST about to be sent (3.18): its write-log row, LINE_IN_FLIGHT, committed before the
        POST. Gives the row's id, for settle_line_write(). With `in_flight` (the job), the job's
        in-flight record too, in the same transaction, so both are stored or neither: what RisPort
        showed of a phone just before (`registered`, `timestamp`) and the run file that holds its
        before and sent lists. A record not settled yet refuses a new one (StoreError) and nothing is
        stored: one write is in flight at a time, and a record is never written over. The rows
        older than 24 hours are deleted in the same transaction. Each write names what the rules
        count it by (_LINE_OP_SUBJECT): a phone write its device (the 60-minute spacing and the
        per-phone limit), an add its number, an update or a removal its service; one that does not
        is refused, never recorded where those rules would miss it."""
        if op not in LINE_OPS:
            raise StoreError(f"unknown line services write {op!r}")
        subject = _LINE_OP_SUBJECT[op]
        if not actor or not {"device": device, "number": number, "service": service}[subject]:
            raise StoreError(f"a line services {op} write needs its actor and its {subject}")
        if not in_flight and (registered is not None or timestamp is not None or run_file is not None):
            raise StoreError("only the job's in-flight record keeps what RisPort showed and the run file")
        run_file = None if run_file is None else os.fspath(run_file)
        at = _time(now)
        with self._write(bump=False) as db:
            if in_flight:
                row = db.execute("SELECT in_flight_write FROM line_job WHERE id = 1").fetchone()
                if row is None:
                    raise StoreError("the directory sync job's state is missing from the database")
                if row[0] is not None:
                    raise StoreError(f"write {row[0]} of the directory sync job is not settled yet: nothing recorded")
            _prune_line_writes(db, at)
            write = int(db.execute(
                "INSERT INTO line_write (actor, op, device, number, service, at, outcome) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (actor, op, device, number, service, at, LINE_IN_FLIGHT),
            ).lastrowid)
            if in_flight:
                db.execute(
                    "UPDATE line_job SET in_flight_write = ?, in_flight_op = ?, in_flight_at = ?, "
                    "in_flight_device = ?, in_flight_number = ?, in_flight_service = ?, in_flight_registered = ?, "
                    "in_flight_timestamp = ?, in_flight_run_file = ?, in_flight_shutdown = 0 WHERE id = 1",
                    (write, op, at, device, number, service, None if registered is None else int(bool(registered)),
                     None if timestamp is None else int(timestamp), run_file),
                )
            return write

    def settle_line_write(self, write: int, outcome: str, *, service: str | None = None) -> None:
        """A write settled (3.18): its row's outcome ("done", "fault", "maybe done", "not done"...),
        with the service's uuid when it is known only now (an add's, once CUCM gave it), and the
        job's in-flight record cleared when it is this write's, in the same transaction. The record
        is matched by its row's id, never by what it names: an add's uuid comes after its record. A
        row already pruned changes nothing."""
        if not outcome or outcome == LINE_IN_FLIGHT:
            raise StoreError(f"not the outcome of a settled write: {outcome!r}")
        with self._write(bump=False) as db:
            db.execute("UPDATE line_write SET outcome = ?, service = COALESCE(?, service) WHERE id = ?",
                       (outcome, service, write))
            db.execute(f"UPDATE line_job SET {_NO_IN_FLIGHT} WHERE id = 1 AND in_flight_write = ?", (write,))

    def mark_line_shutdown(self) -> bool:
        """A clean shutdown (3.17), in one database write: the in-flight record, if any, is marked
        "shutdown during a write", so that it never counts as a crash's; a pass asked while the job
        was stopped (Activate Selected) is over; and the pass the shutdown cut, or the next pass's
        time, are no longer shown (running_since, next_pass_at), since
        `cisco-pdm check` and `directory-sync stop`, other processes, read them while the service is
        down. Returns whether there was a record to mark. A crash leaves them all as they were
        (load_line_job clears the pass's times at the next start)."""
        with self._write(bump=False) as db:
            row = db.execute("SELECT in_flight_write FROM line_job WHERE id = 1").fetchone()
            db.execute("UPDATE line_job SET running_since = NULL, next_pass_at = NULL, run_once_at = NULL, "
                       "in_flight_shutdown = CASE WHEN in_flight_write IS NOT NULL THEN 1 ELSE in_flight_shutdown END "
                       "WHERE id = 1")
            return row is not None and row[0] is not None

    def note_line_crash(self) -> tuple[float | None, float | None]:
        """The in-flight record found at service start (3.18), for "Cisco PDM restarted during a
        write twice in 24 hours": (the last crash's time before, if any; this crash's time), and
        this crash's time becomes the last crash's. A record a crash left (unmarked) counts with its
        write time: the process stopped while it was in flight. The same record found unmarked again
        at a later start (one that outlived a start: the file lock taken then, or its settling cut)
        was counted already: the second stop came after that start, so it counts with the job loop's
        last heartbeat (the last turn before that stop, or its write time if later), never with its
        own write time again, which would compare it with itself however far apart the two stops
        are. A record marked at a shutdown never counts, nor does no record: nothing changes, and
        (None, None) is given. The job marks its record at every shutdown while one is there (a
        settling not finished, a stopped job), not only during a POST."""
        with self._write(bump=False) as db:
            row = db.execute("SELECT in_flight_write, in_flight_at, in_flight_shutdown, crash_at, heartbeat "
                             "FROM line_job WHERE id = 1").fetchone()
            if row is None:
                raise StoreError("the directory sync job's state is missing from the database")
            write, at, shutdown, previous, heartbeat = row
            if write is None or shutdown:
                return None, None
            if previous is not None and at <= previous and heartbeat is not None:  # counted at an earlier start
                at = max(at, heartbeat)
            db.execute("UPDATE line_job SET crash_at = ? WHERE id = 1", (at,))
            return previous, at

    def set_line_last_pass(self, summary: LinePass) -> None:
        """The last pass summary (3.17 step 5), in place of the one before. Only its first
        LINE_HELD_MAX held items are kept; its counts stay as given. Its held items are LineHold
        records: anything else (lineapply's Hold has no time) is refused here (StoreError), not
        stored as a summary that would not read back."""
        if not all(isinstance(item, LineHold) for item in summary.items):
            raise StoreError("a pass summary's held items are LineHold records")
        text = _line_pass_text(summary)
        with self._write(bump=False) as db:
            db.execute("UPDATE line_job SET last_pass = ? WHERE id = 1", (text,))

    def set_line_error(self, error: str, now: float | None = None) -> None:
        """The last read error or unforeseen exception (3.17): its first words, which the caller
        cuts as the log cuts them (never str(exc) in full: a CUCM fault can quote a copy name),
        and when. It stays until the next one."""
        if not error:
            raise StoreError("an error of the line services job needs its words")
        with self._write(bump=False) as db:
            db.execute("UPDATE line_job SET error_at = ?, error = ? WHERE id = 1", (_time(now), error))

    def line_writes(self, since: float) -> list[LineWrite]:
        """The write log's rows recorded at `since` or later, oldest first: every writer's (the
        60-minute spacing) and the job's (its per-phone limit, Phones Written in 24 Hours)."""
        rows = self._read("SELECT * FROM line_write WHERE at >= ? ORDER BY at, id", (since,))
        return [LineWrite(id=r["id"], actor=r["actor"], op=r["op"], at=r["at"], outcome=r["outcome"],
                          device=r["device"], number=r["number"], service=r["service"]) for r in rows]

    def prune_line_writes(self, now: float | None = None) -> int:
        """Delete the write log's rows older than 24 hours (record_line_write does too). Gives how many went."""
        with self._write(bump=False) as db:
            return _prune_line_writes(db, _time(now))

    def add_line_hold(
        self,
        kind: str,
        reason: str,
        *,
        device: str | None = None,
        number: str | None = None,
        service: str | None = None,
        model: str | None = None,
        protocol: str | None = None,
        now: float | None = None,
    ) -> None:
        """One of the job's holds until the next Start (3.18): an item that got a SOAP fault
        (LINE_HOLD_FAULT: a phone, or a service add, update or removal), a phone written N times
        in 24 hours (LINE_HOLD_LIMIT, its device), or the rest of a model and protocol whose first
        phone waits for its check (LINE_HOLD_MODEL). Never pruned: only a Start deletes it. Its
        `reason` is shown on the page: devices, numbers, models and 8-character uuids only. A
        model's hold has no device (its first phone is named in its reason): as lineapply.Hold, a
        device would keep out that phone alone, and the rest of the model would be written."""
        if kind not in LINE_HOLD_KINDS:
            raise StoreError(f"unknown line services hold {kind!r}")
        if not reason or not (device or number or service or model):
            raise StoreError("a line services hold needs its reason, and its device, number, service or model")
        if kind == LINE_HOLD_LIMIT and not device:
            raise StoreError("the per-phone limit holds a device")
        if kind == LINE_HOLD_MODEL and not (model and protocol and not device):
            raise StoreError("a model's hold names its model and protocol, and no device")
        with self._write(bump=False) as db:
            db.execute(
                "INSERT INTO line_hold (kind, reason, device, number, service, model, protocol, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, reason, device, number, service, model, protocol, _time(now)),
            )

    def line_holds(self) -> list[LineHold]:
        """The job's holds until the next Start, oldest first: the page lists them before any other
        held item, and the 3rd SOAP fault since the last Start, counted from them, brakes (3.18)."""
        rows = self._read("SELECT * FROM line_hold ORDER BY at, id")
        return [LineHold(kind=r["kind"], reason=r["reason"], at=r["at"], device=r["device"], number=r["number"],
                         service=r["service"], model=r["model"], protocol=r["protocol"]) for r in rows]

    def add_line_tried(self, model: str, protocol: str, device: str, now: float | None = None) -> bool:
        """A model and protocol tried (3.6): Cisco PDM wrote `device`, checked it and saw it back.
        Kept for good; the first phone and its time stay. Returns whether it is new."""
        if not (model and protocol and device):
            raise StoreError("a tried model needs its model, protocol and device")
        with self._write(bump=False) as db:
            return db.execute(
                "INSERT OR IGNORE INTO line_tried (model, protocol, device, at) VALUES (?, ?, ?, ?)",
                (model, protocol, device, _time(now)),
            ).rowcount > 0

    def line_tried(self) -> list[LineTried]:
        """The models and protocols tried, by model and protocol."""
        rows = self._read("SELECT * FROM line_tried ORDER BY model, protocol")
        return [LineTried(r["model"], r["protocol"], r["device"], r["at"]) for r in rows]


_LABEL_PROBLEMS = {
    "empty": "an additional directory needs a name",
    "long": f"at most {SHARED_LABEL_MAX} characters",
    "taken": "another additional directory has that name",
}


def _insert_contacts(
    db: sqlite3.Connection, source_id: int, contacts: Iterable[Contact], status: str, message: str | None
) -> int:
    rows = [(source_id, c.name, c.number, int(c.e164), c.kind) for c in contacts]
    db.executemany("INSERT INTO contact (source_id, name, number, e164, kind) VALUES (?, ?, ?, ?, ?)", rows)
    db.execute(
        "UPDATE source SET synced_at = ?, status = ?, message = ? WHERE id = ?", (_now(), status, message, source_id)
    )
    return len(rows)


def _statements(script: str) -> list[str]:
    """Split a schema script into statements (executescript would commit our transaction)."""
    statements, current = [], ""
    for line in script.splitlines(keepends=True):
        current += line
        if sqlite3.complete_statement(current):
            if current.strip():
                statements.append(current.strip())
            current = ""
    if current.strip():
        statements.append(current.strip())
    return statements


def _settings(text: str | None) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _directory_sort(text: str | None) -> str:
    """A directory's sort from its settings: "number", or "name" for anything else."""
    sort = _settings(text).get("sort")
    return sort if sort in SORTS else "name"


def _server_row(r: sqlite3.Row) -> StalwartServerRow:
    return StalwartServerRow(
        config=StalwartConfig(name=r["name"], url=r["url"], user=r["user"], refresh_seconds=r["refresh_seconds"]),
        created_at=r["created_at"],
        updated_at=r["updated_at"],
        updated_by=r["updated_by"],
        rev=r["rev"],
        password_set_at=r["password_at"],
        password_set_by=r["password_by"],
    )


def _source_row(r: sqlite3.Row) -> SourceRow:
    return SourceRow(
        id=r["id"],
        number=r["number"],
        kind=r["kind"],
        label=r["label"],
        owner=r["owner"],
        settings=json.loads(r["settings"] or "{}"),
        created_at=r["created_at"],
        synced_at=r["synced_at"],
        status=r["status"],
        message=_message(r["message"]),
        contacts=r["contacts"],
    )


def _message(stored: str | None) -> str | None:
    """A source's message (its “Note”) as it reads: the English sentence its job stored, as it
    is. The JSON that jobs stored before schema 14 was rewritten into sentences by migration
    14 (_migrate_message_sentences): nothing is decoded on reading."""
    return stored


def _code_digest(code: str) -> str:
    """A setup code as typed: case, spaces and dashes do not matter."""
    import hashlib

    normal = "".join(c for c in code.lower() if c.isalnum())
    return hashlib.sha256(normal.encode()).hexdigest()


_NO_IN_FLIGHT = ", ".join(  # the SET clause that clears the job's in-flight record
    [*(f"in_flight_{name} = NULL" for name in ("write", "op", "at", "device", "number", "service", "registered",
                                               "timestamp", "run_file")), "in_flight_shutdown = 0"])


def _time(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _prune_line_writes(db: sqlite3.Connection, now: float) -> int:
    return db.execute("DELETE FROM line_write WHERE at < ?", (now - LINE_WRITES_KEPT_SECONDS,)).rowcount


def _line_job(r: sqlite3.Row) -> LineJob:
    in_flight = None
    if r["in_flight_write"] is not None:
        registered = r["in_flight_registered"]
        in_flight = LineInFlight(
            write=r["in_flight_write"], op=r["in_flight_op"], at=r["in_flight_at"], device=r["in_flight_device"],
            number=r["in_flight_number"], service=r["in_flight_service"],
            registered=None if registered is None else bool(registered), timestamp=r["in_flight_timestamp"],
            run_file=r["in_flight_run_file"], shutdown=bool(r["in_flight_shutdown"]),
        )
    return LineJob(
        state=r["state"], changed_at=r["changed_at"], changed_by=r["changed_by"], reason=r["reason"],
        started_at=r["started_at"], installation=r["installation"], heartbeat=r["heartbeat"],
        next_pass_at=r["next_pass_at"], running_since=r["running_since"], in_flight=in_flight,
        crash_at=r["crash_at"], last_pass=_line_pass(r["last_pass"]), error_at=r["error_at"], error=r["error"],
        activated_at=r["activated_at"], activated_by=r["activated_by"], run_once_at=r["run_once_at"],
    )


def _line_pass_text(summary: LinePass) -> str:
    """A pass summary as line_job.last_pass keeps it (JSON), with its first LINE_HELD_MAX held items."""
    data = {
        "at": float(summary.at), "seconds": float(summary.seconds),
        **{name: int(getattr(summary, name)) for name in _LINE_COUNTS},
        "kinds": {str(kind): int(count) for kind, count in summary.kinds.items()},
        "items": [asdict(item) for item in summary.items[:LINE_HELD_MAX]],
        "run_file": summary.run_file,
    }
    return json.dumps(data, ensure_ascii=False)


def _line_pass(text: str | None) -> LinePass | None:
    """A stored pass summary; None when there is none, or when it does not read: it is only shown,
    and the job decides nothing from it."""
    if text is None:
        return None
    try:
        data = json.loads(text)
        return LinePass(
            at=float(data["at"]), seconds=float(data["seconds"]),
            **{name: int(data[name]) for name in _LINE_COUNTS},
            kinds={str(kind): int(count) for kind, count in data["kinds"].items()},
            items=tuple(LineHold(**item) for item in data["items"]),
            run_file=data["run_file"],
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
