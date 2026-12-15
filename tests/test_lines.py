"""Step 11: “CUCM Lines”, a source Cisco PDM computes from CUCM's directory numbers."""

import asyncio
import html
import re

import pytest

from ciscopdm import cli
from ciscopdm.cucm import soap
from ciscopdm.cucm.catalog import catalog_from_rows
from ciscopdm.sources import generated
from ciscopdm.sources.generated import build_lines, lines_settings
from tests.test_catalog import line
from tests.test_cli import make, run
from tests.test_phone import make_state
from tests.test_web import BASE, ORIGIN, csrf_of, login, new_form, web  # noqa: F401 - pytest fixture

NUMBER = "+33140000101"
ROWS = [
    # 7101 in PT_20A: shared by a desk phone (line 1), a device profile and a CTI port
    line("d1", "7101", alerting="Accueil", mapid="m3", device="CTI7101", index=1, model="72"),
    line("d1", "7101", alerting="Accueil", mapid="m2", device="UDP_jdupont", index=1, devclass="254"),
    line("d1", "7101", alerting="Accueil", mapid="m1", device="SEPCCC", index=1, linedisplay="Accueil 20A",
         owner="jdupont", ownerfirst="Jean", ownerlast="Dupont"),
    line("d2", "7102", part=None),  # on no device, in no partition
    line("d3", "7103", alerting="Martin Paul", mapid="m4", device="SEPDDD", index=1, e164mask="+3314000XXXX"),
    line("d4", "7104", alerting="Salle EM", mapid="m5", device="UDP_x", index=1, devclass="254"),  # a profile only
    line("d5", "7105", part="PT_30A", alerting="Bureau 30A", mapid="m6", device="SEPEEE", index=1),
    line("d6", "7101", part="PT_30A", alerting="Accueil 30A", mapid="m7", device="SEPFFF", index=1),
    line("d7", "71XX", alerting="Motif", mapid="m8", device="SEPGGG", index=1),  # a pattern: not dialable
    line("d8", "7106", mapid="m9", device="SEPHHH", index=1),  # no name at all
]
PARTITIONS = [{"name": n} for n in ("PT_20A", "PT_30A", "PT_Vide")]
CATALOG = catalog_from_rows(ROWS, (), (), PARTITIONS, [], users_read=False)


def build(partitions=("PT_20A",), **kw):
    return build_lines(lines_settings(list(partitions), **kw), CATALOG, "FR")


def names(built):
    return {c.number: c.name for c in built.contacts}


# ----- the entries -------------------------------------------------------------------


def test_the_dns_of_the_chosen_partitions_one_entry_per_dn():
    built = build()
    assert names(built) == {"7101": "Accueil", "7103": "Martin Paul", "7104": "Salle EM", "7106": "7106"}
    assert built.counts["undialable"] == 1  # 71XX
    assert all(c.kind == "work" and not c.e164 for c in built.contacts)
    assert names(build(["PT_30A"])) == {"7105": "Bureau 30A", "7101": "Accueil 30A"}


def test_a_shared_line_takes_its_fields_from_the_desk_phone_and_owner_fields_work():
    built = build(names=["{display}", "{lastname} {firstname}", "{dn}"])
    assert names(built)["7101"] == "Accueil 20A"  # SEPCCC's line, not the profile's or the CTI port's
    built = build(names=["{lastname} {firstname} ({device})"])
    assert names(built)["7101"] == "Dupont Jean (SEPCCC)"


def test_a_dn_only_on_a_device_profile_counts_as_on_a_device():
    assert "7104" in names(build())


def test_dns_on_no_device_only_when_asked():
    assert names(build([None])) == {} and build([None]).counts["unassigned"] == 1
    assert names(build([None], unassigned=True)) == {"7102": "7102"}


def test_dialling_the_external_number_with_the_dn_as_fallback():
    built = build(dial="e164")
    numbers = {c.number: c.e164 for c in built.contacts}
    assert numbers["+33140007103"] is True and numbers["7101"] is False  # 7101 has no mask: its DN
    assert any("without an External Phone Number Mask" in note and "7101" in note for note in built.notes)


