"""Step 12: “CUCM Users”, a source Cisco PDM computes from CUCM's end users."""

import asyncio
import logging

import pytest
from ciscoapps_client.reading import read

from ciscopdm import cli
from ciscopdm.cucm.catalog import catalog_from_rows
from ciscopdm.phone.index import page_rows
from ciscopdm.phone.texts import kind_names
from ciscopdm.sources import generated
from ciscopdm.sources.generated import build_users, users_settings
from ciscopdm.web import views
from tests.test_catalog import line
from tests.test_cli import make, run
from tests.test_phone import make_state
from tests.test_lines import boxes, cells
from tests.test_web import (  # noqa: F401 - web: a pytest fixture
    ORIGIN,
    after,
    csrf_of,
    login,
    new_form,
    page,
    web,
)

NUMBER = "+33140000101"


def user(userid, ldap="LDS-A", status="1", **fields):
    return {"userid": userid, "ldapname": ldap, "status": status, **fields}


LINES = [
    line("d1", "7101", "PT_A", mapid="m1", device="SEPAAA", index=1, e164mask="+3314000XXXX", owner="jdupont"),
    line("d2", "7102", "PT_A", mapid="m2", device="SEPBBB", index=2, owner="jdupont"),
    line("d3", "7103", "PT_A", mapid="m3", device="SEPCCC", index=1, owner="mmartin"),
    line("d4", "8001", "PT_Users"),  # mmartin's Primary Extension, on no device
    line("d5", "7201", "PT_B", mapid="m5", device="SEPDDD", index=1, owner="bdurand"),
]
USERS = [
    user("jdupont", firstname="Jean", lastname="Dupont", telephone="+33 1 40 00 71 01", mobile="06 12 34 56 78",
         homephone="+33 1 40 00 02 02", department="Accueil"),
    user("mmartin", firstname="Marie", lastname="Martin", telephone="7103"),
    user("old", firstname="Ancien", lastname="Parti", telephone="7999", status="2"),
    user("nonum", firstname="Sans", lastname="Numéro"),
    user("bdurand", "LDS-B", firstname="Bruno", lastname="Durand", telephone="inconnu", mobile="+33 6 98 76 54 32"),
    user("local1", None, displayname="Salle de réunion", telephone="2101"),
]
PRIMARY = [{"mapid": "p1", "userid": "jdupont", "dnid": "d1"}, {"mapid": "p2", "userid": "mmartin", "dnid": "d4"}]
PARTITIONS = [{"name": n} for n in ("PT_A", "PT_B", "PT_Users")]
LDAP = [{"name": n} for n in ("LDS-A", "LDS-B", "LDS-C")]
CATALOG = catalog_from_rows(LINES, USERS, PRIMARY, PARTITIONS, LDAP)


def build(ldap=("LDS-A",), catalog=CATALOG, **kw):
    return build_users(users_settings(list(ldap) if not isinstance(ldap, str) else ldap, **kw), catalog, "FR")


def entries(built):
    return sorted((c.name, c.number, c.kind) for c in built.contacts)


# ----- which users -----------------------------------------------------------------------


def test_the_users_of_the_chosen_ldap_directories_with_their_telephone():
    built = build()
    assert entries(built) == [("Dupont Jean", "+33140007101", "work"), ("Martin Marie", "7103", "work")]
    assert built.counts["inactive"] == 1 and built.counts["no_number"] == 1 and built.counts["users"] == 2
    assert entries(build(["LDS-B"])) == [] and build(["LDS-B"]).counts["unusable"] == 1  # “inconnu”


def test_every_ldap_directory_and_the_local_users():
    everything = build("all", local=True)
    assert ("Salle de réunion", "2101", "work") in entries(everything)  # a short internal number is kept
    assert {c.name for c in build("all").contacts} == {"Dupont Jean", "Martin Marie"}
    assert entries(build([], local=True)) == [("Salle de réunion", "2101", "work")]
    with pytest.raises(generated.SettingsError, match="at least one LDAP directory"):
        users_settings([])
    with pytest.raises(generated.SettingsError, match="at least one number"):
        users_settings(["LDS-A"], numbers=[])


# ----- which numbers ------------------------------------------------------------------------


def test_personal_numbers_have_their_kind_and_the_phone_tells_them_apart():
    built = build(numbers=["telephone", "mobile", "homephone"])
    mine = [(c.number, c.kind) for c in built.contacts if c.name == "Dupont Jean"]
    assert mine == [("+33140007101", "work"), ("+33612345678", "mobile"), ("+33140000202", "home")]
    shown = page_rows([(c, 1, "Équipe") for c in built.contacts], kind_names={"mobile": "mob", "home": "dom",
                      "work": "pro"}, dial_format="e164", outside_prefix="", region="FR")
    assert {r.name for r in shown} >= {"Dupont Jean (pro)", "Dupont Jean (mob)", "Dupont Jean (dom)", "Martin Marie"}
    assert users_settings(["LDS-A"], numbers=["mobile", "telephone"]).personal == ("mobile",)


