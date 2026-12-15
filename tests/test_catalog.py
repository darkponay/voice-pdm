"""Step 10: what generated sources are built from (cucm/catalog.py), read-only."""

import asyncio
import re

import pytest

from ciscopdm import cli
from ciscopdm.cucm import catalog as catalog_module
from ciscopdm.cucm import soap
from ciscopdm.cucm.catalog import catalog_from_rows, dn_text, load_catalog, probe
from tests.test_cli import make, run
from tests.test_phone import make_state


def line(dnid, dn, part="PT_20A", *, mapid=None, device=None, index=None, devclass="1", model="36224", owner=None, **extra):
    row = {"dnid": dnid, "dnpattern": dn, "partname": part, "alerting": extra.pop("alerting", None),
           "mapid": mapid, "devicename": device, "lineindex": index, "devclass": devclass if device else None,
           "devmodel": model if device else None, "ownerid": owner, **extra}
    return row


LINES = [
    # 7101: a shared line, on a CTI port, a device profile and two phones (line 2 and line 1)
    line("d1", "7101", alerting="Accueil", mapid="m4", device="CTI7101", index=1, model="72"),
    line("d1", "7101", alerting="Accueil", mapid="m3", device="UDP_jdupont", index=1, devclass="254", model="36224"),
    line("d1", "7101", alerting="Accueil", mapid="m2", device="SEPBBB", index=2, linelabel="Accueil (2)"),
    line("d1", "7101", alerting="Accueil", mapid="m1", device="SEPCCC", index=1, linedisplay="Accueil 20A",
         owner="jdupont", ownerfirst="Jean", ownerlast="Dupont"),
    line("d2", "7102", part=None),  # on no device, in no partition
    line("d3", "\\+33140000101", part="PT_E164", mapid="m5", device="SEPDDD", index=1, e164mask="+33140000101"),
]
USERS = [
    {"userid": "jdupont", "firstname": "Jean", "lastname": "Dupont", "status": "1", "ldapname": "LDS-Internal",
     "telephone": "+33 1 40 00 01 01", "title": "Chef"},
    {"userid": "old", "firstname": "Ancien", "status": "2", "ldapname": "LDS-Internal"},
    {"userid": "local", "firstname": "Locale", "status": "1", "ldapname": None},
]
PRIMARY = [{"mapid": "p1", "userid": "JDupont", "dnid": "d1"}, {"mapid": "p2", "userid": "jdupont", "dnid": "d1"}]
PARTITIONS = [{"name": "PT_20A"}, {"name": "PT_E164"}, {"name": "Directory URI"}]
LDAP = [{"name": "LDS-Internal"}, {"name": "LDS-Partners"}]


def test_rows_become_a_catalog():
    cat = catalog_from_rows(LINES, USERS, PRIMARY, PARTITIONS, LDAP)
    by_dn = {record.dn: record for record in cat.dns}
    shared = by_dn["7101"]
    assert len(cat.dns) == 3 and shared.alerting == "Accueil"
    # Phones first (line 1 before line 2), then the device profile, the CTI port last.
    assert [a.device for a in shared.appearances] == ["SEPCCC", "SEPBBB", "UDP_jdupont", "CTI7101"]
    assert shared.chosen.display == "Accueil 20A" and shared.chosen.owner.lastname == "Dupont"
    nowhere = by_dn["7102"]
    assert nowhere.appearances == () and nowhere.chosen is None and nowhere.partition is None
    assert "+33140000101" in by_dn and by_dn["+33140000101"].chosen.mask == "+33140000101"  # "\+" written "+"
    assert cat.dn_counts() == {"PT_20A": 1, None: 1, "PT_E164": 1}
    assert cat.partitions == ("Directory URI", "PT_20A", "PT_E164")
    assert cat.ldap_names == ("LDS-Internal", "LDS-Partners")


def test_users_inactive_and_local_and_primary_extensions():
    cat = catalog_from_rows(LINES, USERS, PRIMARY, PARTITIONS, LDAP)
    users = {u.userid: u for u in cat.users}
    assert users["jdupont"].active and users["jdupont"].title == "Chef" and users["jdupont"].ldap == "LDS-Internal"
    assert not users["old"].active and users["local"].ldap is None
    assert cat.user_counts() == {"LDS-Internal": 1, None: 1}  # active users only
    assert cat.primary == {"jdupont": ("d1",)}  # the same DN twice (any case): once


def test_dn_text():
    assert dn_text("\\+33140000101") == "+33140000101" and dn_text(" 7101 ") == "7101" and dn_text(None) == ""


@pytest.mark.parametrize("name", sorted(catalog_module.QUERIES))
def test_every_query_is_paged_and_ordered_on_a_pkid(name):
    sql = catalog_module.QUERIES[name][0]
    assert "{paging}" in sql
    assert re.search(r"ORDER BY [^\n]*pkid\s*$", sql.strip()), name