def test_a_dn_in_two_chosen_partitions_is_warned_about():
    built = build(["PT_20A", "PT_30A"])
    assert sorted(c.number for c in built.contacts).count("7101") == 2
    assert any("several of the chosen partitions" in note and "7101 (PT_20A and PT_30A)" in note for note in built.notes)
    # dialling the external number: 7101 has no mask in either partition, so both entries still dial 7101
    assert any("7101 (PT_20A and PT_30A)" in n for n in build(["PT_20A", "PT_30A"], dial="e164").notes)
    masked = catalog_from_rows([line("a", "7103", e164mask="+3314000XXXX", mapid="x", device="SEPA", index=1),
                                line("b", "7103", part="PT_30A", e164mask="+3314000XXXX", mapid="y", device="SEPB",
                                     index=1)], partition_rows=PARTITIONS, users_read=False)
    distinct = build_lines(lines_settings(["PT_20A", "PT_30A"], dial="e164"), masked, "FR")
    assert not any("several of the chosen partitions" in n for n in distinct.notes)  # +E.164 numbers: no CSS involved
    # one twin dials +E.164, the other its DN: that one may still reach the first twin
    mixed = catalog_from_rows([line("a", "7101", e164mask="+3314000XXXX", mapid="x", device="SEPA", index=1),
                               line("b", "7101", part="PT_30A", mapid="y", device="SEPB", index=1)],
                              partition_rows=PARTITIONS, users_read=False)
    notes = build_lines(lines_settings(["PT_20A", "PT_30A"], dial="e164"), mixed, "FR").notes
    assert any("7101 (PT_20A and PT_30A)" in n for n in notes)


def test_the_mask_notes_name_only_shown_entries_and_tell_a_bad_mask_apart():
    rows = [line("a", "7203", e164mask="+3314000XXXXX", mapid="x", device="SEPA", index=1),  # more X than digits
            line("b", "7204", mapid="y", device="SEPB", index=1),
            line("c", "7205", mapid="z", device="SEPC", index=1)]
    catalog = catalog_from_rows(rows, partition_rows=PARTITIONS, users_read=False)
    built = build_lines(lines_settings(["PT_20A"], dial="e164", fixes="7204;-"), catalog, "FR")
    assert names(built) == {"7203": "7203", "7205": "7205"}
    assert "1 line without an External Phone Number Mask: its DN is dialed (7205)." in built.notes
    assert any("External Phone Number Mask gives no usable number" in n and "(7203)" in n for n in built.notes)


def test_corrections_also_match_the_number_as_the_phone_dials_it_and_unused_ones_are_said():
    settings = lines_settings(["PT_20A"], dial="e164", fixes="00140007103;M. Martin\n7999;Personne\n7104;-")
    built = build_lines(settings, CATALOG, "FR", dial_format="prefix", outside_prefix="0")
    assert names(built)["+33140007103"] == "M. Martin" and "7104" not in names(built)
    assert any("1 correction has no effect" in n and "7999" in n for n in built.notes)
    both = build(dial="e164", fixes="7103;Par son DN\n+33140007103;Par son numéro")
    assert names(both)["+33140007103"] == "Par son DN" and not any("no effect" in n for n in both.notes)
    assert any("1 correction ignored" in n and "+33140007103" in n for n in both.notes)


def test_corrections_rename_and_hide_by_dn_or_dialed_number():
    built = build(dial="e164", fixes="7101;Standard\n+33140007103;M. Martin\n7106;-")
    assert names(built) == {"7101": "Standard", "+33140007103": "M. Martin", "7104": "Salle EM"}
    assert built.counts["hidden"] == 1 and built.counts["renamed"] == 2


def test_the_last_resort_is_counted_and_said():
    built = build(names=["{alerting}"])
    assert names(built)["7106"] == "7106" and built.counts["last_resort"] == 1
    assert any("named by its DN" in note for note in built.notes)


def test_a_partition_cucm_no_longer_has_gives_no_entries():
    built = build(["PT_20A", "PT_Disparue"])
    assert built.contacts is None and "PT_Disparue not found in CUCM" in built.error