def test_lines_are_the_owned_devices_and_the_primary_extension_in_the_chosen_partitions():
    built = build(numbers=["lines"], line_partitions=["PT_A", "PT_Users"])
    assert entries(built) == [("Dupont Jean", "7101", "work"), ("Dupont Jean", "7102", "work"),
                              ("Martin Marie", "7103", "work"), ("Martin Marie", "8001", "work")]
    assert [c.number for c in built.contacts if c.name == "Martin Marie"] == ["8001", "7103"]  # the primary first
    assert entries(build(numbers=["lines"], line_partitions=["PT_Users"])) == [("Martin Marie", "8001", "work")]
    with pytest.raises(generated.SettingsError, match="partition for the users' lines"):
        users_settings(["LDS-A"], numbers=["lines"])


def test_an_ldap_number_that_is_one_of_the_users_lines_is_kept_once_as_the_line():
    built = build(numbers=["telephone", "lines"], line_partitions=["PT_A"])
    assert entries(built) == [("Dupont Jean", "7101", "work"), ("Dupont Jean", "7102", "work"),
                              ("Martin Marie", "7103", "work")]
    assert built.counts["same_number"] == 2  # +33140007101 is 7101's external number; 7103 is a DN


def test_lines_dialed_by_their_external_number_with_the_dn_as_fallback():
    built = build(numbers=["lines"], line_partitions=["PT_A"], line_dial="e164")
    assert [c.number for c in built.contacts if c.name == "Dupont Jean"] == ["+33140007101", "7102"]
    assert any("without an External Phone Number Mask" in n and "7102" in n for n in built.notes)


def test_names_come_from_the_user_and_corrections_change_one_number():
    built = build(numbers=["telephone", "mobile"], names=["{firstname:initial} {lastname:upper} ({department})",
                                                          "{lastname}"], fixes="+33612345678;Jean (portable)\n7103;-")
    assert entries(built) == [("J. DUPONT (Accueil)", "+33140007101", "work"), ("Jean (portable)", "+33612345678", "mobile")]
    assert built.counts["hidden"] == 1 and built.counts["renamed"] == 1
    last = build([], local=True, names=["{lastname}"])
    assert entries(last) == [("local1", "2101", "work")] and any("named by its User ID" in n for n in last.notes)
    assert build(names=["{dn} {partition}"], numbers=["lines"], line_partitions=["PT_Users"]).contacts[0].name == \
        "8001 PT_Users"


def test_a_directory_or_partition_cucm_no_longer_has_keeps_the_entries():
    gone = build(["LDS-A", "LDS-Old"])
    assert gone.contacts is None and "LDS-Old not found in CUCM" in gone.error
    refused = catalog_from_rows(LINES, USERS, PRIMARY, PARTITIONS, [], refused=("ldap",))
    assert entries(build(["LDS-A"], catalog=refused))  # CUCM refused the list: nothing is "gone"
    assert build(numbers=["lines"], line_partitions=["PT_Old"]).contacts is None
    assert build(numbers=["telephone"], line_partitions=["PT_Old"]).contacts is not None  # lines not asked for
    unread = catalog_from_rows(LINES, users_read=False)
    assert build(catalog=unread).contacts is None


def test_definitions_round_trip_and_are_checked():
    settings = users_settings("all", local=True, numbers=["lines", "mobile"], line_partitions=["PT_A", None])
    again = generated.read_users_settings(settings.to_json())
    assert again.ldap is None and again.numbers == ("mobile", "lines") and again.line_partitions == ("PT_A", None)
    with pytest.raises(generated.SettingsError):
        generated.read_users_settings({"v": 1, "ldap": "LDS-A", "numbers": ["telephone"]})  # not a list
    with pytest.raises(generated.SettingsError):
        generated.read_users_settings({"v": 2})


# ----- the service ---------------------------------------------------------------------------


class FakeAxl:
    def __init__(self):
        self.users = USERS

    async def sql_all(self, query, page_size=2000, *, key=None):
        for marker, rows in (("FROM numplan", LINES), ("endusernumplanmap", PRIMARY), ("eu.mailid", self.users),
                             ("routepartition", PARTITIONS), ("directorypluginconfig", LDAP)):
            if marker in query:
                return rows
        return []


def add_users(state, ldap=("LDS-A",), **kw):
    return state.store.add_source(NUMBER, "cucm_users", "Équipe", settings=users_settings(list(ldap), **kw).to_json())


