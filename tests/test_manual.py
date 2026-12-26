"""“Manual Entries”: a directory's entries typed on the config page (or given to the CLI)."""

import logging

import pytest
from voiceapps_client import texts
from voiceapps_client.reading import read

from voicepdm import cli
from voicepdm.contacts import Contact
from voicepdm.sources import manual
from voicepdm.sources.manual import ManualError, parse_manual
from voicepdm.store import SourceChanged, Store
from tests.conftest import K1
from tests.test_cli import make, run
from tests.test_web import (  # noqa: F401 - web: a pytest fixture
    BASE,
    ORIGIN,
    after,
    csrf_of,
    login,
    new_form,
    page,
    web,
)

TEXT = """Nom;Numéro
SAMU;15
Accueil;7000

# l'accueil de nuit
Dupont Jean;06 12 34 56 78;mobile
Cœur D'Angelo;+33 1 40 00 01 01;bureau
SAMU;15
"""


# ----- the text -------------------------------------------------------------------


def test_entries_are_read_one_per_line():
    result = parse_manual(TEXT, "FR", "0")
    assert result.contacts == [
        Contact("SAMU", "15", False, None),  # short numbers stay as typed
        Contact("Accueil", "7000", False, None),
        Contact("Dupont Jean", "+33612345678", True, "mobile"),
        Contact("Cœur D'Angelo", "+33140000101", True, "work"),
    ]  # the header line, blank lines, notes and the second SAMU;15 are skipped
    assert result.problem_count == 0
    assert parse_manual("Pompiers\t18\r\nPolice\t17", "FR").contacts[1] == Contact("Police", "17", False, None)


def test_problems_give_the_line_numbers_the_admin_sees():
    text = "SAMU;15\n\n# note\nMartin;01 23 45 67 89;fax\nPierre;abc\n;0123\njuste un texte\nA;1;2;3\nB;"
    result = parse_manual(text, "FR")
    assert [(p.line, p.code, p.value) for p in result.problems] == [
        (4, "kind", "fax"), (5, "number", "abc"), (6, "name", ";0123"), (7, "fields", "juste un texte"),
        (8, "fields", "A;1;2;3"), (9, "fields", "B;"),
    ]
    many = parse_manual("\n".join(f"X{i};abc" for i in range(30)), "FR")
    assert many.problem_count == 30 and len(many.problems) == manual.MAX_PROBLEMS


@pytest.mark.parametrize(
    "text, code",
    [("", "empty"), (" \n\n# rien\n", "empty"), ("x;1\n" * (manual.MAX_LINES + 1), "lines"),
     ("x" * (manual.MAX_CHARS + 1), "chars")],
)
def test_texts_refused_as_a_whole(text, code):
    with pytest.raises(ManualError) as info:
        parse_manual(text, "FR")
    assert info.value.code == code


def test_the_text_is_kept_as_typed_for_editing():
    settings = manual.settings_for("  SAMU;15  \r\nAccueil;7000\r\n\r\n")
    assert settings == {"v": 1, "text": "  SAMU;15\nAccueil;7000"}
    assert manual.text_of(settings) == "  SAMU;15\nAccueil;7000"
    assert manual.text_of({"v": 2, "text": "x"}) is None and manual.text_of({}) is None


# ----- the store: a save over someone else's newer one is refused -----------------


def test_update_source_checks_the_revision(tmp_path):
    store = Store(tmp_path / "db")
    sid = store.add_source("+33140000101", "manual", "Urgences", owner="axladmin", settings=manual.settings_for("SAMU;15"),
                           contacts=[Contact("SAMU", "15", False)])
    assert store.update_source(sid, settings=manual.settings_for("Police;17"), contacts=[Contact("Police", "17", False)],
                               revision=0, label="Urgences 2", by="axlReader") == 1
    source = store.source(sid)
    assert (source.label, source.owner, source.settings["rev"], source.contacts) == ("Urgences 2", "axlReader", 1, 1)
    with pytest.raises(SourceChanged) as info:  # a form read before that save
        store.update_source(sid, settings=manual.settings_for("x;1"), contacts=[], revision=0, by="axladmin")
    assert info.value.by == "axlReader" and store.source_contacts(sid)[1] == [Contact("Police", "17", False)]
    store.close()


# ----- the pages ---------------------------------------------------------------------


def post(client, admin, path, **data):
    return client.post(path, data={"csrf": csrf_of(admin), "form": new_form(admin), **data},
                       files={"file": ("", b"", "application/octet-stream")}, headers=ORIGIN)