def test_definitions_are_checked():
    with pytest.raises(generated.SettingsError, match="at least one partition"):
        lines_settings([])
    with pytest.raises(generated.SettingsError):
        generated.read_lines_settings({"v": 99})
    assert generated.read_lines_settings(lines_settings(["PT_20A"]).to_json()).partitions == ("PT_20A",)


# ----- stored by the service ------------------------------------------------------------


class FakeAxl:
    def __init__(self, rows=ROWS, partitions=PARTITIONS, fail=False):
        self.rows, self.partitions, self.fail = rows, partitions, fail

    async def sql_all(self, query, page_size=2000, *, key=None):
        if self.fail:
            raise soap.CucmError("CUCM down")
        if "FROM numplan" in query:
            return self.rows
        if "routepartition" in query:
            return self.partitions
        return []


def lines_state(tmp_path, **kw):
    state = make_state(tmp_path)
    state.axl = FakeAxl(**kw)
    return state


def add_lines(state, partitions=("PT_20A",), **kw):
    return state.store.add_source(NUMBER, "cucm_lines", "Postes", settings=lines_settings(list(partitions), **kw).to_json())


def test_the_job_computes_and_bumps_only_on_a_real_change(tmp_path):
    state = lines_state(tmp_path)
    sid = add_lines(state)
    asyncio.run(state.refresh_sources())
    assert state.store.source(sid).contacts == 4 and state.store.source(sid).status == "ok"
    version = state.store.data_version()
    asyncio.run(state.refresh_sources())
    assert state.store.data_version() == version  # nothing changed: the phone index is not rebuilt
    state.axl.rows = ROWS[:-1]  # 7106 removed in CUCM
    asyncio.run(state.refresh_sources())
    assert state.store.source(sid).contacts == 3 and state.store.data_version() > version
    state.store.close()


def test_a_cucm_failure_keeps_the_entries_and_says_so(tmp_path):
    state = lines_state(tmp_path)
    sid = add_lines(state)
    asyncio.run(state.refresh_sources())
    version = state.store.data_version()
    state.axl.fail = True
    with pytest.raises(soap.CucmError):
        asyncio.run(state.refresh_sources())
    source = state.store.source(sid)
    assert source.contacts == 4 and source.status == "error" and state.store.data_version() == version
    assert "CUCM could not be read (CUCM down): the previous entries are kept." == source.message
    state.axl.fail = False
    asyncio.run(state.refresh_sources())
    assert state.store.source(sid).status == "ok" and state.store.data_version() == version
    state.store.close()


def test_the_job_never_stores_entries_of_a_definition_an_admin_just_replaced(tmp_path):
    state = lines_state(tmp_path)
    sid = add_lines(state)
    old = state.store.source(sid)  # what the job read before the admin's save
    state.store.update_source(sid, settings=lines_settings(["PT_30A"]).to_json(), contacts=None, revision=0)
    state.sync_source(state.store.source(sid), CATALOG)  # the admin's save computes it
    assert state.sync_source(old, CATALOG) is False  # the job, late, with the old definition
    assert {c.number for c in state.store.source_contacts(sid)[1]} == {"7101", "7105"}
    state.store.close()