def test_the_job_reads_the_users_and_computes_the_source(tmp_path):
    state = make_state(tmp_path)
    state.axl = FakeAxl()
    sid = add_users(state, numbers=["telephone", "lines"], line_partitions=["PT_A"])
    asyncio.run(state.refresh_sources())
    source = state.store.source(sid)
    assert source.status == "ok" and source.contacts == 3 and state.catalog.users_read
    state.axl.users = [u for u in USERS if u["userid"] != "mmartin"]  # gone from CUCM
    asyncio.run(state.refresh_sources())
    assert state.store.source(sid).contacts == 2
    state.store.close()


# ----- the pages ------------------------------------------------------------------------------


def post(client, admin, path, **data):
    """The form as the page sends it: the marker of each box too."""
    fields = {"csrf": csrf_of(admin), "form": new_form(admin), "all-ldap": "0", "local": "0", "partition": "", "fixes": "", **data}
    for name in ("ldap", "number"):
        fields[name] = ["", *fields.get(name, ())]
    return client.post(path, data=fields, headers=ORIGIN, files={"file": ("", b"", "application/octet-stream")})


def ready(web):  # noqa: F811
    client, state, _, admin = web
    state.axl = FakeAxl()
    login(client)
    return client, state, admin


def test_the_form_lists_ldap_directories_numbers_and_examples(web):  # noqa: F811
    client, state, admin = ready(web)
    shown = page(client, "/ui/n/33140000101/src/new", kind="cucm_users")
    offered = {value: text for value, (text, _on) in boxes(shown, "ldap").items()}
    assert offered["LDS-A"] == "LDS-A (3 active users)" and offered["LDS-C"] == "LDS-C (0 active users)"
    assert shown.values["Local users, not from LDAP (1 active)"] == "No"
    numbers = boxes(shown, "number")
    assert numbers["telephone"][1] and numbers["homephone"] == ("Home Number (personal number)", False)
    assert views.PERSONAL in shown.groups["Source Configuration"].text  # before one is ticked
    assert ["{department}", "the department (Department)", "Accueil"] in cells(shown, "Available Fields")
    assert shown.root.first("textarea", id="names").text_as_is.strip() == "{lastname} {firstname}\n{displayname}\n{userid}"


def test_personal_numbers_are_warned_about_previewed_and_logged(web, caplog):  # noqa: F811
    client, state, admin = ready(web)
    form = {"kind": "cucm_users", "name": "Équipe", "ldap": ["LDS-A"], "number": ["telephone", "mobile"],
            "names": "{lastname} {firstname}", "dial": "dn"}
    shown = read(post(client, admin, "/ui/n/33140000101/src/new", action="preview", **form))
    assert "Personal numbers are readable on every phone that can open this directory." in shown.root.text
    assert ["Dupont Jean (mob)", "+33612345678", "jdupont", "Mobile Number", "LDS-A"] in cells(shown, "Preview")
    assert "2 users kept, 3 numbers, 1 inactive one left out, 1 without a number" in shown.groups["Preview"].text
    assert state.store.sources(NUMBER) == []
    with caplog.at_level(logging.WARNING, logger="ciscopdm"):
        saved = post(client, admin, "/ui/n/33140000101/src/new", action="save", **form)
    assert saved.status_code == 303
    (source,) = state.store.sources(NUMBER)
    assert source.kind == "cucm_users" and source.contacts == 3
    assert any("switched on personal numbers (mobile)" in r.getMessage() for r in caplog.records)
    shown = after(client, saved)
    assert "Read CUCM Again" in shown.values["Updated"] and boxes(shown, "ldap")["LDS-A"][1]
    state.index = state._build_index()
    assert {(e.shown(kind_names("fr")), e.telephone) for e in state.index.list(NUMBER)} == {
        ("Dupont Jean (pro)", "+33140007101"), ("Dupont Jean (mob)", "+33612345678"), ("Martin Marie", "7103")}


def test_the_source_page_edits_users_with_its_revision(web):  # noqa: F811
    client, state, admin = ready(web)
    sid = add_users(state)
    asyncio.run(state.refresh_sources())
    done = post(client, admin, f"/ui/src/{sid}/save", name="Équipe", action="save", **{"all-ldap": "1"}, local="1",
                number=["telephone"], names="{lastname} {firstname}\n{displayname}", dial="dn", revision="0", dir=NUMBER)
    assert done.status_code == 303 and state.store.source(sid).contacts == 3  # + the room, a local user
    assert state.store.source(sid).settings["ldap"] == "all"
    refused = post(client, admin, f"/ui/src/{sid}/save", name="Équipe", action="save", number=["telephone"],
                   names="{lastname}", dial="dn", revision="1", dir=NUMBER)
    assert refused.status_code == 400 and "Check at least one LDAP directory" in read(refused).problems["ldap"]
    late = post(client, admin, f"/ui/src/{sid}/save", name="Équipe", action="save", ldap=["LDS-A"], number=["telephone"],
                names="{lastname}", dial="dn", revision="0", dir=NUMBER)
    assert late.status_code == 409