class FakeAxl:
    def __init__(self, refuse=None):
        self.queries = []
        self.refuse = refuse

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.queries.append(query)
        if "FROM numplan" in query:
            return LINES
        if "FROM enduser eu\n" in query or "FROM enduser eu " in query:
            return USERS
        if "endusernumplanmap" in query:
            return PRIMARY
        if "routepartition" in query:
            return PARTITIONS
        return LDAP

    async def sql(self, query):
        if self.refuse and self.refuse in query:
            raise soap.CucmFault("SOAP fault soapenv:Server: Column (title) not found in any table in the query")
        return []


def test_without_a_generated_source_only_the_picking_lists_are_read(tmp_path):
    state = make_state(tmp_path)
    state.axl = FakeAxl()
    asyncio.run(state.load_catalog())
    assert len(state.axl.queries) == 2 and state.catalog.partitions and state.catalog.dns == ()
    assert not state.catalog.lines_read and not state.catalog.users_read
    state.store.add_source("+33140000101", "cucm_lines", "Postes")
    state.axl.queries.clear()
    asyncio.run(state.load_catalog())
    assert len(state.axl.queries) == 3 and len(state.catalog.dns) == 3 and not state.catalog.users_read
    state.store.add_source("+33140000101", "cucm_users", "Collègues")
    state.axl.queries.clear()
    asyncio.run(state.load_catalog())
    assert len(state.axl.queries) == 5 and state.catalog.users_read and state.catalog.primary
    state.store.close()


def test_the_probe_names_what_a_missing_column_breaks():
    assert asyncio.run(probe(FakeAxl())) == []
    problems = asyncio.run(probe(FakeAxl(refuse="eu.title")))
    assert problems == ["the users query is refused (column title not found): sources generated from CUCM "
                        "cannot be refreshed (they keep their last entries)"]


def test_cisco_pdm_catalog_lists_partitions_and_ldap_directories(tmp_path, capsys, monkeypatch):
    cfg, ctx = make(tmp_path)

    async def fake_load(axl, *, need_lines, need_users):
        assert need_lines and need_users
        return catalog_from_rows(LINES, USERS, PRIMARY, PARTITIONS, LDAP)

    monkeypatch.setattr(cli, "load_catalog", fake_load)
    assert run(cli.cmd_catalog, cfg, ctx, all=False) == 0
    out = capsys.readouterr().out
    assert "PT_20A" in out and "Directory URI" not in out and "(1 partition(s) without DNs not shown: --all)" in out
    assert "<None>" in out and "DNs: 3, 1 shared by several devices, 1 on no device" in out
    assert "LDS-Partners" in out and "Users: 3 (1 inactive), 1 with a Primary Extension" in out
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_catalog, cfg, ctx, all=True) == 0
    assert "Directory URI" in capsys.readouterr().out


def test_load_catalog_reads_what_it_is_asked(tmp_path):
    axl = FakeAxl()
    cat = asyncio.run(load_catalog(axl, need_lines=False, need_users=True))
    assert cat.users and cat.dns == () and len(axl.queries) == 4


# ----- review fixes -------------------------------------------------------------------


def test_the_desk_phone_gives_a_shared_line_its_fields_not_jabber():
    rows = [
        line("d9", "4101", mapid="m1", device="BOTJDUPONT", index=1),  # Jabber Android
        line("d9", "4101", mapid="m2", device="CSFJDUPONT", index=1, model="503"),  # Jabber desktop
        line("d9", "4101", mapid="m3", device="CTIRDJDUPONT", index=1, model="635"),  # CTI Remote Device
        line("d9", "4101", mapid="m4", device="UDP_jdupont", index=1, devclass="254"),
        line("d9", "4101", mapid="m5", device="SEP001122334455", index=1, e164mask="+33140004101", linelabel="Jean Dupont"),
    ]
    (record,) = catalog_from_rows(rows).dns
    assert [a.device for a in record.appearances] == [
        "SEP001122334455", "BOTJDUPONT", "CSFJDUPONT", "UDP_jdupont", "CTIRDJDUPONT",
    ]
    assert record.chosen.mask == "+33140004101" and record.chosen.label == "Jean Dupont"


def test_then_line_1_then_the_lowest_device_name():
    rows = [line("d8", "4102", mapid="m1", device="SEPBBB", index=2), line("d8", "4102", mapid="m2", device="SEPAAA", index=3)]
    (record,) = catalog_from_rows(rows).dns
    assert record.chosen.device == "SEPAAA"  # neither is line 1: the lowest name, not the lowest line


def test_a_refused_picking_list_leaves_only_that_list_empty():
    class Refusing(FakeAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            if "routepartition rp ORDER BY" in query:
                raise soap.CucmFault("SOAP fault: Column (name) not found")
            return await super().sql_all(query, page_size)

    cat = asyncio.run(load_catalog(Refusing(), need_lines=True, need_users=False))
    assert cat.refused == ("partitions",) and cat.partitions == () and cat.ldap_names and len(cat.dns) == 3
