"""English everywhere, except what the phones show (the user's choice): the config site,
the command line and the jobs' messages are written in English in the code and the templates,
without a translation layer. Only the phone screens have other languages: phone/language.py,
tests/test_phone_language.py."""

from __future__ import annotations

import ast
import importlib.util
import json
import sqlite3
from pathlib import Path

import jinja2
from jinja2 import nodes

from ciscopdm.plural import plural
from ciscopdm.store import MIGRATIONS, Store
from tests.test_store import replay

SRC = Path(__file__).resolve().parents[1] / "src" / "ciscopdm"
TEMPLATES = SRC / "web" / "templates"
# What the translation layer marked texts with, in the code and the templates.
MARKERS = {"_", "N_", "gettext", "ngettext", "npgettext", "pgettext", "page_language"}


def test_the_translation_layer_is_gone():
    assert importlib.util.find_spec("ciscopdm.locale") is None  # the catalogs
    assert importlib.util.find_spec("ciscopdm.i18n") is None
    assert not (SRC / "locale").exists() and not (SRC / "i18n.py").exists()


def test_the_online_help_is_in_english_only():
    # One language: the topics are help/<topic>.html, with no folder per language (no en, fr, de or es).
    # The folder's contents: tests/test_help.py (test_every_topic_is_a_template_of_help).
    assert (TEMPLATES / "help").is_dir() and not [p for p in (TEMPLATES / "help").iterdir() if p.is_dir()]


def called(tree: ast.AST) -> list[tuple[str, int]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if name in MARKERS:
                found.append((name, node.lineno))
    return found


def test_no_code_marks_a_text_for_translation():
    found = [f"{path.relative_to(SRC)}:{line} {name}()" for path in SRC.rglob("*.py")
             for name, line in called(ast.parse(path.read_text(encoding="utf-8")))]
    assert found == []


def test_no_template_marks_a_text_for_translation():
    env = jinja2.Environment()
    found = []
    for path in TEMPLATES.rglob("*.html"):
        tree = env.parse(path.read_text(encoding="utf-8"))
        found += [f"{path.name}:{c.lineno} {c.node.name}()" for c in tree.find_all(nodes.Call)
                  if isinstance(c.node, nodes.Name) and c.node.name in MARKERS]
        found += [f"{path.name}:{f.lineno} |{f.name}" for f in tree.find_all(nodes.Filter) if f.name == "shown"]
    assert found == []


def test_english_plurals():
    assert [plural("{n} entry", "{n} entries", n).format(n=n) for n in (0, 1, 2)] == [
        "0 entries", "1 entry", "2 entries"]


# ----- a source's message stored before: its English template and values (migration 14) ----------

AT = "2026-11-24T13:00:00+00:00"
KEY = "k7m2q9x4tz3b"


def stored_before(template: str, **args) -> str:
    """A message as jobs stored it before schema 14, to be translated when shown."""
    return json.dumps({"m": template, "a": args}, ensure_ascii=False)


STORED_BEFORE = [
    (stored_before("CUCM could not be read ({reason}): the previous entries are kept.", reason="timeout"),
     "CUCM could not be read (timeout): the previous entries are kept."),
    (stored_before("{n} card without a name or a usable number was skipped.", n=1),
     "1 card without a name or a usable number was skipped."),
    (stored_before("This address book is shared with more rights than reading ({reason}): Cisco PDM does not "
                   "read it. Ask its owner to share it read-only. The previous entries are kept.",
                   reason=["write", "share"]),  # the rights in words: a list
     "This address book is shared with more rights than reading (write, share): Cisco PDM does not read it. "
     "Ask its owner to share it read-only. The previous entries are kept."),
    (stored_before("This address book is no longer shared with Cisco PDM (or was deleted in Stalwart): its "
                   "entries were deleted. Delete the source, or ask its owner to share it again."),
     "This address book is no longer shared with Cisco PDM (or was deleted in Stalwart): its entries were "
     "deleted. Delete the source, or ask its owner to share it again."),
    (json.dumps({"m": "No entries."}), "No entries."),  # without values
    ("3 lines of the file were skipped.", "3 lines of the file were skipped."),  # a sentence: as it is
    # Not one of them, or one that does not decode: as it is.
    ('{"m": 3}', '{"m": 3}'),
    ('{"m": "{missing}", "a": {}}', '{"m": "{missing}", "a": {}}'),
    ('{"m": "{0}", "a": {}}', '{"m": "{0}", "a": {}}'),
    ('{"m": "{n.nope}", "a": {"n": "x"}}', '{"m": "{n.nope}", "a": {"n": "x"}}'),
    ('{"m": "{n}", "a": ["x"]}', '{"m": "{n}", "a": ["x"]}'),
    ('{"m": "{n}", "a": {"n": 1}', '{"m": "{n}", "a": {"n": 1}'),  # not JSON
    ('{"M": "{n}", "a": {"n": 1}}', '{"M": "{n}", "a": {"n": 1}}'),
    (' {"m": "{n}", "a": {"n": 1}}', ' {"m": "{n}", "a": {"n": 1}}'),
    ("", ""),
    (None, None),
]


def schema_13(path, messages):
    """A database at schema 13, the one before migration 14, with a source per message, in an additional
    directory. (A database at schema 11 runs 12, 13 and 14 at once: tests/test_store.py,
    schema_11.)"""
    db = sqlite3.connect(path)
    replay(db, 13)
    db.execute("INSERT INTO directory (number, label, updated_at) VALUES (?, ?, ?)", (KEY, "Urgences", AT))
    ids = [db.execute("INSERT INTO source (number, kind, label, settings, created_at, position, status, message) "
                      "VALUES (?, 'manual', ?, '{}', ?, ?, 'error', ?)", (KEY, f"S{n}", AT, n, message)).lastrowid
           for n, message in enumerate(messages, start=1)]
    version = db.execute("SELECT value FROM meta WHERE key = 'data_version'").fetchone()[0]
    db.commit()
    db.close()
    return ids, version


def test_migration_14_rewrites_the_messages_stored_before_into_their_english_sentences(tmp_path):
    """An existing database kept the messages its jobs stored as JSON: migration 14 rewrites them
    into their sentences, once, for every reader (the pages, the command line)."""
    path = tmp_path / "cisco-pdm.db"
    ids, version = schema_13(path, [message for message, _ in STORED_BEFORE])
    expected = [sentence for _, sentence in STORED_BEFORE]
    store = Store(path)
    try:
        assert store._db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
        stored = dict(store._db.execute("SELECT id, message FROM source").fetchall())
        assert [stored[i] for i in ids] == expected  # rewritten in the database
        assert [store.source(i).message for i in ids] == expected
        assert [s.message for s in store.sources(KEY)] == expected
        assert store.data_version() == version  # phones do not show these messages
    finally:
        store.close()


def test_a_message_is_never_decoded_when_read(tmp_path):
    """Since migration 14, a message reads as it was stored, even one that looks like the old JSON."""
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        key = store.add_shared("Urgences")
        sid = store.add_source(key, "manual", "Contacts", contacts=[])
        for message, _ in STORED_BEFORE:
            store.set_source_status(sid, "error", message)
            assert store.source(sid).message == message
            assert [s.message for s in store.sources(key)] == [message]
    finally:
        store.close()