# ----- command line -------------------------------------------------------------------------


def test_cli_add_users_and_preview(tmp_path, capsys, monkeypatch):
    async def fake_load(axl, *, need_lines, need_users):
        assert need_users
        return CATALOG

    monkeypatch.setattr(cli, "load_catalog", fake_load)
    args = dict(number=NUMBER, local=False, line_partition=["PT_A"], line_dial="dn", name=None, template=None,
                fixes=None)
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_add_users, cfg, ctx, ldap=["LDS-A"], number_kind=["telephone", "homephone"], **args) == 0
    captured = capsys.readouterr()
    assert "3 entries (ok)" in captured.out and "personal numbers (homephone)" in captured.err
    cfg, ctx = make(tmp_path)
    (source,) = ctx.store.sources(NUMBER)
    assert source.label == "CUCM Users"  # no --name: the config page's default name
    assert run(cli.cmd_source_preview, cfg, ctx, id=source.id, limit=10) == 0
    assert "jdupont (LDS-A): Home Number" in capsys.readouterr().out
    cfg, ctx = make(tmp_path)
    with pytest.raises(cli.ConfigError, match="no such LDAP directory"):
        run(cli.cmd_source_add_users, cfg, ctx, ldap=["LDS-Old"], number_kind=None, **args)


# ----- review fixes ---------------------------------------------------------------------------


def test_a_shared_line_is_one_line_in_the_notes_and_twins_are_said():
    rows = [line("s", "7000", "PT_A", mapid="a", device="SEPU1", index=1, owner="u1"),
            line("s", "7000", "PT_A", mapid="b", device="SEPU2", index=1, owner="u2"),
            line("t", "7000", "PT_B", mapid="c", device="SEPU1", index=2, owner="u1")]
    users = [user("u1", lastname="Un"), user("u2", lastname="Deux")]
    catalog = catalog_from_rows(rows, users, (), PARTITIONS, LDAP)
    built = build(catalog=catalog, numbers=["lines"], line_partitions=["PT_A", "PT_B"], line_dial="e164",
                  names=["{lastname}"])
    assert entries(built) == [("Deux", "7000", "work"), ("Un", "7000", "work")]  # u1's twin 7000 given once
    assert built.counts["same_number"] == 1 and built.counts["entries"] == 2
    # the PT_A line, shared by u1 and u2, counted once (u1's PT_B twin is not given)
    assert "1 line without an External Phone Number Mask: its DN is dialed (7000)." in built.notes
    assert any("7000 (PT_A and PT_B)" in n for n in built.notes)


def test_without_lines_the_partitions_do_not_change_names():
    one = build(numbers=["telephone"], line_partitions=["PT_A"], names=["{lastname} ({dn})"])
    two = build(numbers=["telephone"], line_partitions=[], names=["{lastname} ({dn})"])
    assert entries(one) == entries(two) and ("Martin (8001)", "7103", "work") in entries(one)  # the primary


def test_the_form_shows_the_catalog_the_request_read(web):  # noqa: F811
    client, state, _, admin = web
    state.catalog = catalog_from_rows((), lines_read=False, users_read=False)  # the job's, poorer
    values = {**views.GENERATED_DEFAULTS["cucm_users"], "ldap": ["LDS-A"]}
    context = admin._gen_context("cucm_users", NUMBER, values, catalog=CATALOG)
    assert context["ready"] and ("LDS-A", 3, True, False) in context["ldap"]


def test_twin_lines_give_one_entry_whichever_comes_first():
    rows = [line("a", "7101", "PT_A", mapid="a", device="SEPU1", index=1, e164mask="+3314000XXXX", owner="u1"),
            line("b", "7101", "PT_B", mapid="b", device="SEPU2", index=1, owner="u1")]
    users = [user("u1", lastname="Un")]
    results = []
    for primary in ("a", "b"):
        catalog = catalog_from_rows(rows, users, [{"mapid": "p", "userid": "u1", "dnid": primary}], PARTITIONS, LDAP)
        built = build(catalog=catalog, numbers=["lines"], line_partitions=["PT_A", "PT_B"], line_dial="e164",
                      names=["{lastname} {dn}"])
        assert len(built.contacts) == 1 and built.counts["same_number"] == 1
        results.append(built.contacts[0].number)
    assert results == ["+33140007101", "7101"]  # the Primary Extension's