def test_a_source_added_while_the_job_reads_cucm_is_left_to_its_own_save(tmp_path):
    state = lines_state(tmp_path)
    axl = state.axl

    class Adding(FakeAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            if "routepartition" in query and not state.store.generated_sources():
                add_lines(state)  # an admin adds the first “CUCM Lines” source meanwhile
            return await axl.sql_all(query, page_size)

    state.axl = Adding()
    asyncio.run(state.refresh_sources())
    (source,) = state.store.generated_sources()
    assert source.status == "new" and source.message is None  # not flagged “CUCM's lines have not been read yet.”
    asyncio.run(state.refresh_sources())
    assert state.store.source(source.id).contacts == 4
    state.store.close()


def test_a_missing_partition_or_an_empty_result_keeps_the_entries_and_says_why(tmp_path):
    state = lines_state(tmp_path)
    sid = add_lines(state)
    asyncio.run(state.refresh_sources())
    state.axl.partitions = [{"name": "PT_30A"}]  # PT_20A renamed in CUCM
    asyncio.run(state.refresh_sources())
    source = state.store.source(sid)
    assert source.contacts == 4 and source.status == "error" and "PT_20A not found" in source.message
    state.axl.partitions = PARTITIONS
    state.axl.rows = [r for r in ROWS if r["partname"] != "PT_20A"]  # its DNs all gone
    asyncio.run(state.refresh_sources())
    source = state.store.source(sid)
    assert source.contacts == 4 and source.status == "error" and "no longer gives any entry" in source.message
    state.store.close()


def test_an_unreadable_definition_gives_no_entries_and_a_note(tmp_path):
    state = lines_state(tmp_path)
    sid = state.store.add_source(NUMBER, "cucm_lines", "Postes", settings={"v": 99})
    asyncio.run(state.refresh_sources())
    source = state.store.source(sid)
    assert source.contacts == 0 and source.status == "error" and "another version" in source.message
    state.store.close()


def test_generated_entries_are_only_written_by_the_job(tmp_path):
    from ciscopdm.contacts import Contact
    from ciscopdm.store import StoreError

    state = lines_state(tmp_path)
    sid = add_lines(state)
    with pytest.raises(StoreError):
        state.store.replace_contacts(sid, [Contact("x", "1", False)])
    with pytest.raises(StoreError):
        state.store.add_source(NUMBER, "cucm_lines", "x", contacts=[])
    csv = state.store.add_source(NUMBER, "csv", "x", contacts=[])
    with pytest.raises(StoreError):
        state.store.sync_contacts(csv, [])
    state.store.close()


# ----- the pages -----------------------------------------------------------------------


def post(client, admin, path, partitions=("PT_20A",), **data):
    fields = {"csrf": csrf_of(admin), "form": new_form(admin), "partition": list(partitions), **data}
    return client.post(path, data=fields, headers=ORIGIN, files={"file": ("", b"", "application/octet-stream")})


def ready(web):  # noqa: F811
    client, state, _, admin = web
    state.axl = FakeAxl()
    login(client)
    return client, state, admin


def test_the_form_lists_partitions_with_their_dns_and_real_examples(web):  # noqa: F811
    client, state, admin = ready(web)
    page = html.unescape(client.get("/ui/n/33140000101/src/new?kind=cucm_lines").text)
    assert 'name="partition" value="PT_20A"' in page and "PT_20A (5 DN)" in page and "PT_30A (2 DN)" in page
    assert "PT_Vide" not in page and "<None> (1 DN)" in page  # partitions without DNs are not offered
    assert "<td>{alerting}</td>" in page and "<td>Accueil</td>" in page  # an example from CUCM
    assert "{alerting|display|label}\n{dn}</textarea>" in page


def test_the_preview_equals_what_the_phone_serves_after_saving(web):  # noqa: F811
    client, state, admin = ready(web)
    state.store.add_source(NUMBER, "manual", "Corrections", contacts=[__import__("ciscopdm.contacts").contacts.Contact(
        "Accueil principal", "7101", False, None)])  # placed before: it names 7101
    shown = html.unescape(post(client, admin, "/ui/n/33140000101/src/new", kind="cucm_lines", name="Postes",
                               action="preview", names="{alerting|display|label}\n{dn}", dial="dn").text)
    table = shown[shown.index("Preview"):]
    preview = re.findall(r"<td>([^<]*)</td><td>([^<]*)</td><td>[^<]*</td><td>[^<]*</td><td>[^<]*</td>", table)
    assert ("Accueil principal", "7101") in preview and "already named by a source placed before" in table
    assert "<td>Accueil principal</td><td>7101</td><td>7101</td><td>PT_20A</td><td>the source “Corrections”, placed before</td>" in table
    assert "<td>7106</td><td>7106</td><td>7106</td><td>PT_20A</td><td>SEPHHH</td>" in table
    assert state.store.sources(NUMBER)[-1].kind == "manual"  # nothing saved
    saved = post(client, admin, "/ui/n/33140000101/src/new", kind="cucm_lines", name="Postes", action="save",
                 names="{alerting|display|label}\n{dn}", dial="dn")
    assert saved.status_code == 303
    state.index = state._build_index()
    phone = [(e.name, e.telephone) for e in state.index.list(NUMBER)]
    assert sorted(preview) == sorted(phone)  # the same entries, as the phone lists them


def test_the_preview_shows_each_dn_with_its_own_partition(web):  # noqa: F811
    client, state, admin = ready(web)
    shown = html.unescape(post(client, admin, "/ui/n/33140000101/src/new", ["PT_20A", "PT_30A"], kind="cucm_lines",
                               action="preview", names="{alerting}", dial="dn").text)
    assert "<td>Accueil 30A</td><td>7101</td><td>7101</td><td>PT_30A</td><td>SEPFFF</td>" in shown
    assert "<td>Accueil</td><td>7101</td><td>7101</td><td>PT_20A</td><td>SEPCCC</td>" in shown


def test_a_preview_without_entries_says_the_stored_ones_would_stay(web):  # noqa: F811
    client, state, admin = ready(web)
    sid = add_lines(state)
    asyncio.run(state.refresh_sources())
    shown = html.unescape(post(client, admin, f"/ui/src/{sid}/save", ["PT_Vide"], name="Postes", action="preview",
                               names="{dn}", dial="dn", revision="0", dir=NUMBER).text)
    assert "the 4 current entries would be kept" in shown and "No entry." not in shown
    post(client, admin, f"/ui/src/{sid}/save", ["PT_Vide"], name="Postes", action="save", names="{dn}", dial="dn",
         revision="0", dir=NUMBER)
    source = state.store.source(sid)
    assert source.contacts == 4 and source.status == "error" and "delete it" in source.message
    assert "in error</b> (see the note)" in html.unescape(client.get(f"/ui/src/{sid}").text)


def test_a_refused_partition_list_marks_no_partition_as_gone(web, tmp_path, capsys, monkeypatch):  # noqa: F811
    client, state, admin = ready(web)
    sid = add_lines(state)
    refused = catalog_from_rows(ROWS, partition_rows=(), users_read=False, refused=("partitions",))
    state.catalog = refused
    page = html.unescape(client.get(f"/ui/src/{sid}").text)
    assert "CUCM refused the list of partitions" in page and "not found in CUCM" not in page

    async def fake_load(axl, *, need_lines, need_users):
        return refused

    monkeypatch.setattr(cli, "load_catalog", fake_load)
    cfg, ctx = make(tmp_path / "cli")
    assert run(cli.cmd_source_add_lines, cfg, ctx, number=NUMBER, partition=["PT_30A"], unassigned=False, dial="dn",
               name=None, template=None, fixes=None) == 0
    assert "2 entries (ok)" in capsys.readouterr().out
    cfg, ctx = make(tmp_path / "cli")
    (source,) = ctx.store.sources(NUMBER)
    assert source.label == "CUCM Lines"  # no --name: the config page's default name
    ctx.store.close()


def test_saving_a_source_deleted_meanwhile_goes_back_to_its_directory(web):  # noqa: F811
    client, state, admin = ready(web)
    sid = add_lines(state)
    state.store.remove_source(sid)
    gone = post(client, admin, f"/ui/src/{sid}/save", ["PT_20A", "PT_30A", "PT_Vide"], name="Postes", action="save",
                names="{dn}", dial="dn", revision="0", dir=NUMBER, unassigned="1", fixes="")
    assert gone.status_code == 303 and gone.headers["location"].endswith("/n/33140000101")


def test_an_invalid_template_keeps_the_form(web):  # noqa: F811
    client, state, admin = ready(web)
    refused = post(client, admin, "/ui/n/33140000101/src/new", kind="cucm_lines", name="Postes", action="save",
                   names="{prenom}", fixes="bad", dial="dn")
    page = html.unescape(refused.text)
    assert refused.status_code == 400 and "unknown field {prenom}" in page
    assert ">{prenom}</textarea>" in page and re.search(r'value="PT_20A"\s+checked', page)
    assert state.store.sources(NUMBER) == []
    bad_fix = post(client, admin, "/ui/n/33140000101/src/new", kind="cucm_lines", action="save", names="{dn}",
                   fixes="Accueil;7101", dial="dn")
    assert bad_fix.status_code == 400 and "Corrections, line 1" in html.unescape(bad_fix.text)


def test_the_source_page_edits_the_definition_with_its_revision(web):  # noqa: F811
    client, state, admin = ready(web)
    post(client, admin, "/ui/n/33140000101/src/new", kind="cucm_lines", name="Postes", action="save",
         names="{alerting|display|label}\n{dn}", dial="dn")
    (source,) = state.store.sources(NUMBER)
    page = html.unescape(client.get(f"/ui/src/{source.id}").text)
    assert "Read CUCM Again" in page and "up to date" in page and '<input type="hidden" name="revision" value="0">' in page
    assert source.contacts == 4
    done = post(client, admin, f"/ui/src/{source.id}/save", ["PT_20A", "PT_30A"], name="Postes", action="save",
                names="{alerting}\n{dn}", dial="dn", revision="0", dir=NUMBER)
    assert done.status_code == 303 and state.store.source(source.id).contacts == 6
    late = post(client, admin, f"/ui/src/{source.id}/save", name="Postes", action="save", names="{dn}", dial="dn",
                revision="0", dir=NUMBER)
    assert late.status_code == 409 and "changed meanwhile" in html.unescape(late.text)
    assert state.store.source(source.id).contacts == 6


def test_read_cucm_again_runs_the_job_at_most_once_a_minute(web):  # noqa: F811
    client, state, admin = ready(web)
    sid = add_lines(state)
    first = client.post(f"/ui/src/{sid}/refresh", data={"csrf": csrf_of(admin), "form": new_form(admin)}, headers=ORIGIN)
    assert first.status_code == 303 and state._sources_wake.is_set()
    assert "CUCM is being read again now" in html.unescape(client.get(f"/ui/src/{sid}").text)
    state._sources_wake.clear()
    state._sources_ran_at = __import__("time").monotonic()
    client.post(f"/ui/src/{sid}/refresh", data={"csrf": csrf_of(admin), "form": new_form(admin)}, headers=ORIGIN)
    assert not state._sources_wake.is_set() and "less than a minute" in html.unescape(client.get(f"/ui/src/{sid}").text)


# ----- command line --------------------------------------------------------------------------


def test_cli_add_preview_and_refresh(tmp_path, capsys, monkeypatch):
    async def fake_load(axl, *, need_lines, need_users):
        return CATALOG

    monkeypatch.setattr(cli, "load_catalog", fake_load)
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_add_lines, cfg, ctx, number=NUMBER, partition=["PT_20A"], unassigned=False, dial="dn",
               name="Postes", template=None, fixes=None) == 0
    assert "4 entries (ok)" in capsys.readouterr().out
    cfg, ctx = make(tmp_path)
    (source,) = ctx.store.sources(NUMBER)
    assert run(cli.cmd_source_preview, cfg, ctx, id=source.id, limit=2) == 0
    out = capsys.readouterr().out
    assert "entries 4" in out and "... 2 more" in out
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_refresh, cfg, ctx) == 0
    assert "4 entries, unchanged (ok)" in capsys.readouterr().out
    cfg, ctx = make(tmp_path)
    with pytest.raises(cli.ConfigError, match="no such partition"):
        run(cli.cmd_source_add_lines, cfg, ctx, number=NUMBER, partition=["PT_Nope"], unassigned=False, dial="dn",
            name=None, template=None, fixes=None)
    latin = tmp_path / "fixes.txt"
    latin.write_bytes("7101;Accueil élevé\n".encode("cp1252"))
    cfg, ctx = make(tmp_path)
    with pytest.raises(cli.ConfigError, match="not UTF-8 text"):
        run(cli.cmd_source_add_lines, cfg, ctx, number=NUMBER, partition=["PT_20A"], unassigned=False, dial="dn",
            name=None, template=None, fixes=str(latin))