def typed_text(shown):
    """The text in the box, as it was typed."""
    return shown.root.first("textarea", id="text").text_as_is.removeprefix("\n")


def test_an_admin_types_a_directory(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    form = page(client, "/ui/n/33140000101/src/new", kind="manual")
    assert form.values["Source Type"].startswith("Manual Entries") and typed_text(form) == ""
    assert form.root.first("input", type="file") is None
    assert "One per line: Name;Number, or Name;Number;type (mobile, home or work)." in form.groups["Source Configuration"].text
    done = post(client, admin, "/ui/n/33140000101/src/new", kind="manual", name="Urgences", text=TEXT)
    (source,) = state.store.sources("+33140000101")
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/src/{source.id}"
    assert (source.kind, source.label, source.contacts, source.owner) == ("manual", "Urgences", 4, "gbernard")
    shown = after(client, done)
    assert shown.status == [("info", texts.ADDED)] and shown.values["Contacts"] == "4"
    assert shown.values["Source Type"] == "Manual Entries" and dict(shown.form("pageform")[2])["revision"] == "0"
    assert typed_text(shown).startswith("Nom;Numéro\nSAMU;15\nAccueil;7000")
    assert "Accueil" in shown.groups["Source Contacts"].text and shown.root.first("input", type="file") is None
    unnamed = post(client, admin, "/ui/n/33140000101/src/new", kind="manual", text="Police;17")
    assert unnamed.status_code == 303 and state.store.sources("+33140000101")[1].label == "Manual Entries"


def test_lines_to_correct_keep_the_text_and_save_nothing(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    typed = "SAMU;15\nMartin;01 23 45 67 89;fax\nPierre;abc"
    refused = post(client, admin, "/ui/n/33140000101/src/new", kind="manual", name="Urgences", text=typed)
    shown = read(refused)
    assert refused.status_code == 400 and state.store.sources("+33140000101") == []
    ((kind, line),) = shown.status
    assert kind == "error" and "2 lines to correct (under the text): nothing was saved." in line
    under = [div.text for div in shown.root.first("div", id="text-problem").all("div")]
    assert under[-2:] == ["line 2: unknown type “fax” (mobile, home or work)", "line 3: “abc” is not a phone number"]
    assert typed_text(shown) == typed and shown.values["Source Name"] == "Urgences"  # as typed, to correct
    assert shown.focus == "text"
    empty = post(client, admin, "/ui/n/33140000101/src/new", kind="manual", text="  \n")
    assert empty.status_code == 400 and "Type at least one entry" in read(empty).problems["text"]


def test_long_texts_get_through_the_form_and_limits_are_said(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    big = "\n".join(f"Poste {i:04d};{7000 + i}" for i in range(1500))  # about 20 KB, over 4 KB parts
    assert post(client, admin, "/ui/n/33140000101/src/new", kind="manual", text=big).status_code == 303
    assert state.store.sources("+33140000101")[0].contacts == 1500
    too_many = "\n".join(f"P{i};{7000 + i}" for i in range(manual.MAX_LINES + 1))
    response = post(client, admin, "/ui/n/33140000101/src/new", kind="manual", text=too_many)
    assert response.status_code == 400 and f"more than {manual.MAX_LINES} lines" in read(response).problems["text"]


def test_editing_replaces_the_entries_and_renaming_alone_keeps_them(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    post(client, admin, "/ui/n/33140000101/src/new", kind="manual", name="Urgences", text="SAMU;15")
    (source,) = state.store.sources("+33140000101")
    save = f"/ui/src/{source.id}/save"
    post(client, admin, save, name="Urgences", text="SAMU;15\nPolice;17", revision="0", dir="+33140000101")
    source = state.store.source(source.id)
    assert source.contacts == 2 and source.settings["rev"] == 1
    shown = page(client, f"/ui/src/{source.id}")  # nobody looked at it since it was added
    assert shown.status == [("info", texts.ADDED), ("info", texts.UPDATED)] and shown.values["Contacts"] == "2"
    post(client, admin, save, name="Numéros d'urgence", text="SAMU;15\nPolice;17", revision="1")
    source = state.store.source(source.id)
    assert source.label == "Numéros d'urgence" and source.contacts == 2  # the entries did not change
    assert source.settings["rev"] == 2  # a rename is a save too: a stale page cannot undo it
    assert page(client, f"/ui/src/{source.id}").status == [("info", texts.UPDATED)]
    same = post(client, admin, save, name="Numéros d'urgence", text="SAMU;15\r\nPolice;17\r\n", revision="1")
    assert after(client, same).status == [("info", texts.NO_CHANGE)]
    bad = post(client, admin, save, name="Numéros d'urgence", text="SAMU;15\nPolice;dix-sept", revision="1")
    assert bad.status_code == 400 and "line 2: “dix-sept”" in read(bad).problems["text"]
    assert state.store.source(source.id).contacts == 2  # nothing saved


def test_a_save_over_another_admins_newer_one_is_refused_but_keeps_the_text(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    post(client, admin, "/ui/n/33140000101/src/new", kind="manual", name="Urgences", text="SAMU;15")
    (source,) = state.store.sources("+33140000101")
    # Another admin saved it while this page was open (revision 0 -> 1).
    state.store.update_source(source.id, settings=manual.settings_for("Pompiers;18"), contacts=[Contact("Pompiers", "18", False)],
                              revision=0, by="axlReader")
    late = post(client, admin, f"/ui/src/{source.id}/save", name="Urgences", text="SAMU;15\nPolice;17", revision="0")
    shown = read(late)
    assert late.status_code == 409 and "changed meanwhile by axlReader" in shown.status[0][1]
    assert typed_text(shown) == "SAMU;15\nPolice;17" and dict(shown.form("pageform")[2])["revision"] == "1"
    assert "Pompiers" in shown.groups["Source Contacts"].text  # the other admin's entries, listed below
    assert state.store.source_contacts(source.id)[1] == [Contact("Pompiers", "18", False)]
    again = post(client, admin, f"/ui/src/{source.id}/save", name="Urgences", text="SAMU;15\nPolice;17", revision="1")
    assert again.status_code == 303 and state.store.source(source.id).contacts == 2  # knowingly replaced


def test_a_shared_directory_logs_what_changed_and_flags_premium_numbers(web, caplog):  # noqa: F811
    client, state, _, admin = web
    state.store.add_shared("Fournisseurs")
    login(client)
    with caplog.at_level(logging.INFO, logger="voicepdm.web.views"):
        done = post(client, admin, f"/ui/s/{K1}/src/new", kind="manual", text="Voyance;08 99 23 45 67\nPlombier;04 72 00 00 00")
    assert "1 premium-rate number in this text" in " ".join(text for _, text in after(client, done).status)
    assert any("changed additional directory" in r.getMessage() and "+33899234567" in r.getMessage() for r in caplog.records)


def test_the_type_comes_first(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    shown = page(client, "/ui/n/33140000101/src/new", kind="nope")
    assert shown.toolbar == ["Next"] and shown.root.first("textarea") is None
    refused = post(client, admin, "/ui/n/33140000101/src/new", name="X", text="SAMU;15")
    assert refused.status_code == 400 and read(refused).problems == {"kind": texts.required("Source Type")}


# ----- command line -------------------------------------------------------------------


def test_cli_adds_shows_and_replaces_a_typed_directory(tmp_path, capsys):
    entries = tmp_path / "urgences.txt"
    entries.write_text("SAMU;15\nAccueil;7000\n", encoding="utf-8")
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_add_manual, cfg, ctx, number="+33140000101", file=str(entries), name="Urgences", replace=None) == 0
    cfg, ctx = make(tmp_path)
    (source,) = ctx.store.sources("+33140000101")
    assert (source.kind, source.label, source.contacts) == ("manual", "Urgences", 2)
    assert run(cli.cmd_source_show, cfg, ctx, id=source.id) == 0
    out = capsys.readouterr().out
    assert "'Urgences' (manual)" in out and "    SAMU;15\n    Accueil;7000" in out
    entries.write_text("SAMU;15\nPolice;dix-sept\n", encoding="utf-8")
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_add_manual, cfg, ctx, number="+33140000101", file=str(entries), name=None, replace=source.id) == 1
    assert "line 2: 'dix-sept': not a phone number" in capsys.readouterr().err
    entries.write_text("SAMU;15\nPolice;17\nPompiers;18\n", encoding="utf-8")
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_add_manual, cfg, ctx, number="+33140000101", file=str(entries), name=None, replace=source.id) == 0
    cfg, ctx = make(tmp_path)
    source = ctx.store.source(source.id)
    assert (source.label, source.contacts, source.settings["rev"]) == ("Urgences", 3, 1)
    ctx.store.close()


def test_cli_names_a_source_as_the_config_page_does(tmp_path):
    entries = tmp_path / "urgences.txt"
    entries.write_text("SAMU;15\n", encoding="utf-8")
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_add_manual, cfg, ctx, number="+33140000101", file=str(entries), name=None,
               replace=None) == 0
    cfg, ctx = make(tmp_path)
    (source,) = ctx.store.sources("+33140000101")
    assert (source.kind, source.label) == ("manual", "Manual Entries")  # no --name: the form's default
    ctx.store.close()



# ----- review fixes ---------------------------------------------------------------------


def test_a_spreadsheet_paste_splits_on_tabs_even_with_a_semicolon_in_a_cell():
    result = parse_manual("Martin & Fils; SARL\t01 40 00 01 01\tbureau\nDupont\tJean;06 12 34 56 78", "FR")
    assert result.contacts == [Contact("Martin & Fils; SARL", "+33140000101", True, "work")]
    assert [(p.line, p.code) for p in result.problems] == [(2, "number")]  # not glued into "DupontJean"


def test_control_characters_are_not_kept_and_the_cli_shows_none(tmp_path, capsys):
    assert manual.normalize("SAMU;15\n#\x1b[1A\x1b[2K note​") == "SAMU;15\n#[1A[2K note"
    cfg, ctx = make(tmp_path)
    sid = ctx.store.add_source("+33140000101", "manual", "Urgences", settings={"v": 1, "text": "SAMU;15\n#\x1b[2K"},
                               contacts=[Contact("SAMU", "15", False)])  # stored by an older build
    assert run(cli.cmd_source_show, cfg, ctx, id=sid) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "#\\x1b[2K" in out


def test_cli_line_numbers_count_the_files_leading_blank_lines(tmp_path, capsys):
    entries = tmp_path / "urgences.txt"
    entries.write_text("\n\n# notes\nSAMU;15\nPolice;dix-sept\n", encoding="utf-8")
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_add_manual, cfg, ctx, number="+33140000101", file=str(entries), name=None, replace=None) == 1
    assert "line 5: 'dix-sept'" in capsys.readouterr().err


def test_a_refused_text_sent_twice_is_shown_again_and_a_good_one_saved_once(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    token = new_form(admin)
    for _ in range(2):  # a double click on a text with a line to correct: both answers keep it
        response = client.post("/ui/n/33140000101/src/new", headers=ORIGIN,
                               data={"csrf": csrf_of(admin), "form": token, "kind": "manual", "text": "Pierre;abc"},
                               files={"file": ("", b"", "application/octet-stream")})
        assert response.status_code == 400 and typed_text(read(response)) == "Pierre;abc"
    for _ in range(2):  # corrected and double-clicked: saved once
        response = client.post("/ui/n/33140000101/src/new", headers=ORIGIN,
                               data={"csrf": csrf_of(admin), "form": token, "kind": "manual", "text": "Pierre;7001"},
                               files={"file": ("", b"", "application/octet-stream")})
        assert response.status_code == 303
    assert len(state.store.sources("+33140000101")) == 1


def test_a_bad_revision_is_a_conflict_not_a_crash(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    post(client, admin, "/ui/n/33140000101/src/new", kind="manual", name="Urgences", text="SAMU;15")
    (source,) = state.store.sources("+33140000101")
    for bad in ("²", "9" * 18, "9" * 30, "1" * 5000, "-1", ""):
        response = post(client, admin, f"/ui/src/{source.id}/save", name="Urgences", text="Police;17", revision=bad)
        assert response.status_code == 409, bad
    assert state.store.source(source.id).contacts == 1


def test_another_admins_rename_is_not_undone_by_a_stale_page(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    post(client, admin, "/ui/n/33140000101/src/new", kind="manual", name="Urgences", text="SAMU;15")
    (source,) = state.store.sources("+33140000101")
    state.store.rename_source(source.id, "Urgences site Nord", "axlReader", revision=0)  # another admin, rev 0 -> 1
    late = post(client, admin, f"/ui/src/{source.id}/save", name="Urgences", text="SAMU;15\nPolice;17", revision="0")
    assert late.status_code == 409 and state.store.source(source.id).label == "Urgences site Nord"


def test_a_text_over_the_limit_gets_the_pages_own_refusal(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    response = post(client, admin, "/ui/n/33140000101/src/new", kind="manual", text="x" * (manual.MAX_CHARS + 1))
    assert response.status_code == 400 and f"more than {manual.MAX_CHARS} characters" in read(response).problems["text"]
    form = page(client, "/ui/n/33140000101/src/new", kind="manual")
    assert "maxlength" not in form.root.first("textarea", id="text").attrs  # a browser would cut a long paste without a word
