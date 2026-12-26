"""The line services' writes (cucm/lineapply.py). The pure part: the hold read and one phone's read
with their parsing, the selection of what a run or pass writes, its digest, a phone's new list and
its invariant, the checks before a write, and the restart list. The engine: the service writes,
and each phone's write with its reads, checks and after-check, and a restore of one phone's list
from a run file, on PhoneAxl, a fake CUCM behind a real AxlClient on httpx.MockTransport. Nothing is
sent anywhere, and nothing really sleeps."""

import asyncio
import logging
import os
import random
import re
import sqlite3
import stat
import uuid
import xml.etree.ElementTree as ElementTree
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pytest

from voicepdm.cucm import lineapply, lineservices, risport, soap
from voicepdm.cucm.axl import AxlClient, PhoneEntry
from voicepdm.cucm.lineapply import (
    ADD,
    AS_WANTED,
    ASKED,
    BEFORE,
    BODY,
    BUG,
    BUTTONS,
    CHANGED,
    CONTRADICTS,
    DESCRIBED,
    DIFFERS,
    DONE,
    DUPLICATE,
    EM_LOGIN,
    EMPTY_LIST,
    ENTRY,
    FAULT,
    FAULTS,
    IN_FLIGHT,
    LEFT_OUT,
    LEFT_OUT_REASON,
    MAYBE_DONE,
    NEEDS_UPDATE,
    NO_MODEL,
    NO_PKID,
    NOT_BACK,
    NOT_CONFIRMED,
    NOT_DESK_PHONE,
    NOT_PHONE,
    NOT_READ,
    NOT_SENT,
    PACE_SECONDS,
    PARAMETERS,
    PHONE_WRITE,
    PROFILE,
    READ,
    REFUSED,
    REMAIN,
    REMOVE,
    RENAMED,
    REWRITE,
    RIS_BACKOFF_SECONDS,
    RIS_POLL_SECONDS,
    RIS_WAIT_SECONDS,
    SERVICE_WAITS,
    STALE,
    STORE,
    SUBSCRIBE,
    UNCHECKED,
    UNREADABLE,
    UNREGISTERED,
    UNSUBSCRIBE,
    UPDATE,
    UPDATE_SUBSCRIBED,
    WAITING,
    Copy,
    DeviceHolds,
    EntryChange,
    Hold,
    ItemResult,
    LineRow,
    ListError,
    PhoneRead,
    PhoneWork,
    PlanRead,
    Report,
    Restart,
    RisBudget,
    RisSeen,
    Run,
    RunFile,
    Selection,
    ServiceWork,
    Stop,
    SubscriptionRow,
    WriteItem,
    after_problem,
    apply_selection,
    body_ok,
    body_problem,
    build_list,
    carried_numbers,
    copy_for,
    cut,
    description_query,
    device_hold,
    digest,
    entries_from,
    entry_changes,
    entry_hold,
    holds_query,
    list_invariant_ok,
    parameter_column,
    parse_holds,
    parse_phone,
    parse_service_unlisted_rows,
    parse_service_rows,
    parse_services,
    phone_lines_query,
    phone_numbers,
    phone_query,
    plan_pkids,
    read_holds,
    read_run_file,
    ready_phones,
    restart_list,
    runs_folder,
    select,
    service_unlisted_rows_query,
    service_query,
    service_rows_query,
    stale_entries,
    stale_hold,
    usual_downtime,
)
from voicepdm.cucm.lineservices import SubscriptionChange, build_carriers, plan_line_services, wanted_service
from voicepdm.cucm.services import COPY_FILTER, build_services, line_service_url, load_services
from tests.test_lineservices import DESK, NONE, PRODUCTS, U5, U6, U7, U8, line, own_row, own_sub
from tests.test_services import U1, U2, U3, U4, URL, device_pkid, service_row, sub_row

COLUMN = "fktelecastersubscribedservice"
P1, P2, P3 = (device_pkid(f"SEP00000000000{i}") for i in (1, 2, 3))
TRIED = {("Cisco 8845", "SIP"), ("Cisco 7925", "SCCP")}
X, Y, Z, W, V = "+33140000101", "+33140000900", "+33140000555", "+33140000444", "+33140000666"


def number(i):
    return f"+3314001{i:04d}"


def on(device, *numbers, **kw):
    """The lines of a phone, each a DN written in +E.164 (its own number)."""
    return [line(device, "\\" + n, index=k, **kw) for k, n in enumerate(numbers, 1)]


def plan_of(rows, services=NONE, labels=None, **kw):
    return plan_line_services(build_carriers(rows, PRODUCTS, "FR"), services, URL, labels or {}, **kw)


def desk(device, model="Cisco 8845", protocol="SIP", **kw):
    """A hold read's row for a desk phone with nothing in the way."""
    fields = dict(pkid=device_pkid(device), name=device, tkclass="1", model=model, protocol=protocol, parameters=0,
                  buttons=0, logins=0)
    return DeviceHolds(**(fields | kw))


def holds_of(plan, changed=None, gone=()):
    """The hold read of every device the plan changes: desk phones (device profiles as such), with
    `changed` device -> fields, and the devices `gone` not read."""
    changed = changed or {}
    found = {}
    for c in (*plan.subscribe, *plan.unsubscribe, *plan.rewrite, *(d for r in plan.remove for d in r.devices)):
        if c.device not in gone:
            found[c.device_pkid] = desk(c.device, pkid=c.device_pkid, tkclass="254" if c.profile else "1",
                                        **changed.get(c.device, {}))
    return found


def choose(plan, services=NONE, holds=None, labels=None, **kw):
    kw.setdefault("tried", TRIED)
    found = holds_of(plan) if holds is None else holds
    return select(plan, services, found, labels=labels or {}, phone_base_url=URL, **kw)


def lines_of(selection):
    return [h.line() for h in selection.held]


def what(selection):
    """The selection in short: adds and updates by number, phones with their changes, removals."""
    return {
        "adds": [c.wanted.number for c in selection.adds],
        "updates": [c.wanted.number for c in selection.updates],
        "phones": {p.device: [(op, c.number) for op, c in p.changes()] for p in selection.phones},
        "removals": [r.service.uuid for r in selection.removals],
    }


# ----- The SQL ------------------------------------------------------------------------------


def test_the_hold_query_reads_one_row_per_device_by_pkid():
    sql = holds_query([P1, P2], COLUMN)
    assert f"WHERE d.pkid IN ('{P1}', '{P2}')" in sql and "{" not in sql
    assert "LEFT OUTER JOIN telecastersubscribedparameter p ON p.fktelecastersubscribedservice = tss.pkid" in sql
    assert "GROUP BY d.pkid, d.name, d.tkclass, tm.name, tp.name" in sql
    assert sql.count("LEFT OUTER JOIN") == 7 and "INNER JOIN" not in sql  # a device with nothing still gives a row
    for count in ("COUNT(DISTINCT p.pkid) AS parameters", "COUNT(DISTINCT tsb.pkid) AS buttons",
                  "COUNT(DISTINCT lp.pkid) AS logins"):
        assert count in sql
    assert "tsb.urlbuttonindex > 0" in sql and "lp.pkid = emd.fkdevice_currentloginprofile" in sql
    assert "CASE" not in sql and "{paging}" not in sql  # 200 rows at most: one page


def test_the_phone_queries_read_one_device_by_pkid():
    sql = phone_query(P1, COLUMN)
    assert f"WHERE d.pkid = '{P1}'" in sql and "{" not in sql and sql.count("LEFT OUTER JOIN") == 6
    assert "tss.pkid AS subpkid, tss.fktelecasterservice AS service, tss.urlbuttonindex AS button" in sql
    lines = phone_lines_query(P1)
    assert f"WHERE dnpm.fkdevice = '{P1}'" in lines and "{" not in lines
    assert "INNER JOIN numplan n ON n.pkid = dnpm.fknumplan AND n.tkpatternusage = 2" in lines


@pytest.mark.parametrize("bad", ["SEP000000000001", "x' OR '1'='1", P1.upper(), "{" + P1 + "}", "", f" {P1}"])
def test_nothing_but_a_pkid_goes_into_sql(bad):
    for make in (lambda: holds_query([P1, bad], COLUMN), lambda: phone_query(bad, COLUMN),
                 lambda: phone_lines_query(bad)):
        with pytest.raises(ValueError, match="never put in SQL"):
            make()


def test_a_hold_query_reads_1_to_200_devices_and_takes_a_column_name_only():
    pkids = [str(uuid.UUID(int=i)) for i in range(201)]
    assert holds_query(pkids[:200], COLUMN).count("'") == 400
    for too_many_or_none in (pkids, []):
        with pytest.raises(ValueError, match="1 to 200 devices"):
            holds_query(too_many_or_none, COLUMN)
    for bad in ("p.pkid OR 1=1", "fk;x", "", "FK", "fk subscribedservice"):
        with pytest.raises(ValueError, match="not a column name"):
            holds_query([P1], bad)


def columns(*names):
    return [{"colname": n} for n in names]


def test_the_column_to_the_subscriptions_is_found_in_syscolumns_and_must_be_one():
    found = columns("pkid", "fktelecastersubscribedservice", "fktelecasterserviceparameter", "value")
    assert parameter_column(found) == COLUMN
    assert parameter_column(columns("FKTelecasterSubscribedService")) == COLUMN
    for rows in (columns("pkid", "fktelecasterserviceparameter", "value"), [],
                 columns("fktelecastersubscribedservice", "fktelecastersubscribedservice2")):
        with pytest.raises(soap.CucmError, match="not one: no hold read"):
            parameter_column(rows)
    with pytest.raises(soap.CucmError, match="unexpected name"):
        parameter_column(columns("fk-subscribedservice"))


def hold_row(device, **kw):
    return {"pkid": device_pkid(device), "devicename": device, "tkclass": "1", "modelname": "Cisco 8845",
            "protocol": "SIP", "parameters": "0", "buttons": "0", "logins": "0"} | kw


def test_the_hold_read_gives_one_device_per_row_and_leaves_out_the_devices_without_one():
    found = parse_holds([hold_row("SEP000000000001", parameters="1"),
                         hold_row("SEP000000000002", logins="2", modelname=None, protocol=None)], [P1, P2, P3])
    assert set(found) == {P1, P2}  # SEP…03 gave no row: not read, so held
    assert found[P1] == DeviceHolds(P1, "SEP000000000001", "1", "Cisco 8845", "SIP", 1, 0, 0)
    assert found[P2] == DeviceHolds(P2, "SEP000000000002", "1", None, None, 0, 0, 2)


@pytest.mark.parametrize("rows, error", [
    pytest.param([hold_row("SEP000000000001"), hold_row("SEP000000000001")], "two rows", id="twice"),
    pytest.param([hold_row("SEP000000000009")], "did not ask", id="not-asked"),
    pytest.param([hold_row("SEP000000000001", pkid="not-a-pkid")], "did not ask", id="no-pkid"),
    pytest.param([hold_row("SEP000000000001", devicename=None)], "without a name", id="no-name"),
    pytest.param([hold_row("SEP000000000001", parameters=None)], "not a number", id="no-count"),
    pytest.param([hold_row("SEP000000000001", buttons="x")], "not a number", id="word"),
    pytest.param([hold_row("SEP000000000001", logins="-1")], "not a number", id="negative"),
    pytest.param([hold_row("SEP000000000001", parameters="１")], "not a number", id="wide-digit"),
])
def test_a_hold_read_that_is_not_one_good_row_per_device_fails_whole(rows, error):
    with pytest.raises(soap.CucmError, match=error):
        parse_holds(rows, [P1, P2])


class HoldAxl:
    """CUCM for the hold read: syscolumns, then the devices asked for that exist."""

    def __init__(self, devices, names=("pkid", "fktelecastersubscribedservice", "fktelecasterserviceparameter")):
        self.devices, self.names, self.queries = devices, names, []

    async def sql(self, query):
        self.queries.append(query)
        if "FROM syscolumns" in query:
            return columns(*self.names)
        if "FROM device d" in query:
            return [self.devices[p] for p in re.findall(r"'([0-9a-f-]{36})'", query) if p in self.devices]
        raise AssertionError(query)


def test_read_holds_finds_the_column_then_reads_200_devices_per_query():
    names = [f"SEP{i:012d}" for i in range(450)]
    axl = HoldAxl({device_pkid(n): hold_row(n) for n in names[:-1]})  # the last one is gone
    found = asyncio.run(read_holds(axl, [device_pkid(n) for n in names] * 2))  # asked twice: read once
    assert "FROM syscolumns" in axl.queries[0] and len(axl.queries) == 1 + 3
    assert [q.count("'") // 2 for q in axl.queries[1:]] == [200, 200, 50]
    assert found.column == COLUMN and len(found.devices) == 449
    assert device_pkid(names[-1]) not in found.devices and found.devices[device_pkid(names[0])].name == names[0]


def test_read_holds_reads_no_device_without_the_column():
    axl = HoldAxl({P1: hold_row("SEP000000000001")}, names=("pkid", "value"))
    with pytest.raises(soap.CucmError, match="no hold read"):
        asyncio.run(read_holds(axl, [P1]))
    assert len(axl.queries) == 1


def test_the_devices_the_hold_read_reads_are_every_device_the_plan_changes():
    services = build_services([own_row(U6, Y)], [own_sub(U6, "SEP000000000003", Y)], now=0)  # gone: removed
    plan = plan_of([*on("SEP000000000001", X), *on("SEP000000000002", X)], services)
    assert plan_pkids(plan) == tuple(sorted({P1, P2, P3}))


# ----- One phone's read -----------------------------------------------------------------------


def phone_row(sub=None, service=None, button=None, parameters="0", logins="0", device="SEP000000000001", **kw):
    return {"pkid": device_pkid(device), "devicename": device, "tkclass": "1", "modelname": "Cisco 8845",
            "protocol": "SIP", "subpkid": sub, "service": service, "button": button, "parameters": parameters,
            "logins": logins} | kw


def line_row(index, dn, mask=None):
    return {"pkid": f"dnpm-{index}", "lineindex": str(index), "dnpattern": dn, "e164mask": mask}


def test_one_phone_read_gives_every_subscription_row_and_its_lines():
    read = parse_phone(P1, [phone_row("s2", U6, "0"), phone_row("s1", "{" + U5.upper() + "}", "2", parameters="1"),
                            phone_row("s3", "odd", None)],
                       [line_row(1, "2101", "+33140000101"), line_row(2, "2900")])
    assert read.rows == (SubscriptionRow("s1", U5, 2, 1), SubscriptionRow("s2", U6, 0, 0),
                         SubscriptionRow("s3", None, None, 0))  # by the row's pkid
    assert (read.parameters, read.buttons, read.logins) == (1, 2, 0)  # a button not read is not 0
    assert read.pairs == Counter({(U5, 2): 1, (U6, 0): 1, (None, None): 1})
    assert read.lines == (LineRow(1, "2101", "+33140000101"), LineRow(2, "2900", None))
    assert (read.name, read.tkclass, read.model, read.protocol) == ("SEP000000000001", "1", "Cisco 8845", "SIP")


def test_a_phone_without_any_subscription_gives_one_row_and_no_entry_and_a_phone_gone_no_read():
    read = parse_phone(P1, [phone_row(logins="1")], [])
    assert read.rows == () and read.lines == () and read.logins == 1 and read.pairs == Counter()
    assert parse_phone(P1, [], [line_row(1, "2101")]) is None


@pytest.mark.parametrize("rows, error", [
    pytest.param([phone_row("s1", U5, "0"), phone_row("s2", U6, "0", logins="1")], "disagree", id="logins"),
    pytest.param([phone_row("s1", U5, "0"), phone_row("s2", U6, "0", modelname="Cisco 7925")], "disagree",
                 id="model"),
    pytest.param([phone_row("s1", U5, "0", device="SEP000000000002")], "another device", id="other-device"),
    pytest.param([phone_row("s1", U5, "0", devicename=None)], "without a name", id="no-name"),
    pytest.param([phone_row("s1", U5, "0"), phone_row("s1", U6, "0")], "twice", id="row-twice"),
    pytest.param([phone_row(), phone_row("s1", U5, "0")], "among others", id="empty-row-among-others"),
    pytest.param([phone_row("s1", U5, "0", parameters="x")], "not a number", id="count"),
])
def test_a_phone_read_that_does_not_add_up_fails(rows, error):
    with pytest.raises(soap.CucmError, match=error):
        parse_phone(P1, rows, [])


@pytest.mark.parametrize("change, kind, reason", [
    (dict(name="SEP000000000009"), RENAMED, "its name in CUCM is not the one the plan read"),
    (dict(tkclass="254"), PROFILE, "a device profile: only phones are written (updateDeviceProfile is untested)"),
    (dict(tkclass="2"), NOT_PHONE, "not a phone"),
    (dict(tkclass=None), NOT_PHONE, "not a phone"),
    (dict(model=None), NO_MODEL, "its model or protocol was not read"),
    (dict(protocol=""), NO_MODEL, "its model or protocol was not read"),
    (dict(logins=1), EM_LOGIN, "an Extension Mobility login is active"),
    (dict(parameters=1), PARAMETERS, "1 service parameter row (an update would delete it)"),
    (dict(parameters=3), PARAMETERS, "3 service parameter rows (an update would delete them)"),
    (dict(buttons=1), BUTTONS, "1 Service URL button: a round trip of buttons is untested"),
    (dict(buttons=2), BUTTONS, "2 Service URL buttons: a round trip of buttons is untested"),
])
def test_what_holds_a_device_back(change, kind, reason):
    hold = device_hold(desk("SEP000000000001", **change), "SEP000000000001", ("SEP",))
    assert (hold.kind, hold.reason, hold.device) == (kind, reason, "SEP000000000001")
    assert hold.line() == f"SEP000000000001: {reason}"


def test_a_desk_phone_with_nothing_in_the_way_is_not_held_and_others_are():
    assert device_hold(desk("SEP000000000001"), "sep000000000001", ("SEP",)) is None  # case aside
    assert device_hold(None, "SEP000000000001", ("SEP",)).kind == NOT_READ
    assert device_hold(desk("CIPCJDOE"), "CIPCJDOE", ("SEP",)).kind == NOT_DESK_PHONE
    assert device_hold(desk("CIPCJDOE"), "CIPCJDOE", ("SEP", "cipc")) is None


def test_the_phone_read_just_before_a_write_is_checked_as_the_hold_read_is():
    def read(*rows, logins=0, name="SEP000000000001"):
        return PhoneRead(P1, name, "1", "Cisco 8845", "SIP", logins, rows, ())

    assert device_hold(read(SubscriptionRow("s1", U5, 0, 0)), "SEP000000000001", ("SEP",)) is None
    assert device_hold(read(SubscriptionRow("s1", U5, 0, 1)), "SEP000000000001", ("SEP",)).kind == PARAMETERS
    assert device_hold(read(SubscriptionRow("s1", U5, None, 0)), "SEP000000000001", ("SEP",)).kind == BUTTONS
    assert device_hold(read(logins=1), "SEP000000000001", ("SEP",)).kind == EM_LOGIN
    assert device_hold(read(name="SEP000000000002"), "SEP000000000001", ("SEP",)).kind == RENAMED
    assert device_hold(None, "SEP000000000001", ("SEP",)).reason == (
        "CUCM gave no row for it (deleted, or deleted and created again?)")


def test_a_device_left_out_on_phone_settings_is_held_first_whatever_cucm_gives_for_it():
    """phones.line_services_excluded: the device is held before anything CUCM says of it (gone, a
    profile, parameter rows, or nothing in the way), names compared ignoring case; the others are
    not."""
    excluded = ("SEP000000000001",)
    assert LEFT_OUT_REASON == "left out on System > Phone Settings"
    for found in (desk("SEP000000000001"), desk("SEP000000000001", parameters=1), None,
                  desk("SEP000000000001", tkclass="254"), desk("SEP000000000009")):
        hold = device_hold(found, "sep000000000001", ("SEP",), excluded)
        assert (hold.kind, hold.reason, hold.device) == (LEFT_OUT, LEFT_OUT_REASON, "sep000000000001")
    assert hold.line() == "sep000000000001: left out on System > Phone Settings"
    assert device_hold(desk("SEP000000000001"), "SEP000000000001", ("SEP",), ("sep000000000001",)).kind == LEFT_OUT
    assert device_hold(desk("SEP000000000002"), "SEP000000000002", ("SEP",), excluded) is None
    assert device_hold(desk("SEP000000000001"), "SEP000000000001", ("SEP",)) is None  # nothing left out
    # The phone's read just before its write is checked the same way.
    read = PhoneRead(P1, "SEP000000000001", "1", "Cisco 8845", "SIP", 0, (), ())
    assert device_hold(read, "SEP000000000001", ("SEP",), excluded).kind == LEFT_OUT
    assert lineapply.left_out("sep000000000001", excluded) and not lineapply.left_out("SEP000000000002", excluded)


def test_seeded_random_a_phones_numbers_are_derived_as_the_plans_read_derives_them():
    chance = random.Random(9)
    dns = ["2101", "2900", "5001", "\\+33140000444", "+33140000555", "0140000777", "8015", "\\+1212555019"]
    masks = [None, "", "+33140000XXX", "+331400001XX", "+3314000XXXX", "0140000XXX", "XXXX", "+1212555XXXX"]
    seen = set()
    for _ in range(400):
        region = chance.choice(["FR", "US", "GB"])
        rows = [line("SEP000000000001", chance.choice(dns), chance.choice(masks), index=i)
                for i in range(1, chance.randint(1, 4) + 1)]
        other = line("SEP000000000002", chance.choice(dns), chance.choice(masks))
        expected = carried_numbers(build_carriers([*rows, other], PRODUCTS, region), "sep000000000001")
        got = phone_numbers([LineRow(int(r["lineindex"]), r["dnpattern"], r["e164mask"]) for r in rows], region)
        assert got == expected, (rows, region)
        seen.add(len(got))
    assert seen >= {0, 1, 2}
    assert phone_numbers([LineRow(1, None, "+33140000XXX"), LineRow(2, "", None)], "FR") == frozenset()


# ----- The selection --------------------------------------------------------------------------


def test_a_first_selection_adds_the_services_then_writes_each_phone_once():
    rows = [*on("SEP000000000001", X, Y), *on("SEP000000000002", Y), *on("SEP000000000004", W),
            *on("UDP_dlee", Z, tkclass="254", profiletype="1")]
    plan = plan_of(rows)
    selection = choose(plan)
    assert what(selection) == {
        "adds": [X, W, Z, Y],
        "updates": [],
        "phones": {"SEP000000000001": [(SUBSCRIBE, X), (SUBSCRIBE, Y)],  # both numbers, one write
                   "SEP000000000002": [(SUBSCRIBE, Y)], "SEP000000000004": [(SUBSCRIBE, W)]},
        "removals": [],
    }
    # The profile's number gets its service all the same: only its device's write is held.
    assert lines_of(selection) == [
        "UDP_dlee: a device profile: only phones are written (updateDeviceProfile is untested)"]
    assert selection.writes() == 7 and selection.left == 0 and selection.again == () and selection.first is None
    assert selection.wanted[X] == wanted_service(X, None, URL)
    (phone,) = [p for p in selection.phones if p.device == "SEP000000000001"]
    assert (phone.pkid, phone.model, phone.protocol, phone.numbers) == (P1, "Cisco 8845", "SIP", (X, Y))


def test_holds_come_out_one_reason_each_and_the_numbers_other_phones_go():
    devices = [f"SEP00000000000{i}" for i in range(1, 8)]
    rows = [r for d in devices for r in on(d, Y)]
    services = build_services([own_row(U6, Y)], [own_sub(U6, "CIPCJDOE", Y)], now=0)  # subscribed by hand
    plan = plan_of(rows, services, device_prefixes=("SEP", "CIPC"))
    holds = holds_of(plan, changed={"SEP000000000002": {"parameters": 1}, "SEP000000000003": {"logins": 1},
                                    "SEP000000000005": {"buttons": 2}, "SEP000000000006": {"model": None}},
                     gone=("SEP000000000004",))
    selection = choose(plan, services, holds)
    assert what(selection)["phones"] == {"SEP000000000001": [(SUBSCRIBE, Y)], "SEP000000000007": [(SUBSCRIBE, Y)]}
    assert lines_of(selection) == [
        "CIPCJDOE: not a desk phone (phones.device_prefixes)",
        "SEP000000000002: 1 service parameter row (an update would delete it)",
        "SEP000000000003: an Extension Mobility login is active",
        "SEP000000000004: CUCM gave no row for it (deleted, or deleted and created again?)",
        "SEP000000000005: 2 Service URL buttons: a round trip of buttons is untested",
        "SEP000000000006: its model or protocol was not read",
    ]
    assert [h.kind for h in selection.held] == [NOT_DESK_PHONE, PARAMETERS, EM_LOGIN, NOT_READ, BUTTONS, NO_MODEL]
    assert selection.left == 0  # held items are not left: they are held


def test_a_rename_of_a_service_with_a_profile_row_holds_its_number_whole_and_one_without_goes():
    rows = [*on("SEP000000000001", X), *on("SEP000000000002", Y), *on("SEP000000000005", Z)]
    services = build_services(
        [own_row(U5, X, "Bureau"), own_row(U6, Y), own_row(U8, Z, "Ancien nom")],
        [own_sub(U5, "SEP000000000001", X, "Bureau"), own_sub(U5, "ADP000000000001", X, "Bureau", tkclass="254")
         | {"profiletype": "2"}, own_sub(U6, "SEP000000000002", Y)], now=0)
    labels = {X: "Bureau 20A", Z: "Nouveau nom"}  # both renamed in PDM
    plan = plan_of(rows, services, labels)
    assert [c.wanted.number for c in plan.update] == [X, Z] and [c.device for c in plan.rewrite] == ["SEP000000000001"]
    selection = choose(plan, services, labels=labels)
    assert what(selection) == {"adds": [], "updates": [Z], "phones": {"SEP000000000005": [(SUBSCRIBE, Z)]},
                               "removals": []}
    (hold,) = selection.held
    assert (hold.kind, hold.number, hold.service, hold.devices) == (
        UPDATE_SUBSCRIBED, X, U5, ("ADP000000000001", "SEP000000000001"))
    assert hold.line() == (f"{X}: service {U5[:8]} needs an update (name, ASCII name) and has 2 subscription rows, "
                           "not all in a phone's list (a new name is written only when every row is): "
                           f"held with {X}'s phone changes (each of its 2 subscribers may restart at once if it "
                           "is written)")
    assert selection.wanted == {Z: wanted_service(Z, "Nouveau nom", URL)}


def test_a_rename_of_a_service_listed_only_on_phones_goes_with_its_phones_copies_rewritten():
    """A test on CUCM 15 renamed a subscribed service and no phone restarted. So a rename goes
    when every row is in a phone's list, and each phone's copy is then rewritten (one write each)."""
    rows = [*on("SEP000000000001", X), *on("SEP000000000002", X), *on("SEP000000000003", X)]
    services = build_services(
        [own_row(U5, X, "Bureau")],
        [own_sub(U5, "SEP000000000001", X, "Bureau"), own_sub(U5, "SEP000000000002", X, "Bureau")], now=0)
    labels = {X: "Accueil"}
    plan = plan_of(rows, services, labels)
    assert [(c.wanted.number, c.fields) for c in plan.update] == [(X, ("name", "ASCII name"))]
    selection = choose(plan, services, labels=labels)
    assert what(selection) == {"adds": [], "updates": [X], "removals": [], "phones": {
        "SEP000000000001": [(REWRITE, X)], "SEP000000000002": [(REWRITE, X)], "SEP000000000003": [(SUBSCRIBE, X)]}}
    assert selection.held == () and selection.wanted == {X: wanted_service(X, "Accueil", URL)}


@pytest.mark.parametrize("row, why", [
    ({"button": "1"}, "a Service URL button"),
    ({"tkclass": "254", "profiletype": "1"}, "a device profile"),
    ({"tkclass": "254", "profiletype": "2"}, "an Autogenerated Profile"),
])
def test_a_rename_is_held_while_a_row_is_not_in_a_phones_list(row, why):
    rows = [*on("SEP000000000001", X)]
    device = "SEP000000000009" if row.get("button") else "UDP000000000009"
    services = build_services(
        [own_row(U5, X, "Bureau")],
        [own_sub(U5, "SEP000000000001", X, "Bureau"), own_sub(U5, device, X, "Bureau") | row], now=0)
    plan = plan_of(rows, services, {X: "Accueil"})
    selection = choose(plan, services, labels={X: "Accueil"})
    assert what(selection)["updates"] == [] and what(selection)["phones"] == {}, why
    assert [(h.kind, h.number) for h in selection.held if h.kind == UPDATE_SUBSCRIBED] == [(UPDATE_SUBSCRIBED, X)]
    assert "not all in a phone's list" in next(h.line() for h in selection.held if h.kind == UPDATE_SUBSCRIBED)


@pytest.mark.parametrize("label, edited, fields", [
    ("Bureau", {"enabled": "f"}, ("enabled",)),
    ("Bureau", {"description": "edited by hand"}, ("description",)),
    ("Accueil", {"enabled": "f"}, ("name", "ASCII name", "enabled")),
])
def test_any_other_update_of_a_subscribed_service_stays_held(label, edited, fields):
    rows = [*on("SEP000000000001", X)]
    services = build_services([own_row(U5, X, "Bureau") | edited],
                              [own_sub(U5, "SEP000000000001", X, "Bureau")], now=0)
    plan = plan_of(rows, services, {X: label})
    assert [c.fields for c in plan.update] == [fields]
    selection = choose(plan, services, labels={X: label})
    (hold,) = [h for h in selection.held if h.kind == UPDATE_SUBSCRIBED]
    assert hold.number == X and "not all in a phone's list" not in hold.line()
    assert what(selection)["updates"] == []


def removal_scene():
    """+33140000101 new on SEP…01 and SEP…02; +33140000555 renamed, without subscribers, on SEP…01;
    +33140000900 gone, with a row on SEP…01 and one on SEP…03."""
    rows = [*on("SEP000000000001", X, Z), *on("SEP000000000002", X)]
    services = build_services([own_row(U8, Z, "Ancien"), own_row(U6, Y)],
                              [own_sub(U6, "SEP000000000001", Y), own_sub(U6, "SEP000000000003", Y)], now=0)
    labels = {Z: "Nouveau"}
    return plan_of(rows, services, labels), services, labels


def test_with_devices_only_their_changes_go_with_the_adds_they_need_never_an_update_or_a_removal():
    plan, services, labels = removal_scene()
    selection = choose(plan, services, labels=labels, devices=["sep000000000001"])
    assert what(selection) == {"adds": [X], "updates": [],
                               "phones": {"SEP000000000001": [(SUBSCRIBE, X), (UNSUBSCRIBE, Y)]}, "removals": []}
    assert lines_of(selection) == [f"SEP000000000001: its service for {Z} needs an update, which a run limited to "
                                   "devices never sends"]
    assert selection.held[0].kind == NEEDS_UPDATE
    assert selection.again == ("SEP000000000001",)  # its +33140000555 waits for the update
    assert selection.devices == ("SEP000000000001",) and selection.left == 0
    whole = choose(plan, services, labels=labels)
    assert what(whole) == {"adds": [X], "updates": [Z],
                           "phones": {"SEP000000000001": [(SUBSCRIBE, X), (SUBSCRIBE, Z), (UNSUBSCRIBE, Y)],
                                      "SEP000000000002": [(SUBSCRIBE, X)], "SEP000000000003": [(UNSUBSCRIBE, Y)]},
                           "removals": [U6]}
    assert whole.held == () and whole.again == ()


def test_with_numbers_only_those_numbers_go_and_their_phones_that_restart_again_are_named():
    plan, services, labels = removal_scene()
    selection = choose(plan, services, labels=labels, numbers=[X])
    assert what(selection) == {"adds": [X], "updates": [],
                               "phones": {"SEP000000000001": [(SUBSCRIBE, X)], "SEP000000000002": [(SUBSCRIBE, X)]},
                               "removals": []}
    assert selection.again == ("SEP000000000001",) and selection.numbers == (X,) and selection.left == 0
    gone = choose(plan, services, labels=labels, numbers=[Y])
    assert what(gone) == {"adds": [], "updates": [], "removals": [U6],
                          "phones": {"SEP000000000001": [(UNSUBSCRIBE, Y)], "SEP000000000003": [(UNSUBSCRIBE, Y)]}}


def test_a_removal_goes_only_when_every_one_of_its_rows_goes_in_the_same_run():
    plan, services, labels = removal_scene()
    selection = choose(plan, services, holds_of(plan, changed={"SEP000000000003": {"parameters": 1}}), labels=labels)
    assert what(selection)["removals"] == [] and "SEP000000000003" not in what(selection)["phones"]
    assert lines_of(selection) == ["SEP000000000003: 1 service parameter row (an update would delete it)",
                                   f"service {U6[:8]}: 1 subscription remains: it is removed once it has none"]
    assert selection.held[1].kind == REMAIN and selection.held[1].number is None  # it holds the removal only
    # A Service URL button row is never unsubscribed: its service stays.
    buttons = build_services([own_row(U6, Y)], [own_sub(U6, "SEP000000000003", Y, button="2")], now=0)
    plan = plan_of(on("SEP000000000001", X), buttons)
    assert lines_of(choose(plan, buttons)) == [f"service {U6[:8]}: 1 subscription remains: it is removed once "
                                               "it has none"]


def test_a_device_left_out_has_every_change_held_and_its_numbers_services_still_go():
    """phones.line_services_excluded: SEP…01's subscriptions to +33140000101 (new) and +33140000555
    (renamed), and its unsubscription from +33140000900 (gone) are held, one hold for the device;
    the add and the update go all the same, and so do the other phones' changes. +33140000900's
    service keeps SEP…01's row, so its removal waits, and says why."""
    plan, services, labels = removal_scene()
    selection = choose(plan, services, labels=labels, excluded=("sep000000000001",))
    assert what(selection) == {"adds": [X], "updates": [Z],
                               "phones": {"SEP000000000002": [(SUBSCRIBE, X)], "SEP000000000003": [(UNSUBSCRIBE, Y)]},
                               "removals": []}
    assert lines_of(selection) == [
        "SEP000000000001: left out on System > Phone Settings",
        f"service {U6[:8]}: 1 subscription remains (1 on a device left out on System > Phone Settings): it is "
        "removed once it has none"]
    assert [h.kind for h in selection.held] == [LEFT_OUT, REMAIN] and selection.held[0].device == "SEP000000000001"
    assert selection.left == 0 and selection.again == ()
    # Two devices left out keep both rows: the removal says so; and a run limited to such a device
    # writes nothing, not even the add its subscription would need.
    both = choose(plan, services, labels=labels, excluded=("SEP000000000001", "SEP000000000003"))
    assert what(both)["removals"] == [] and set(what(both)["phones"]) == {"SEP000000000002"}
    assert lines_of(both)[-1] == (f"service {U6[:8]}: 2 subscriptions remain (2 on devices left out on System > "
                                  "Phone Settings): it is removed once it has none")
    scoped = choose(plan, services, labels=labels, devices=["SEP000000000001"], excluded=("SEP000000000001",))
    assert what(scoped) == {"adds": [], "updates": [], "phones": {}, "removals": []} and scoped.empty
    assert lines_of(scoped) == ["SEP000000000001: left out on System > Phone Settings"]
    # Nothing left out: the same plan writes it all.
    assert what(choose(plan, services, labels=labels))["removals"] == [U6]


def test_a_rewrite_of_a_device_left_out_is_held_too():
    rows = [*on("SEP000000000001", X), *on("SEP000000000002", X)]
    services = build_services([own_row(U5, X, "Bureau")],
                              [own_sub(U5, "SEP000000000001", X, "Ancien"), own_sub(U5, "SEP000000000002", X, "Ancien")],
                              now=0)
    plan = plan_of(rows, services, {X: "Bureau"})
    assert [c.device for c in plan.rewrite] == ["SEP000000000001", "SEP000000000002"]
    selection = choose(plan, services, labels={X: "Bureau"}, excluded=("SEP000000000002",))
    assert what(selection)["phones"] == {"SEP000000000001": [(REWRITE, X)]}
    assert lines_of(selection) == ["SEP000000000002: left out on System > Phone Settings"]


def test_the_first_phone_of_a_model_not_tried_goes_alone_with_the_add_it_needs():
    rows = [*on("SEP000000000001", X), *on("SEP000000000002", X), *on("SEP000000000003", X), *on("SEP000000000004", Y)]
    # A Self Care subscription of a 7925 does not make the model tried: only PDM's own writes do.
    services = build_services([service_row(U1, "Intercom", "http://x.test/i")],
                              [sub_row(U1, "SEP000000000009", model="Cisco 7925")], now=0)
    plan = plan_of(rows, services)
    sccp = {"model": "Cisco 7925", "protocol": "SCCP"}
    holds = holds_of(plan, changed={"SEP000000000002": sccp, "SEP000000000003": sccp})
    selection = choose(plan, services, holds, tried={("Cisco 8845", "SIP")})
    assert what(selection) == {"adds": [X], "updates": [], "phones": {"SEP000000000002": [(SUBSCRIBE, X)]},
                               "removals": []}
    assert selection.first == "SEP000000000002" and selection.left == 1 + 3  # +33140000900's add, 3 phones
    (restart,) = restart_list(selection)
    assert restart == Restart("SEP000000000002", "Cisco 7925", "SCCP", 40, ((SUBSCRIBE, X),), True, False)
    both = choose(plan, services, holds, tried=TRIED)
    assert both.first is None and both.writes() == 2 + 4 and both.left == 0


def test_a_device_left_out_never_takes_the_first_place_of_a_model_not_tried():
    """SEP…02, the first 7925 SCCP by name, is left out on System > Phone Settings: SEP…03 is the
    first of the model, written alone. With both 7925s left out, no phone is a first: the 8845s go
    together (their model is tried), and neither 7925 is written."""
    rows = [*on("SEP000000000001", X), *on("SEP000000000002", X), *on("SEP000000000003", X), *on("SEP000000000004", Y)]
    plan = plan_of(rows)
    sccp = {"model": "Cisco 7925", "protocol": "SCCP"}
    holds = holds_of(plan, changed={"SEP000000000002": sccp, "SEP000000000003": sccp})
    selection = choose(plan, NONE, holds, tried={("Cisco 8845", "SIP")}, excluded=("SEP000000000002",))
    assert what(selection) == {"adds": [X], "updates": [], "phones": {"SEP000000000003": [(SUBSCRIBE, X)]},
                               "removals": []}
    assert selection.first == "SEP000000000003" and lines_of(selection) == [
        "SEP000000000002: left out on System > Phone Settings"]
    both = choose(plan, NONE, holds, tried={("Cisco 8845", "SIP")},
                  excluded=("SEP000000000002", "SEP000000000003"))
    assert both.first is None and what(both) == {
        "adds": [X, Y], "updates": [], "phones": {"SEP000000000001": [(SUBSCRIBE, X)],
                                                  "SEP000000000004": [(SUBSCRIBE, Y)]}, "removals": []}
    assert [h.device for h in both.held] == ["SEP000000000002", "SEP000000000003"] and both.left == 0


def job_scene():
    rows = [*on("SEP000000000001", X), *on("SEP000000000002", Y), *on("SEP000000000004", W),
            *on("SEP000000000005", W), *on("SEP000000000006", V)]
    services = build_services(
        [own_row(U5, X, "Bureau"), own_row(U6, Y), own_row(U8, Z)],
        [own_sub(U5, "SEP000000000001", X, "Mon nom"),  # a Self Care name: rewritten
         own_sub(U6, "SEP000000000001", Y), own_sub(U6, "SEP000000000002", Y),  # SEP…01 lost +33140000900
         own_sub(U8, "SEP000000000003", Z)], now=0)  # +33140000555 gone
    labels = {X: "Bureau"}
    plan = plan_of(rows, services, labels)
    holds = holds_of(plan, changed={"SEP000000000004": {"model": "Cisco 7925", "protocol": "SCCP"}})
    return plan, services, labels, holds


def test_the_jobs_holds_keep_out_a_phone_whole_a_model_a_number_or_a_service():
    plan, services, labels, holds = job_scene()
    waiting = Hold("removal waiting", f"unsubscribe from {Y}: seen in 1 of 3 passes", device="SEP000000000001",
                   number=Y, service=U6)
    model = Hold("model waiting", "first Cisco 7925 SCCP written: SEP000000000044; check its screen, then Start",
                 model="Cisco 7925", protocol="SCCP")
    host = Hold("other host", "its service points to another host", number=V)
    removal = Hold("removal waiting", "remove: seen in 2 of 3 passes", service=U8)
    stale = Hold("fault", "updatePhone refused", device="SEP000000000099")  # nothing of it is planned now
    selection = choose(plan, services, holds, labels=labels, held=[waiting, model, host, removal, stale])
    # SEP…03's row of +33140000555's service waits with its removal.
    assert what(selection) == {"adds": [W], "updates": [], "removals": [],
                               "phones": {"SEP000000000005": [(SUBSCRIBE, W)]}}
    assert selection.held == (host, model, waiting, removal)  # by subject; the one that held nothing is not listed
    assert lines_of(selection) == [
        f"{V}: its service points to another host",
        "Cisco 7925 SCCP: first Cisco 7925 SCCP written: SEP000000000044; check its screen, then Start",
        f"SEP000000000001: unsubscribe from {Y}: seen in 1 of 3 passes",  # its rewrite of +33140000101 waits too
        f"service {U8[:8]}: remove: seen in 2 of 3 passes"]
    alone = choose(plan, services, holds, labels=labels)
    assert what(alone)["phones"]["SEP000000000001"] == [(REWRITE, X), (UNSUBSCRIBE, Y)]  # one write, one restart
    assert what(alone)["removals"] == [U8]


def test_a_service_removal_waiting_holds_every_phone_of_its_rows_whole():
    """A number missing from one read (a mask being edited) gives a removal of its service with all
    its rows: while the removal waits for its 3 passes, none of its phones is unsubscribed, and a
    phone with another change waits whole, so it later restarts once."""
    rows = [*on("SEP000000000001", X), *on("SEP000000000004", W)]
    services = build_services(
        [own_row(U5, X, "Bureau"), own_row(U8, Z)],
        [own_sub(U5, "SEP000000000001", X, "Mon nom"), own_sub(U8, "SEP000000000001", Z),
         own_sub(U8, "SEP000000000002", Z), own_sub(U8, "SEP000000000003", Z)], now=0)
    labels = {X: "Bureau"}
    plan = plan_of(rows, services, labels)
    (removal,) = plan.remove
    assert removal.service.uuid == U8 and len(removal.devices) == 3
    whole = choose(plan, services, labels=labels)
    assert what(whole)["phones"]["SEP000000000001"] == [(REWRITE, X), (UNSUBSCRIBE, Z)]
    assert what(whole)["removals"] == [U8]
    for kind, reason in (("removal waiting", "remove: seen in 1 of 3 passes"), ("fault", "removal refused")):
        hold = Hold(kind, reason, service=U8)
        selection = choose(plan, services, labels=labels, held=[hold])
        assert what(selection) == {"adds": [W], "updates": [], "removals": [],
                                   "phones": {"SEP000000000004": [(SUBSCRIBE, W)]}}
        assert selection.held == (hold,) and selection.again == ()  # no "N subscriptions remain": it waits whole
        assert selection.left == 0


def test_a_service_hold_on_an_update_holds_its_number_whole():
    rows = [*on("SEP000000000001", Z)]
    services = build_services([own_row(U8, Z, "Ancien")], [], now=0)
    labels = {Z: "Nouveau"}
    plan = plan_of(rows, services, labels)
    fault = Hold("fault", "updateIpPhoneServices refused", service=U8)
    selection = choose(plan, services, labels=labels, held=[fault])
    assert selection.empty and selection.held == (fault,) and selection.left == 0


def test_the_plans_own_holds_are_listed_with_no_service_name():
    named = own_row(U7, X, "Élodie Cœur") | {"description": lineservices.service_description(Y),
                                               "url": "http://10.0.0.5/edited"}  # edited by hand
    services = build_services([named], [], now=0)
    rows = [*on("SEP000000000001", Y), line("SEP000000000002", "\\" + X, devicepkid="not-a-pkid")]
    plan = plan_of(rows, services)
    assert plan.no_pkid == ("SEP000000000002",) and set(plan.held_adds) == {Y}
    selection = choose(plan, services)
    assert what(selection) == {"adds": [X], "updates": [], "phones": {}, "removals": []}  # its phone gets no change
    assert lines_of(selection) == [
        f"{Y}: no service added while service {U7[:8]} has PDM's description for it: correct or delete it in "
        "CUCM first",
        "SEP000000000002: CUCM gave no pkid of the usual form for it, or two different ones: it gets no change"]
    assert [h.kind for h in selection.held] == [DESCRIBED, NO_PKID]
    assert lines_of(choose(plan, services, numbers=[X])) == [
        "SEP000000000002: CUCM gave no pkid of the usual form for it, or two different ones: it gets no change"]
    assert choose(plan, services, devices=["SEP000000000001"]).held[0].kind == DESCRIBED


def many_numbers(count, phones, first=0):
    """`count` numbers, each new, on `phones` phones of its own: an add and `phones` writes each."""
    return [r for i in range(first, first + count) for j in range(phones) for r in on(f"SEP{i:03d}{j:09d}", number(i))]


def test_the_cap_takes_whole_numbers_in_sorted_order_the_same_every_time():
    plan = plan_of(many_numbers(6, 9))
    assert plan.writes() == 60
    selection = choose(plan)
    assert what(selection)["adds"] == [number(i) for i in range(5)] and len(selection.phones) == 45
    assert selection.writes() == 50 and selection.left == 10
    shuffled = replace(plan, add=plan.add[::-1], subscribe=tuple(random.Random(3).sample(plan.subscribe,
                                                                                         len(plan.subscribe))))
    assert choose(shuffled) == selection and digest(choose(shuffled)) == digest(selection)


def test_the_cap_never_cuts_a_number_after_another_and_cuts_a_first_one_by_device_name():
    halves = choose(plan_of(many_numbers(2, 29)))  # 30 writes each
    assert halves.writes() == 30 and halves.left == 30 and what(halves)["adds"] == [number(0)]
    one = choose(plan_of(many_numbers(1, 59)))  # 60 writes, one number
    assert one.writes() == 50 and one.left == 10 and what(one)["adds"] == [number(0)]
    assert [p.device for p in one.phones] == [f"SEP000{j:09d}" for j in range(49)]


def test_a_phone_two_numbers_bring_is_written_once_and_counted_once():
    rows = [*many_numbers(1, 5), *many_numbers(1, 4, first=1), line("SEP000000000004", "\\" + number(1), index=2)]
    plan = plan_of(rows)
    selection = choose(plan, cap=11)
    assert selection.writes() == 2 + 9 and selection.left == 0
    assert what(selection)["phones"]["SEP000000000004"] == [(SUBSCRIBE, number(0)), (SUBSCRIBE, number(1))]
    # The second number would go over: its other phones wait, but SEP…04 goes whole, with the add it needs.
    cut = choose(plan, cap=10)
    assert cut.writes() == 2 + 5 and cut.left == 4 and cut.again == ()
    assert what(cut)["adds"] == [number(0), number(1)]
    assert what(cut)["phones"]["SEP000000000004"] == [(SUBSCRIBE, number(0)), (SUBSCRIBE, number(1))]


def without(plan, selection):
    """The plan once the selection's writes are done (the next run's or pass's plan, near enough)."""
    done = {(c.number, c.key) for p in selection.phones for _, c in p.changes()}
    added = {c.wanted.number for c in selection.adds}
    return replace(plan, add=tuple(c for c in plan.add if c.wanted.number not in added),
                   subscribe=tuple(c for c in plan.subscribe if (c.number, c.key) not in done))


def test_a_phone_with_lines_far_apart_goes_whole_in_one_pass_never_once_per_batch():
    """3.6, 3.18: a job's chained passes never restart a phone again for its other numbers. A
    3-line phone on numbers 0, 20 and 39 goes with number 0, with the adds of 20 and 39."""
    shared = "SEP0FFFFFFFFFFF"
    rows = [*many_numbers(40, 1), *on(shared, number(0), number(20), number(39))]
    plan = plan_of(rows)
    assert plan.writes() == 40 + 40 + 1
    first = choose(plan)
    assert first.writes() == 50 and first.again == ()
    assert what(first)["phones"][shared] == [(SUBSCRIBE, number(0)), (SUBSCRIBE, number(20)), (SUBSCRIBE, number(39))]
    assert what(first)["adds"] == sorted([number(i) for i in range(24)] + [number(39)])
    passes, rest = [first], without(plan, first)
    while rest.writes():
        passes.append(choose(rest))
        rest = without(rest, passes[-1])
    assert [s.writes() for s in passes] == [50, 31]
    assert [s for s in passes if shared in what(s)["phones"]] == [first]
    written = [p.key for s in passes for p in s.phones]
    assert len(written) == len(set(written)) == 41  # each phone in one pass only


def test_a_first_number_bigger_than_the_cap_is_cut_by_phone_each_whole_with_the_adds_it_needs():
    rows = [*many_numbers(1, 59), line("SEP000000000003", "\\" + number(5), index=2), *many_numbers(1, 2, first=5)]
    plan = plan_of(rows)
    cut = choose(plan)
    assert what(cut)["adds"] == [number(0), number(5)] and cut.writes() == 50 and cut.again == ()
    assert what(cut)["phones"]["SEP000000000003"] == [(SUBSCRIBE, number(0)), (SUBSCRIBE, number(5))]
    assert [p.device for p in cut.phones] == [f"SEP000{j:09d}" for j in range(48)]


def test_the_default_cap_is_the_planners(monkeypatch):
    monkeypatch.setattr(lineservices, "MAX_WRITES_PER_PASS", 3)
    selection = choose(plan_of(many_numbers(2, 2)))
    assert selection.writes() == 3 and selection.left == 3


# ----- The digest -----------------------------------------------------------------------------


def digest_scene(labels=None, pkid=device_pkid):
    """Changes of every kind; `pkid` gives each device's pkid, the same in every query."""
    rows = [line(d, "\\" + n, index=i, devicepkid=pkid(d))
            for d, numbers in (("SEP000000000001", (X, Z)), ("SEP000000000002", (X,)))
            for i, n in enumerate(numbers, 1)]
    subs = [own_sub(U5, "SEP000000000002", X, "Mon nom"), own_sub(U6, "SEP000000000001", Y)]
    services = build_services([own_row(U5, X, "Bureau"), own_row(U6, Y)],
                              [s | {"devicepkid": pkid(s["devicename"])} for s in subs], now=0)
    labels = {X: "Bureau"} if labels is None else labels
    plan = plan_of(rows, services, labels)
    return choose(plan, services, labels=labels)


def test_the_digest_is_12_hex_characters_of_what_is_written_and_of_the_scope():
    selection = digest_scene()
    assert what(selection)["phones"] == {"SEP000000000001": [(SUBSCRIBE, X), (SUBSCRIBE, Z), (UNSUBSCRIBE, Y)],
                                         "SEP000000000002": [(REWRITE, X)]}
    found = digest(selection)
    assert re.fullmatch(r"[0-9a-f]{12}", found) and digest(digest_scene()) == found
    assert digest(digest_scene({X: "Bureau 2"})) != found  # another wanted name (and an update)
    assert digest(replace(selection, numbers=(X,))) != found and digest(replace(selection, devices=("SEP1",))) != found
    assert digest(replace(selection, phones=selection.phones[:1])) != found
    renamed = replace(selection, wanted={**selection.wanted, Z: replace(selection.wanted[Z], ascii_name="Autre")})
    assert digest(renamed) != found


def test_the_digest_leaves_pkids_out():
    # Each scene reads new subscription pkids (sub_row's counter); this one gives the devices others too.
    assert digest(digest_scene(pkid=lambda d: str(uuid.uuid5(uuid.NAMESPACE_DNS, d)))) == digest(digest_scene())


def test_an_updates_fields_are_in_its_digest():
    services = build_services([own_row(U8, Z, "Ancien")], [], now=0)
    plan = plan_of(on("SEP000000000001", Z), services, {Z: "Nouveau"})
    selection = choose(plan, services, labels={Z: "Nouveau"})
    (update,) = selection.updates
    assert update.fields == ("name", "ASCII name")
    more = replace(selection, updates=(replace(update, fields=("name", "ASCII name", "description")),))
    assert digest(more) != digest(selection)


# ----- A phone's new list ---------------------------------------------------------------------

MENU = "http://svc.example.net/pdm/phone/menu?name=#DEVICENAME#"
SHARED = "http://svc.example.net/pdm/phone/dir?d=h3n8p5v2wx7c&name=#DEVICENAME#"
LINE5 = line_service_url(URL, X)


def entry(uuid_, name, url=MENU, service=None, ascii="", button=0, label=""):
    return PhoneEntry(uuid_, service or name, name, url, button, label, ascii)


def test_the_new_list_keeps_every_entry_as_read_and_changes_only_the_planned_ones():
    read = (entry(U1, "Annuaires", ascii="Annuaires"), entry(U5, "Essai abonnement", LINE5 + "&t=1", "Bureau"),
            entry(U2, "VisualVoiceMail", "Application:Cisco/VisualVoiceMail"), entry(U6, Y, line_service_url(URL, Y)),
            entry(U3, "Fournisseurs", SHARED, ascii="Fournisseurs"))
    rewrite = Copy(U5, "Bureau", "Bureau", LINE5, "Bureau")
    new_one = Copy(U7, "Accueil", "Accueil", line_service_url(URL, Z), "Accueil")
    work = (EntryChange(REWRITE, U5, rewrite), EntryChange(UNSUBSCRIBE, U6), EntryChange(SUBSCRIBE, U7, new_one))
    new = build_list(read, work)
    assert new == (read[0], PhoneEntry(U5, "Bureau", "Bureau", LINE5, 0, "", "Bureau"), read[2], read[4],
                   PhoneEntry(U7, "Accueil", "Accueil", line_service_url(URL, Z), 0, "", "Accueil"))
    assert list_invariant_ok(read, new, work)
    assert build_list(read, ()) == read and list_invariant_ok(read, read, ())


@pytest.mark.parametrize("work, error", [
    pytest.param([EntryChange(UNSUBSCRIBE, U7)], "has 0 time", id="unsubscribe-absent"),
    pytest.param([EntryChange(REWRITE, U7, Copy(U7, "a", "a", MENU))], "has 0 time", id="rewrite-absent"),
    pytest.param([EntryChange(SUBSCRIBE, U1, Copy(U1, "a", "a", MENU))], "has 1 time", id="subscribe-present"),
    pytest.param([EntryChange(UNSUBSCRIBE, U1), EntryChange(REWRITE, U1, Copy(U1, "a", "a", MENU))], "two changes",
                 id="two-changes"),
    pytest.param([EntryChange(REWRITE, U1)], "cannot be made", id="no-copy"),
    pytest.param([EntryChange(REWRITE, U1, Copy(U2, "a", "a", MENU))], "cannot be made", id="other-copy"),
    pytest.param([EntryChange("replace", U1)], "cannot be made", id="unknown-op"),
    pytest.param([EntryChange(UNSUBSCRIBE, U4)], "has 2 time", id="listed-twice"),
])
def test_a_change_that_does_not_fit_the_list_as_read_is_a_bug(work, error):
    read = (entry(U1, "Annuaires"), entry(U4, "Bureau"), entry(U4, "Bureau 2"), entry(U7, "Bouton", button=2))
    with pytest.raises(ListError, match=error):
        build_list(read, work)


def test_the_phones_changes_take_the_copies_read_back_and_the_added_services_uuid():
    phone = PhoneWork("SEP000000000001", P1, "Cisco 8845", "SIP",
                      subscribe=(SubscriptionChange(Z, "SEP000000000001", False, None, device_pkid=P1),),
                      unsubscribe=(SubscriptionChange(Y, "SEP000000000001", False, U6, "s1", device_pkid=P1),),
                      rewrite=(SubscriptionChange(X, "SEP000000000001", False, U5, "s2", device_pkid=P1),))
    copies = {X: copy_for(U5, "Bureau", LINE5, wanted_service(X, "Bureau", URL)),
              Z: copy_for(U7, Z, line_service_url(URL, Z), wanted_service(Z, None, URL))}
    assert copies[X] == Copy(U5, "Bureau", "Bureau", LINE5, "Bureau")
    assert entry_changes(phone, copies) == (EntryChange(REWRITE, U5, copies[X]), EntryChange(SUBSCRIBE, U7, copies[Z]),
                                            EntryChange(UNSUBSCRIBE, U6))  # by number
    with pytest.raises(ValueError, match="not as wanted"):
        entry_changes(phone, {X: copies[X]})
    with pytest.raises(ValueError, match="is of service"):
        entry_changes(phone, {**copies, X: replace(copies[X], uuid=U8)})


def test_an_added_services_uuid_is_kept_as_getphone_gives_it_so_the_lists_compare():
    """addIpPhoneServices returns "{UPPER}"; getPhone's entries have lower case without braces. The new
    list must hold the second form, or the after-check would see a difference after the write, and a
    service the phone lists already would not be seen as such."""
    wanted = wanted_service(Z, None, URL)
    copy = copy_for("{" + U7.upper() + "}", Z, line_service_url(URL, Z), wanted)
    assert copy.uuid == U7
    read = (entry(U1, "Annuaires"),)
    work = (EntryChange(SUBSCRIBE, copy.uuid, copy),)
    new = build_list(read, work)
    assert new[-1].uuid == U7 and list_invariant_ok(read, new, work)
    for bad in ("", "803576ce", "x' OR '1'='1"):
        with pytest.raises(ValueError, match="not a pkid"):
            copy_for(bad, Z, line_service_url(URL, Z), wanted)
    upper = replace(copy, uuid=U1.upper())  # the phone lists U1 already: in another form, not seen as such
    with pytest.raises(ListError, match="not in the form"):
        build_list(read, [EntryChange(SUBSCRIBE, U1.upper(), upper)])
    added = read + (PhoneEntry(U1.upper(), upper.service_name, upper.name, upper.url, 0, "", upper.ascii),)
    assert not list_invariant_ok(read, added, [EntryChange(SUBSCRIBE, U1.upper(), upper)])


def mutations(chance, read, new, uuids):
    """Lists that differ from `new` in one way each (some may not differ: the caller skips those)."""
    new = list(new)
    found = [new + [PhoneEntry(chance.choice(uuids), "Intercom", "Intercom", "http://x.test/i", 0)], list(read)]
    if not new:
        return found
    i = chance.randrange(len(new))
    found += [new[:i] + new[i + 1:], new + [new[i]], new[:i] + [new[i]] + new[i:]]
    for name, value in (("name", "Autre nom"), ("url", "http://other.test/x"), ("ascii", "Autre"),
                        ("service_name", "Autre service"), ("label", "Dir"), ("button", 4),
                        ("uuid", chance.choice(uuids)), ("uuid", None)):
        found.append(new[:i] + [replace(new[i], **{name: value})] + new[i + 1:])
    j = chance.randrange(len(new))
    swapped = new[:]
    swapped[i], swapped[j] = swapped[j], swapped[i]
    found.append(swapped)
    return found


def test_seeded_random_the_invariant_accepts_every_list_build_list_makes_and_refuses_any_other_change():
    chance = random.Random(41)
    uuids = [str(uuid.UUID(int=chance.getrandbits(128))) for _ in range(8)]
    names = ["Annuaires", "Test commun", "+33199001899", "Bureau & Cie", "Vérif abonnement", "x" * 32]
    urls = [MENU, SHARED, LINE5, LINE5 + "&t=1", "http://vm.test/vvm"]
    asciis = ["", "Annuaires", "Bureau & Cie"]

    def an_entry(u, button=0):
        return PhoneEntry(u, chance.choice(names), chance.choice(names), chance.choice(urls), button,
                          "" if button == 0 else chance.choice(["", "Dir"]), chance.choice(asciis))

    def a_copy(u):
        return Copy(u, chance.choice(names), chance.choice(names), chance.choice(urls), chance.choice(asciis))

    refused = Counter()
    for _ in range(600):
        listed = chance.sample(uuids, chance.randint(0, 6))
        read = [an_entry(u) for u in listed] + [an_entry(chance.choice(uuids), chance.randint(1, 3))
                                                for _ in range(chance.randint(0, 1))]
        chance.shuffle(read)
        work = []
        for u in listed:
            op = chance.choice([None, None, UNSUBSCRIBE, REWRITE])
            if op is not None:
                work.append(EntryChange(op, u, None if op == UNSUBSCRIBE else a_copy(u)))
        work += [EntryChange(SUBSCRIBE, u, a_copy(u))
                 for u in chance.sample([u for u in uuids if u not in listed], chance.randint(0, 2))]
        chance.shuffle(work)
        new = build_list(read, work)
        assert list_invariant_ok(read, new, work), (read, work)
        for mutated in mutations(chance, read, new, uuids):
            if mutated != list(new):
                assert not list_invariant_ok(read, mutated, work), (read, work, mutated)
                refused[len(mutated) - len(new)] += 1
    assert sum(refused.values()) > 4000 and set(refused) >= {-1, 0, 1}


def test_the_invariant_refuses_work_that_is_not_one_change_per_service():
    read = (entry(U1, "Annuaires"),)
    copy = Copy(U1, "Annuaires", "Autre", MENU)
    new = (replace(read[0], name="Autre"),)
    assert list_invariant_ok(read, new, [EntryChange(REWRITE, U1, copy)])
    assert not list_invariant_ok(read, new, [EntryChange(REWRITE, U1, copy)] * 2)
    assert not list_invariant_ok(read, new, [EntryChange("replace", U1, copy)])
    assert not list_invariant_ok(read, new, [EntryChange(REWRITE, U1)])  # no copy
    added = Copy(U2, "B", "B", MENU)
    two = read + (PhoneEntry(U2, "B", "B", MENU, 0), PhoneEntry(U2, "B", "B", MENU, 0))
    assert not list_invariant_ok(read, two, [EntryChange(SUBSCRIBE, U2, added)] * 2)
    # A service listed twice, unsubscribed twice: build_list refuses it, and so does the invariant.
    twice = (entry(U1, "Annuaires"), entry(U4, "Bureau"), entry(U4, "Bureau 2"))
    with pytest.raises(ListError, match="two changes"):
        build_list(twice, [EntryChange(UNSUBSCRIBE, U4)] * 2)
    assert not list_invariant_ok(twice, twice[:1], [EntryChange(UNSUBSCRIBE, U4)] * 2)
    assert not list_invariant_ok(read, (), [EntryChange(UNSUBSCRIBE, U1), EntryChange(REWRITE, U1, copy)])


# ----- Checks before a write ----------------------------------------------------------------


@pytest.mark.parametrize("bad, kind, reason", [
    (entry(None, "Annuaires"), ENTRY, "entry 2 has no service uuid of the usual form"),
    (entry("803576ce", "Annuaires"), ENTRY, "entry 2 has no service uuid of the usual form"),
    (entry(U2, " "), ENTRY, f"entry 2 (service {U2[:8]}) has an empty name or URL"),
    (entry(U2, "VisualVoiceMail", url=""), ENTRY, f"entry 2 (service {U2[:8]}) has an empty name or URL"),
    (entry(U2, "Bouton", button=3), BUTTONS,
     f"entry 2 (service {U2[:8]}) is a Service URL button: a round trip of buttons is untested"),
    (entry(U2, "Bouton", button=None), BUTTONS,
     f"entry 2 (service {U2[:8]}) is a Service URL button: a round trip of buttons is untested"),
    (entry(U2, "Libellé", label="Directory"), BUTTONS,
     f"entry 2 (service {U2[:8]}) is a Service URL button: a round trip of buttons is untested"),
    (entry(U1.upper(), "Annuaires bis"), DUPLICATE, f"service {U1[:8]} is listed twice"),
])
def test_what_in_getphones_list_holds_the_phone(bad, kind, reason):
    hold = entry_hold("SEP000000000001", [entry(U1, "Annuaires"), bad])
    assert (hold.kind, hold.reason, hold.device) == (kind, reason, "SEP000000000001")
    assert entry_hold("SEP000000000001", [entry(U1, "Annuaires"), entry(U2, "VisualVoiceMail")]) is None
    assert entry_hold("SEP000000000001", []) is None  # an empty list read is not a hold here: body_problem says so


def test_stale_copies_hold_the_phone_unless_the_plan_rewrites_or_removes_them():
    services = build_services([
        service_row(U1, "Annuaires", MENU), service_row(U2, "Accueil", "http://svc.example.net/pdm/phone/menu"),
        service_row(U3, "Élodie Cœur", SHARED), own_row(U5, X, "Bureau"), own_row(U6, Y)], [], now=0).by_uuid
    read = [entry(U1, "Annuaires"),  # current
            entry(U2, "Accueil", "http://svc.example.net/pdm/phone/menu?x=1"),  # its template and parameters
            entry(U3, "Élodie Cœur", "http://old.example.net/pdm/phone/dir?d=h3n8p5v2wx7c"),  # stale: holds
            entry(U4, "Inconnu", MENU),  # not among the services read: holds
            entry(U5, "Mon nom", "http://old/x"),  # stale, but rewritten
            entry(U6, Y, "http://old/y"),  # stale, but unsubscribed
            entry(U1, "Bouton", "http://old/z", button=2)]  # a button entry the work does not cover: holds
    work = [EntryChange(REWRITE, U5, Copy(U5, "Bureau", "Bureau", LINE5)), EntryChange(UNSUBSCRIBE, U6),
            EntryChange(SUBSCRIBE, U7, Copy(U7, "a", "a", MENU))]
    stale = stale_entries(read, services, work)
    assert stale == (read[2], read[3], read[6])
    assert [stale_hold("SEP000000000001", e, services).line() for e in stale[:2]] == [
        f"SEP000000000001: stale copy of service {U3[:8]}: Update Subscriptions on it in CUCM first",
        f"SEP000000000001: service {U4[:8]} is not among the services read"]
    assert {stale_hold("SEP000000000001", e, services).kind for e in stale} == {STALE}
    assert stale_entries(read[:2], services, ()) == ()


@pytest.mark.parametrize("bad, reason", [
    (entry(None, "A"), "entry 2 has no service uuid of the usual form"),
    (entry(U2, "", MENU), "entry 2 has an empty element"),
    (entry(U2, "A", "  "), "entry 2 has an empty element"),
    (entry(U2, "A", service=" "), "entry 2 has an empty element"),
    (entry(U2, "A", ascii=" "), "entry 2 has a blank ASCII name"),
    (entry(U2, 'a xsi:nil="true"'), "entry 2 holds xsi:nil"),
    (entry(U2, "A", ascii="xsi:nil"), "entry 2 holds xsi:nil"),
    (entry(U2, "A", button=1), "entry 2 is a Service URL button"),
    (entry(U2, "A", button=None), "entry 2 is a Service URL button"),
    (entry(U2, "A", label="Directory"), "entry 2 is a Service URL button"),
    (entry(U1, "A"), f"service {U1[:8]} is in the list twice"),
    # A control character (C0, DEL, C1), in any entry's text: a label set from the command line can hold one.
    (entry(U2, "Bureau\x01"), "entry 2 has a control character"),
    (entry(U2, "Bu\treau"), "entry 2 has a control character"),
    (entry(U2, "A", service="Bureau\n"), "entry 2 has a control character"),
    (entry(U2, "A", ascii="Bureau\x7f"), "entry 2 has a control character"),
    (entry(U2, "Bureau\x9c"), "entry 2 has a control character"),
    (entry(U2, "A", MENU + "\x00"), "entry 2 has a control character"),
])
def test_a_list_that_must_not_be_sent(bad, reason):
    assert body_problem([entry(U1, "Annuaires"), bad]) == reason
    assert not body_ok([entry(U1, "Annuaires"), bad])


def test_an_empty_list_is_never_sent_and_names_are_measured_only_where_pdm_writes_them():
    assert body_problem([]) == "the list would be empty: an empty <services> is never sent"
    long = [entry(U1, "x" * 40), entry(U5, "Bureau", ascii="Bureau")]  # as read: sent back as it is
    assert body_ok(long) and body_ok(long, written={U5})
    assert body_problem(long, written={U1}) == "entry 1 has a name of more than 32 characters"
    assert body_problem([entry(U5, "Bureau", ascii="y" * 33)], written={U5}) == (
        "entry 1 has a name of more than 32 characters")
    assert body_ok([entry(U5, "x" * 32, ascii="y" * 32)], written={U5})
    # The services written are measured whatever form their uuid is given in (an add returns "{UPPER}").
    assert body_problem(long, written={"{" + U1.upper() + "}"}) == "entry 1 has a name of more than 32 characters"


UPDATED = ('<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
           '<ns:updatePhoneResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0"><return>{0D3F0000-1111-2222-3333-'
           '444455556666}</return></ns:updatePhoneResponse></soapenv:Body></soapenv:Envelope>').encode()


def test_seeded_random_a_list_body_ok_accepts_is_one_the_builder_sends_and_none_it_refuses():
    chance = random.Random(53)
    blank = ["", " ", " \t ", "xsi:nil", 'a xsi:nil="true"']
    pools = {
        "uuid": ([U1, U2, U5, U6, U5.upper(), "{" + U6.upper() + "}"], [None, "", "803576ce", "{}"]),
        "service_name": (["Annuaires", "+33199001899", "Intercom Calls", "Bureau & Cie", " padded "], blank),
        "name": (["Annuaires", 'Le "bon" <répertoire>', "Vérif abonnement", "x" * 32, "y" * 33, "a&b"],
                 blank + ["Bureau\x7f", "a\x01b", "Bureau\x9c"]),
        "url": ([MENU, SHARED, LINE5 + "&t=1", "http://vm.test/vvm?a=1&b=<2>"], blank),
        "button": ([0], [1, 2, None]),
        "label": ([""], ["Directory", " ", "xsi:nil"]),
        "ascii": (["", "", "Test commun", "Bureau & Cie", "z" * 33], [" ", "\t", "xsi:nil"]),
    }

    def pick(name):
        good, bad = pools[name]
        return chance.choice(good if chance.random() < 0.9 else bad)

    posts = []
    counts = Counter()

    async def go():
        async with AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(
                lambda request: posts.append(request) or httpx.Response(200, content=UPDATED))) as axl:
            for _ in range(800):
                entries = [PhoneEntry(**{f: pick(f) for f in pools}) for _ in range(chance.randint(0, 4))]
                written = set(chance.sample([U1, U2, U5, U6], chance.randint(0, 4)))
                before = len(posts)
                try:
                    await axl.update_phone_services("SEP000000000001", entries)
                    sent = True
                except ValueError:
                    sent = False
                assert len(posts) == before + sent
                problem = body_problem(entries, written)
                if not sent:
                    assert problem is not None, entries  # body_ok never passes a list the builder refuses
                    counts["refused"] += 1
                elif problem is None:
                    counts["ok"] += 1
                else:  # only what the builder does not check: a service twice, a name too long that PDM
                    # writes, a control character
                    assert any(why in problem for why in ("twice", "more than 32", "control character")), (
                        problem, entries)
                    counts["stricter"] += 1

    asyncio.run(go())
    assert min(counts["refused"], counts["ok"], counts["stricter"]) > 30, counts


# ----- The restart list ---------------------------------------------------------------------


def test_the_restart_list_names_each_phone_with_its_model_protocol_downtime_and_why():
    rows = [*on("SEP000000000001", X, Y), *on("SEP000000000002", X), *on("SEP000000000003", Y)]
    services = build_services([own_row(U6, Y)], [own_sub(U6, "SEP000000000004", Y)], now=0)
    plan = plan_of(rows, services)
    holds = holds_of(plan, changed={"SEP000000000002": {"model": "Cisco 7925", "protocol": "SCCP"},
                                    "SEP000000000003": {"model": "Cisco 7975", "protocol": "MGCP"}})
    tried = TRIED | {("Cisco 7975", "MGCP")}
    selection = choose(plan, services, holds, tried=tried, numbers=[X])
    assert restart_list(selection) == (
        Restart("SEP000000000001", "Cisco 8845", "SIP", 10, ((SUBSCRIBE, X),), False, True),  # again for +33140000900
        Restart("SEP000000000002", "Cisco 7925", "SCCP", 40, ((SUBSCRIBE, X),), False, False))
    restarts = restart_list(choose(plan, services, holds, tried=tried))
    assert [(r.device, r.changes, r.downtime) for r in restarts] == [
        ("SEP000000000001", ((SUBSCRIBE, X), (SUBSCRIBE, Y)), 10), ("SEP000000000002", ((SUBSCRIBE, X),), 40),
        ("SEP000000000003", ((SUBSCRIBE, Y),), None), ("SEP000000000004", ((UNSUBSCRIBE, Y),), 10)]
    assert (usual_downtime("sip"), usual_downtime(None)) == (10, None)


# ----- No label, no service name, no copy name in a reason ------------------------------------


def test_no_reason_holds_a_label_a_service_name_or_a_copy_name():
    """Directories named after people; their services named after them; Self Care copy names: the holds'
    reasons name devices, numbers and 8-character uuids only, so the job may store, show and log them."""
    private = ["Élodie Cœur", "Jean Dupont", "Marie Curie", "Mon répertoire", "Ancien nom", "Copie Self Care"]
    rows = [*on("SEP000000000001", X), *on("SEP000000000002", Z), *on("SEP000000000003", W), *on("SEP000000000005", W)]
    services = build_services(
        [own_row(U5, X, "Élodie Cœur"), own_row(U6, Y, "Jean Dupont"), own_row(U8, Z, "Ancien nom"),
         own_row(U7, W, "Mon répertoire") | {"url": "http://10.0.0.5/edited",
                                             "description": lineservices.service_description(V)}],
        [own_sub(U5, "SEP000000000001", X, "Copie Self Care"),
         own_sub(U5, "UDP000000000001", X, "Copie Self Care", tkclass="254") | {"profiletype": "1"},
         own_sub(U6, "SEP000000000004", Y, "Jean Dupont"),
         own_sub(U6, "SEP000000000009", Y, "Jean Dupont", button="1")], now=0)
    labels = {X: "Marie Curie", Z: "Élodie Cœur", V: "Jean Dupont"}
    rows += on("SEP000000000006", V)
    plan = plan_of(rows, services, labels)
    holds = holds_of(plan, changed={"SEP000000000005": {"parameters": 1}, "SEP000000000006": {"logins": 1}})
    selection = choose(plan, services, holds, labels=labels)
    assert {h.kind for h in selection.held} >= {UPDATE_SUBSCRIBED, REMAIN, PARAMETERS, DESCRIBED}
    texts = lines_of(selection) + [h.reason for h in selection.held]
    by_uuid = build_services([service_row(U3, "Élodie Cœur", SHARED)], [], now=0).by_uuid
    texts.append(stale_hold("SEP000000000001", entry(U3, "Copie Self Care", "http://old/x"), by_uuid).line())
    texts.append(entry_hold("SEP000000000001", [entry(U3, "Jean Dupont"), entry(U3, "Marie Curie")]).line())
    texts.append(body_problem([entry(U3, "Jean Dupont"), entry(U3, "Marie Curie")]) or "")
    texts.append(body_problem([entry(U3, "Jean Dupont " * 4)], written={U3}) or "")
    for text in texts:
        assert not any(name.casefold() in text.casefold() for name in private), text


# ----- PhoneAxl: a fake CUCM for the engine ----------------------------------------------------

SOAP_NS = "{http://schemas.xmlsoap.org/soap/envelope/}"
WRITE_OPERATIONS = ("addIpPhoneServices", "updateIpPhoneServices", "removeIpPhoneServices", "updatePhone")
EMPTY_ELEMENT = re.compile(r"<([\w:]+)(\s[^>]*)?/>|<([\w:]+)(\s[^>]*)?>\s*</\3>")
SERVICE_COLUMNS = ("pkid", "name", "asciiname", "url", "secureurl", "enabled", "enterprise", "servicetype", "category",
                   "priority", "description")
RATE_TEXT = "AXL Exceeded allowed rate for Reporting: retry later"
ENTITIES = b'<!DOCTYPE r [<!ENTITY e "x">]><r>&e;</r>'  # XML that defusedxml refuses (a ValueError)
FIELD_COLUMNS = {"newServiceName": "name", "asciiServiceName": "asciiname", "serviceDescription": "description",
                 "serviceUrl": "url", "secureServiceUrl": "secureurl", "serviceCategory": "category",
                 "serviceType": "servicetype", "enabled": "enabled"}


def soap_answer(operation, inner):
    return (f'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
            f'<ns:{operation}Response xmlns:ns="http://www.cisco.com/AXL/API/15.0">{inner}</ns:{operation}Response>'
            "</soapenv:Body></soapenv:Envelope>").encode()


def soap_fault(text):
    return (f'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
            f"<soapenv:Fault><faultcode>soapenv:Server</faultcode><faultstring>{escape(text)}</faultstring>"
            "</soapenv:Fault></soapenv:Body></soapenv:Envelope>").encode()


def xml_rows(rows):
    return "".join("<row>" + "".join(f"<{k}/>" if v is None else f"<{k}>{escape(str(v))}</{k}>" for k, v in r.items())
                   + "</row>" for r in rows)


def sql_kind(query):
    """What a query is, as PhoneAxl answers it and a test names it."""
    for fragment, kind in (("FROM syscolumns", "columns"), ("COUNT(DISTINCT tsb.pkid)", "holds"),
                           ("tss.pkid AS subpkid", "phone"), ("WHERE dnpm.fkdevice", "lines"),
                           ("FROM devicenumplanmap", "carriers"), ("FROM productsupportsfeature", "products"),
                           ("COUNT(*) AS unlisted", "unlisted"), ("COUNT(*) AS n", "rows"),
                           ("FROM telecastersubscribedservice", "subscriptions"),
                           ("WHERE ts.description IN", "description"), ("WHERE ts.pkid =", "service"),
                           ("FROM telecasterservice", "services")):
        if fragment in query:
            return kind
    return "sql"


class Refused(Exception):
    """What CUCM would answer with a SOAP fault."""


@dataclass
class Injection:
    """For the `call`-th request of `kind` (None: every one) whose body holds `target`: `what`."""

    kind: str
    # 401, 403, 404, 503, rate, fault, not-xml, entities (a 200 declaring entities), shift-jis (a 200 in a multi-byte
    # encoding); timeout (nothing stored), stored-timeout (stored, then no answer), stored-entities (stored, then a
    # 200 declaring entities); answer (a 200 whose <return> holds `text`, nothing stored)
    what: str
    target: str | None = None
    call: int | None = 1
    text: str = "Item not valid: The specified IP Phone Service was not found"
    seen: int = 0

    def fires(self, kind, body):
        if kind != self.kind or (self.target is not None and self.target not in body):
            return False
        self.seen += 1
        return self.call is None or self.seen == self.call


@dataclass
class Hook(Injection):
    """A change made in CUCM just before the request is answered (fn(fake))."""

    fn: object = None


@dataclass(frozen=True)
class Post:
    kind: str  # the SQL's kind (sql_kind), else the operation
    body: str


@dataclass
class PhoneAxl:
    """CUCM for the engine, behind a real AxlClient on httpx.MockTransport (`client`), on tables it
    keeps: the devices with their lines, the services (as SERVICES_SQL reads them) and the
    subscription rows. It answers the planner's reads, the hold read, the engine's reads of a
    service (by description, by pkid) and of its rows' count, and the service writes: an add makes
    a service and returns its uuid as "{UPPER}"; an update of an unknown service, or a removal of
    one with rows left, is a SOAP fault.

    For the phones: the per-phone SQL (PHONE_SQL, PHONE_LINES_SQL), getPhone (the device's rows in
    their order, with the read-only extras CUCM adds; a row's `shown` changes what getPhone gives
    for it, and `listed=False` leaves it out) and updatePhone, checked as CUCM checks it: an
    unknown service, or a copy URL that is not the service's template (nor that template followed
    by its parameters), is a SOAP fault and nothing is stored; otherwise the device's rows are
    deleted and created again in the order sent, with new pkids and no parameter row.

    It records every request (posts), and every problem a test must fail on: an empty element or
    xsi:nil in a write, a request it cannot answer (check()). `inject` makes a request fail;
    `hook` changes CUCM just before a request is answered (someone else's change meanwhile)."""

    devices: dict = field(default_factory=dict)  # name (upper) -> device
    services: dict = field(default_factory=dict)  # pkid -> row
    rows: list = field(default_factory=list)  # telecastersubscribedservice
    posts: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    injections: list = field(default_factory=list)
    returned: list = field(default_factory=list)  # what each add returned
    made: int = 0
    on_restart: object = None  # fn(device name): an updatePhone CUCM stored restarts the phone (FakeRis.restart)

    def __post_init__(self):
        self.reconnect()

    def reconnect(self):
        """A new client (a new run of the command line), on the same CUCM."""
        self.client = AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(self.handle), retry_delay=0)

    # The tables.

    def phone(self, name, *numbers, model="Cisco 8845", protocol="SIP", tkclass="1", profiletype="0", logins=0):
        """A device whose lines are its numbers, each a DN written in +E.164."""
        self.devices[name.upper()] = dict(name=name, pkid=device_pkid(name), tkclass=tkclass, product=DESK,
                                          profiletype=profiletype, model=model, protocol=protocol, logins=logins,
                                          lines=[(i, "\\" + n, None) for i, n in enumerate(numbers, 1)])
        return self

    def service(self, row):
        self.services[row["pkid"]] = {c: row.get(c) for c in SERVICE_COLUMNS}
        return self

    def subscribe(self, service, device, name=None, url=None, button=0, parameters=0, ascii="", shown=None):
        """A subscription row. `shown`: what getPhone gives instead for it ("uuid", a tag of
        SERVICE_FIELDS, None for an empty element; "listed": False leaves the entry out)."""
        self.made += 1
        row = self.services[service]
        self.rows.append(dict(pkid=str(uuid.uuid5(uuid.NAMESPACE_URL, f"row-{self.made}")), service=service,
                              device=device, button=button, subname=name or row["name"], suburl=url or row["url"],
                              parameters=parameters, ascii=ascii, label="", shown=shown or {}))
        return self

    def rows_of(self, device):
        return [r for r in self.rows if r["device"].upper() == device.upper()]

    def described(self, number):
        """The services with PDM's description for the number."""
        texts = lineservices.service_descriptions(number)
        return sorted(pkid for pkid, row in self.services.items() if row["description"] in texts)

    # The requests.

    def inject(self, kind, what, **kw):
        self.injections.append(Injection(kind, what, **kw))
        return self

    def hook(self, kind, fn, **kw):
        self.injections.append(Hook(kind, "hook", fn=fn, **kw))
        return self

    def kinds(self):
        return [p.kind for p in self.posts]

    def bodies(self, kind):
        return [p.body for p in self.posts if p.kind == kind]

    def check(self):
        assert self.problems == []

    def handle(self, request):
        body = request.content.decode()
        operation_el = next(iter(ElementTree.fromstring(request.content).find(f"{SOAP_NS}Body")))
        operation = operation_el.tag.rsplit("}", 1)[-1]
        query = operation_el.findtext("sql") or ""
        kind = sql_kind(query) if operation == "executeSQLQuery" else operation
        self.posts.append(Post(kind, body))
        if operation in WRITE_OPERATIONS:
            inner = body.split(f"<ns:{operation}>", 1)[1].rsplit(f"</ns:{operation}>", 1)[0]
            if "xsi:nil" in inner or EMPTY_ELEMENT.search(inner):
                self.problems.append(f"{operation} sent an empty element or xsi:nil: {inner}")
        fired = None
        for injection in self.injections:
            if injection.fires(kind, body):
                if isinstance(injection, Hook):
                    injection.fn(self)
                elif fired is None:
                    fired = injection
        if fired is not None and fired.what == "answer":
            return httpx.Response(200, content=soap_answer(operation, f"<return>{fired.text}</return>"))
        if fired is not None and fired.what not in ("stored-timeout", "stored-entities"):
            return self._failure(fired, request)
        try:
            if operation == "executeSQLQuery":
                answer = soap_answer(operation, f"<return>{xml_rows(self._sql(kind, query))}</return>")
            else:
                answer = soap_answer(operation, f"<return>{self._operation(operation)(operation_el)}</return>")
            response = httpx.Response(200, content=answer)
        except Refused as exc:
            response = httpx.Response(500, content=soap_fault(str(exc)))
        if fired is not None and fired.what == "stored-entities":  # stored, and answered with XML refused
            return httpx.Response(200, content=ENTITIES)
        if fired is not None:  # stored, and the answer is lost
            raise httpx.ReadTimeout("timed out", request=request)
        return response

    def _failure(self, injection, request):
        what = injection.what
        if what == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if what == "rate":
            return httpx.Response(500, content=soap_fault(RATE_TEXT))
        if what == "fault":
            return httpx.Response(500, content=soap_fault(injection.text))
        if what == "not-xml":
            return httpx.Response(502, text="Bad Gateway")
        if what == "entities":
            return httpx.Response(200, content=ENTITIES)
        if what == "shift-jis":
            return httpx.Response(200, content=b'<?xml version="1.0" encoding="shift_jis"?><r/>')
        return httpx.Response(int(what))

    def _operation(self, operation):
        """The method that answers an AXL operation; one it does not know is a problem the test
        fails on (check()), answered with a SOAP fault, never taken for a maybe-done write."""
        answer = getattr(self, f"_{operation}", None)
        if answer is None:
            self.problems.append(f"PhoneAxl does not answer {operation}")
            raise Refused(f"Cannot answer {operation}")
        return answer

    # The SQL.

    def _sql(self, kind, query):
        answer = getattr(self, f"_{kind}", None)
        if answer is None:
            self.problems.append(f"PhoneAxl does not answer this query: {query.strip()[:80]}")
            raise Refused("Cannot answer the query")
        rows = answer(query)
        paging = re.search(r"SKIP (\d+) FIRST (\d+)", query)
        return rows[int(paging[1]): int(paging[1]) + int(paging[2])] if paging else rows

    def _device(self, name):
        return self.devices[name.upper()]

    def _columns(self, query):
        return [{"colname": c} for c in ("pkid", "fktelecastersubscribedservice", "fktelecasterserviceparameter",
                                         "value", "ifx_replcheck")]

    def _carriers(self, query):
        found = [dict(pkid=f"{d['name']}-{i}", devicepkid=d["pkid"], devicename=d["name"], tkclass=d["tkclass"],
                      product=d["product"], profiletype=d["profiletype"], lineindex=str(i), dnpattern=dn, e164mask=mask)
                 for d in self.devices.values() for i, dn, mask in d["lines"]]
        return sorted(found, key=lambda r: r["pkid"])

    def _products(self, query):
        return PRODUCTS

    def _holds(self, query):
        found = []
        for pkid in sorted(set(re.findall(r"'([0-9a-f-]{36})'", query))):
            for d in self.devices.values():
                if d["pkid"] == pkid:
                    mine = [r for r in self.rows if r["device"].upper() == d["name"].upper()]
                    found.append(dict(pkid=pkid, devicename=d["name"], tkclass=d["tkclass"], modelname=d["model"],
                                      protocol=d["protocol"], parameters=str(sum(r["parameters"] for r in mine)),
                                      buttons=str(sum(1 for r in mine if r["button"] > 0)), logins=str(d["logins"])))
        return found

    def _services(self, query):
        return [dict(self.services[k]) for k in sorted(self.services)]

    def _description(self, query):
        (texts,) = re.findall(r"WHERE ts\.description IN \(([^)]*)\)", query)
        return [r for r in self._services(query) if r["description"] in re.findall("'([^']*)'", texts)]

    def _service(self, query):
        (pkid,) = re.findall(r"WHERE ts\.pkid = '([^']*)'", query)
        return [r for r in self._services(query) if r["pkid"] == pkid]

    def _rows(self, query):
        (pkid,) = re.findall(r"WHERE tss\.fktelecasterservice = '([^']*)'", query)
        return [{"n": str(sum(1 for r in self.rows if r["service"] == pkid))}]

    def _unlisted(self, query):
        """SERVICE_UNLISTED_ROWS_SQL: the rows on a device profile, on a Service URL button, or on no device."""
        (pkid,) = re.findall(r"WHERE tss\.fktelecasterservice = '([^']*)'", query)
        assert "(d.pkid IS NULL OR d.tkclass = 254 OR tss.urlbuttonindex >= 1)" in query

        def unlisted(r):
            device = self.devices.get(r["device"].upper())
            return device is None or device["tkclass"] == "254" or int(r["button"] or 0) >= 1

        return [{"unlisted": str(sum(1 for r in self.rows if r["service"] == pkid and unlisted(r)))}]

    def _subscriptions(self, query):
        if COPY_FILTER in query:
            rows = [r for r in self.rows if "/phone/dir?" in (r["suburl"] or "")]
        else:
            (listed,) = re.findall(r"fktelecasterservice IN \(([^)]*)\)", query)
            rows = [r for r in self.rows if f"'{r['service']}'" in listed]
        found = []
        for r in rows:
            d = self._device(r["device"])
            found.append(dict(pkid=r["pkid"], service=r["service"], devicepkid=d["pkid"], devicename=d["name"],
                              tkclass=d["tkclass"], profiletype=d["profiletype"], devdesc=f"Poste {d['name']}",
                              modelname=d["model"], poolname="DP_HQ", button=str(r["button"]),
                              subname=r["subname"], suburl=r["suburl"]))
        return sorted(found, key=lambda r: r["pkid"])

    def _by_pkid(self, query, where):
        (pkid,) = re.findall(where + r" = '([0-9a-f-]{36})'", query)
        return next((d for d in self.devices.values() if d["pkid"] == pkid), None)

    def _phone(self, query):
        """PHONE_SQL: the device's columns with each of its rows, or one row without a subscription."""
        d = self._by_pkid(query, r"WHERE d\.pkid")
        if d is None:
            return []
        device = dict(pkid=d["pkid"], devicename=d["name"], tkclass=d["tkclass"], modelname=d["model"],
                      protocol=d["protocol"], logins=str(d["logins"]))
        mine = [device | dict(subpkid=r["pkid"], service=r["service"], button=str(r["button"]),
                              parameters=str(r["parameters"])) for r in self.rows_of(d["name"])]
        return sorted(mine, key=lambda r: r["subpkid"]) or [device | dict(subpkid=None, service=None, button=None,
                                                                          parameters="0")]

    def _lines(self, query):
        d = self._by_pkid(query, r"WHERE dnpm\.fkdevice")
        return [] if d is None else [dict(pkid=f"{d['name']}-{i}", lineindex=str(i), dnpattern=dn, e164mask=mask)
                                     for i, dn, mask in d["lines"]]

    # getPhone, as CUCM 15 answers it: the rows in their order, with read-only extras.

    def _entry(self, r):
        shown = dict(uuid="{" + r["service"].upper() + "}", telecasterServiceName=self.services[r["service"]]["name"],
                     name=r["subname"], url=r["suburl"], urlButtonIndex=str(r["button"]), urlLabel=r["label"],
                     serviceNameAscii=r["ascii"]) | r["shown"]

        def element(tag):
            value = shown[tag]
            return f"<{tag}/>" if value in (None, "") else f"<{tag}>{escape(value)}</{tag}>"

        uuid_ = "" if shown["uuid"] is None else f' uuid="{shown["uuid"]}"'
        return (f"<service><telecasterServiceName{uuid_}>{escape(shown['telecasterServiceName'])}"
                f"</telecasterServiceName>{element('name')}{element('url')}{element('urlButtonIndex')}"
                f"{element('urlLabel')}{element('serviceNameAscii')}<phoneService>Standard IP Phone Service"
                "</phoneService><phoneServiceCategory>XML Service</phoneServiceCategory><vendor/><version/>"
                "<priority>50</priority></service>")

    def _getPhone(self, el):
        d = self.devices.get((el.findtext("name") or "").upper())
        if d is None:
            raise Refused(f"Item not valid: The specified {el.findtext('name')} was not found")
        entries = "".join(self._entry(r) for r in self.rows_of(d["name"]) if r["shown"].get("listed", True))
        return f"<phone ctiid=\"7\"><name>{d['name']}</name><services>{entries}</services></phone>"

    # The writes.

    def _addIpPhoneServices(self, el):
        sent = {c.tag: c.text or "" for c in el.find("ipPhoneServices")}
        self.made += 1
        pkid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"added-{self.made}"))
        self.services[pkid] = dict(
            pkid=pkid, name=sent["serviceName"], asciiname=sent["asciiServiceName"], url=sent["serviceUrl"],
            secureurl=None, enabled="t" if sent["enabled"] == "true" else "f",
            enterprise="t" if sent["enterpriseSubscription"] == "true" else "f",
            servicetype="1" if sent["serviceType"] == "Directories" else "2",
            category="0" if sent["serviceCategory"] == "XML Service" else "1", priority="50",
            description=sent["serviceDescription"])
        self.returned.append("{" + pkid.upper() + "}")
        return self.returned[-1]

    def _updateIpPhoneServices(self, el):
        pkid = (el.findtext("uuid") or "").strip("{}").lower()
        row = self.services.get(pkid)
        if row is None:
            raise Refused("Item not valid: The specified IP Phone Service was not found")
        for c in el:
            if c.tag in FIELD_COLUMNS:
                value = c.text or ""
                if c.tag == "enabled":
                    value = "t" if value == "true" else "f"
                elif c.tag == "serviceType":
                    value = "1" if value == "Directories" else "2"
                elif c.tag == "serviceCategory":
                    value = "0" if value == "XML Service" else "1"
                row[FIELD_COLUMNS[c.tag]] = value
        return "{" + pkid.upper() + "}"

    def _removeIpPhoneServices(self, el):
        pkid = (el.findtext("uuid") or "").strip("{}").lower()
        if pkid not in self.services:
            raise Refused("Item not valid: The specified IP Phone Service was not found")
        if any(r["service"] == pkid for r in self.rows):
            raise Refused("Cannot delete the IP Phone Service: subscriptions refer to it")
        del self.services[pkid]
        return "{" + pkid.upper() + "}"

    def _updatePhone(self, el):
        """The device's whole list, as CUCM takes it (step 8): checked first, then its rows created again."""
        d = self.devices.get((el.findtext("name") or "").upper())
        if d is None:
            raise Refused(f"Item not valid: The specified {el.findtext('name')} was not found")
        if [c.tag for c in el] != ["name", "services"]:
            self.problems.append(f"updatePhone sent more than a name and services: {[c.tag for c in el]}")
        new = []
        for s in el.find("services"):
            tags = [c.tag for c in s]
            if s.tag != "service" or tags not in (SENT_TAGS, SENT_TAGS + ["serviceNameAscii"]):
                self.problems.append(f"updatePhone sent an entry with {tags}")
            sent = s.find("telecasterServiceName").get("uuid") or ""
            pkid = sent.strip("{}").lower()
            if sent != "{" + pkid.upper() + "}":
                self.problems.append(f"updatePhone sent a uuid not as {{UPPER}}: {sent}")
            service = self.services.get(pkid)
            if service is None:
                raise Refused("Item not valid: The specified IP Phone Service was not found")
            url, template = s.findtext("url") or "", service["url"] or ""
            if not (url == template or url.startswith((template + "&", template + "?"))):
                raise Refused("Item not valid: The specified Parameter was not found")
            self.made += 1
            new.append(dict(pkid=str(uuid.uuid5(uuid.NAMESPACE_URL, f"row-{self.made}")), service=pkid,
                            device=d["name"], button=int(s.findtext("urlButtonIndex")), subname=s.findtext("name"),
                            suburl=url, parameters=0, ascii=s.findtext("serviceNameAscii") or "", label="", shown={}))
        self.rows = [r for r in self.rows if r["device"].upper() != d["name"].upper()] + new
        if self.on_restart is not None:
            self.on_restart(d["name"])
        return "{" + d["pkid"].upper() + "}"


SENT_TAGS = ["telecasterServiceName", "name", "url", "urlButtonIndex"]


def test_phone_axl_answers_the_planners_reads_as_cucm_does():
    fake = PhoneAxl().phone("SEP000000000001", X).phone("SEP000000000002", Z)
    fake.service(own_row(U5, X, "Bureau")).subscribe(U5, "SEP000000000001", name="Mon nom")

    async def go():
        async with fake.client:
            carriers = await lineservices.read_carriers(fake.client, "FR")
            services = await load_services(fake.client)
            return plan_line_services(carriers, services, URL, {X: "Bureau"}), services

    plan, services = asyncio.run(go())
    assert [c.wanted.number for c in plan.add] == [Z] and plan.update == ()
    assert [(c.device, c.number) for c in plan.rewrite] == [("SEP000000000001", X)]
    assert services.by_uuid[U5].priority == 50 and services.subscriptions_of(U5)[0].device_pkid == P1
    assert set(fake.kinds()) == {"carriers", "products", "services", "subscriptions"}
    fake.check()


def test_phone_axl_fails_the_test_on_a_request_it_cannot_answer():
    fake = PhoneAxl()

    async def go():
        async with fake.client:
            with pytest.raises(soap.CucmFault):  # a fault, never an error a write would take for "maybe done"
                await fake.client.ccm_version()

    asyncio.run(go())
    assert fake.problems == ["PhoneAxl does not answer getCCMVersion"]


# ----- The engine: the service writes (3.4 steps 1 to 3) ---------------------------------------


def test_the_engines_reads_put_only_a_checked_number_or_pkid_into_sql():
    sql = description_query(X)
    assert f"WHERE ts.description IN ('PDM: line directory {X}', 'Cisco PDM: line directory {X}')" in sql
    assert "{" not in sql
    for column in ("ts.name AS name", "ts.nameascii AS asciiname", "ts.urltemplate AS url", "ts.enabled AS enabled",
                   "ts.tkphoneservice AS servicetype", "ts.tkphoneservicecategory AS category",
                   "ts.description AS description", "ts.secureurltemplate AS secureurl"):
        assert column in sql  # what the services job reads (build_services), with no paging
    assert f"WHERE ts.pkid = '{U5}'" in service_query(U5) and "{" not in service_query(U5)
    rows = service_rows_query(U5)
    assert "COUNT(*) AS n" in rows and f"WHERE tss.fktelecasterservice = '{U5}'" in rows and "{" not in rows
    unlisted = service_unlisted_rows_query(U5)
    assert "COUNT(*) AS unlisted" in unlisted and f"WHERE tss.fktelecasterservice = '{U5}'" in unlisted
    assert "LEFT OUTER JOIN device d" in unlisted and "{" not in unlisted
    assert "(d.pkid IS NULL OR d.tkclass = 254 OR tss.urlbuttonindex >= 1)" in unlisted
    for bad in ("33140000101", "+331", "+3314000010111111", f"{X}'", "+33 140000101", "+３３140000101",
                "x' OR '1'='1", f"{X}' OR '1'='1"):
        with pytest.raises(ValueError, match="never put in SQL"):
            description_query(bad)
    for bad in (U1.upper(), "{" + U1 + "}", "", "x' OR '1'='1"):
        for make in (service_query, service_rows_query, service_unlisted_rows_query):
            with pytest.raises(ValueError, match="never put in SQL"):
                make(bad)


def test_the_engines_reads_fail_closed():
    good = own_row(U5, X)
    assert [s.uuid for s in parse_services([own_row(U6, Y), good])] == [U5, U6]
    for rows in ([good | {"pkid": "not-a-pkid"}], [good, good]):
        with pytest.raises(soap.CucmError, match="usual form, or one twice"):
            parse_services(rows)  # a service there is never taken for none
    assert parse_service_rows([{"n": "2"}]) == 2
    for rows in ([], [{"n": "1"}, {"n": "1"}], [{"n": None}], [{"n": "-1"}]):
        with pytest.raises(soap.CucmError):
            parse_service_rows(rows)
    assert parse_service_unlisted_rows([{"unlisted": "0"}]) == 0
    for rows in ([], [{"unlisted": "1"}, {"unlisted": "1"}], [{"unlisted": None}], [{"n": "0"}]):
        with pytest.raises(soap.CucmError):
            parse_service_unlisted_rows(rows)


@pytest.mark.parametrize("text, words", [
    ("SOAP fault soapenv:Server: Could not insert new row - duplicate value 'Bureau' in a UNIQUE INDEX column",
     "Could not insert new row - duplicate value"),
    ("SOAP fault soapenv:Server: Item not valid: The specified Parameter was not found in this request",
     "Item not valid: The specified Parameter was not found in thi"),
    ('Service name "Élodie Cœur" is taken', "Service name"),
    ("Le nom « Élodie » existe", "Le nom"),
    ("Name ‘Élodie’ exists", "Name"),
    ("HTTP 503: CUCM is throttling requests", "HTTP 503: CUCM is throttling requests"),
    ("'quoted first", ""),
])
def test_a_fault_keeps_its_first_words_only(text, words):
    assert cut(text) == words and len(cut(text)) <= 60


def two_new_numbers():
    """+33140000101 (« Bureau ») on SEP…01; +33140000555 (no name) on SEP…01 and SEP…02: two adds."""
    return PhoneAxl().phone("SEP000000000001", X, Z).phone("SEP000000000002", Z)


def renamed_and_new():
    """+33140000101 (« Bureau ») new, on SEP…01 and SEP…03; +33140000555's service renamed in PDM
    (« Ancien » -> « Nouveau »), with no subscriber yet, on SEP…01 and SEP…02: an add, then an update."""
    fake = PhoneAxl().phone("SEP000000000001", X, Z).phone("SEP000000000002", Z).phone("SEP000000000003", X)
    return fake.service(own_row(U8, Z, "Ancien"))


LABELS = {X: "Bureau", Z: "Nouveau"}


async def prepared(fake, labels=None, **kw):
    """The plan, the services and the selection, as a run makes them from its fresh reads. The
    requests are then forgotten: a test sees the engine's only."""
    labels = {X: "Bureau"} if labels is None else labels
    carriers = await lineservices.read_carriers(fake.client, "FR")
    services = await load_services(fake.client)
    plan = plan_line_services(carriers, services, URL, labels)
    holds = await read_holds(fake.client, plan_pkids(plan))
    selection = select(plan, services, holds.devices, labels=labels, phone_base_url=URL, tried=TRIED, **kw)
    fake.posts.clear()
    return plan, services, selection


@dataclass
class Ran:
    plan: object
    services: object
    selection: Selection
    run: Run
    work: ServiceWork

    def outcomes(self):
        return [(r.item.op, r.item.number, r.outcome) for r in self.run.results]


def services_run(fake, labels=None, meanwhile=None, lock=None, **kw):
    """Plan, select, then apply_services: what the engine sent, found and gives the phones.
    `meanwhile(fake)` changes CUCM between the plan's read and the writes."""
    async def go():
        async with fake.client:
            plan, services, selection = await prepared(fake, labels)
            if meanwhile is not None:
                meanwhile(fake)
            run = Run(fake.client, lock or asyncio.Lock(), **kw)
            return Ran(plan, services, selection, run, await run.apply_services(selection, services))

    ran = asyncio.run(go())
    fake.check()
    return ran


class Journal:
    """on_write: every call, and a database that fails when `fail(item, phase)` says so."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def __call__(self, item, phase):
        self.calls.append((item, phase))
        if self.fail is not None and self.fail(item, phase):
            raise sqlite3.OperationalError("database is locked")


class Stopper:
    """should_stop: how often it was asked, and its answer."""

    def __init__(self):
        self.asked, self.now = 0, False

    def __call__(self):
        self.asked += 1
        return self.now


def test_adds_are_checked_by_description_sent_once_read_back_and_give_their_numbers_copies():
    fake = two_new_numbers()
    journal, stopper = Journal(), Stopper()
    ran = services_run(fake, on_write=journal, should_stop=stopper)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service"] * 2
    (x_uuid,), (z_uuid,) = fake.described(X), fake.described(Z)
    assert fake.returned == ["{" + x_uuid.upper() + "}", "{" + z_uuid.upper() + "}"]  # as CUCM returns it
    first = fake.bodies("addIpPhoneServices")[0]
    assert "<serviceName>Bureau</serviceName>" in first and "<priority>" not in first
    assert f"<serviceDescription>PDM: line directory {X}</serviceDescription>" in first
    # The copies: the uuid as getPhone's entries have it, the name and template as read back.
    assert ran.work.copies == {X: Copy(x_uuid, "Bureau", "Bureau", line_service_url(URL, X), "Bureau"),
                               Z: Copy(z_uuid, Z, Z, line_service_url(URL, Z), Z)}
    assert ran.outcomes() == [(ADD, X, DONE), (ADD, Z, DONE)]
    assert [r.item for r in ran.run.results] == [WriteItem(ADD, number=X, service=x_uuid),
                                                 WriteItem(ADD, number=Z, service=z_uuid)]
    done = ran.run.results[0]
    assert done.before is None and done.after == ran.work.written[x_uuid] and done.after.name == "Bureau"
    assert journal.calls == [(WriteItem(ADD, number=X), BEFORE), (WriteItem(ADD, number=X, service=x_uuid), DONE),
                             (WriteItem(ADD, number=Z), BEFORE), (WriteItem(ADD, number=Z, service=z_uuid), DONE)]
    assert stopper.asked == 6  # before each item, under the write lock, and again right before its POST
    assert ran.run.stopped is None and ran.run.held == [] and ran.work.blocked == {}
    ready, held = ready_phones(ran.selection, ran.work)
    assert [p.device for p in ready] == ["SEP000000000001", "SEP000000000002"] and held == ()
    (both,) = [p for p in ready if p.device == "SEP000000000001"]
    assert [(c.op, c.uuid) for c in entry_changes(both, ran.work.copies)] == [(SUBSCRIBE, x_uuid), (SUBSCRIBE, z_uuid)]
    assert set(ran.work.services_read(ran.services)) == {x_uuid, z_uuid}


def test_the_adds_go_first_then_the_updates_and_the_phones_take_both():
    fake = renamed_and_new()
    ran = services_run(fake, labels=LABELS)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service", "rows", "updateIpPhoneServices", "service"]
    assert ran.outcomes() == [(ADD, X, DONE), (UPDATE, Z, DONE)]
    (x_uuid,) = fake.described(X)
    assert ran.work.copies[Z] == Copy(U8, "Nouveau", "Nouveau", line_service_url(URL, Z), "Nouveau")  # read back
    ready, held = ready_phones(ran.selection, ran.work)
    assert len(ready) == 3 and held == ()
    (both,) = [p for p in ready if p.device == "SEP000000000001"]
    assert [(c.op, c.uuid, c.copy.name) for c in entry_changes(both, ran.work.copies)] == [
        (SUBSCRIBE, x_uuid, "Bureau"), (SUBSCRIBE, U8, "Nouveau")]


def test_an_update_sends_the_mapped_fields_only_never_a_priority_then_is_read_back():
    secure = "http://old.example.net/pdm/phone/dir?d=33140000555&name=#DEVICENAME#"
    fake = PhoneAxl().phone("SEP000000000001", Z).service(own_row(U8, Z, "Ancien") | {"priority": "10",
                                                                                       "secureurl": secure})
    journal = Journal()
    ran = services_run(fake, labels={Z: "Nouveau"}, on_write=journal)
    (change,) = ran.plan.update
    assert change.fields == ("name", "ASCII name", "URL") and any("priority 10" in r for r in ran.plan.reported)
    assert fake.kinds() == ["rows", "updateIpPhoneServices", "service"]
    (body,) = fake.bodies("updateIpPhoneServices")
    tags = re.findall(r"<(\w+)>", body.split("<ns:updateIpPhoneServices>")[1])
    assert tags == ["uuid", "newServiceName", "asciiServiceName", "serviceUrl", "secureServiceUrl"]
    assert "priority" not in body and f"<uuid>{{{U8}}}</uuid>" in body
    (result,) = ran.run.results
    assert (result.item, result.outcome) == (WriteItem(UPDATE, number=Z, service=U8), DONE)
    assert result.before == change.current and result.after.priority == 10  # AXL cannot write it: only reported
    assert (result.after.name, result.after.secure_url) == ("Nouveau", line_service_url(URL, Z))
    assert ran.work.copies == {Z: Copy(U8, "Nouveau", "Nouveau", line_service_url(URL, Z), "Nouveau")}
    assert journal.calls == [(result.item, BEFORE), (result.item, DONE)]


def test_a_service_made_before_0_3_0_keeps_its_description_when_it_is_renamed():
    old = {"description": lineservices.OLD_DESCRIPTION + Z}
    fake = PhoneAxl().phone("SEP000000000001", Z).service(own_row(U8, Z, "Ancien") | old)
    ran = services_run(fake.subscribe(U8, "SEP000000000001"), labels={Z: "Nouveau"})
    assert ran.outcomes() == [(UPDATE, Z, DONE)] and ran.run.stopped is None and ran.run.held == []
    (body,) = fake.bodies("updateIpPhoneServices")
    assert "erviceDescription" not in body and fake.services[U8]["description"] == f"Cisco PDM: line directory {Z}"
    assert ran.work.copies == {Z: Copy(U8, "Nouveau", "Nouveau", line_service_url(URL, Z), "Nouveau")}  # as wanted


def test_a_number_whose_service_needs_no_write_takes_the_plans_service_and_nothing_is_sent():
    fake = PhoneAxl().phone("SEP000000000001", X).phone("SEP000000000002", X)
    fake.service(own_row(U5, X, "Bureau")).subscribe(U5, "SEP000000000001", name="Mon nom")  # a Self Care name
    ran = services_run(fake)
    assert fake.posts == [] and ran.run.results == [] and ran.run.stopped is None
    assert ran.work.copies == {X: Copy(U5, "Bureau", "Bureau", line_service_url(URL, X), "Bureau")}
    ready, held = ready_phones(ran.selection, ran.work)
    assert [(p.device, [op for op, _ in p.changes()]) for p in ready] == [("SEP000000000001", [REWRITE]),
                                                                       ("SEP000000000002", [SUBSCRIBE])]


@pytest.mark.parametrize("text", lineservices.service_descriptions(X), ids=["today's", "old"])
def test_a_service_with_pdms_description_found_before_an_add_holds_its_number_and_its_phones(text):
    fake = two_new_numbers()
    late = own_row(U7, X, "Élodie Cœur") | {"url": "http://10.0.0.5/elsewhere",  # made since the plan's read
                                               "description": text}
    ran = services_run(fake, meanwhile=lambda f: f.service(late))
    assert fake.kinds() == ["description", "description", "addIpPhoneServices", "service"]  # no second one for X
    assert fake.described(X) == [U7] and ran.outcomes() == [(ADD, Z, DONE)]
    (hold,) = ran.run.held
    assert (hold.kind, hold.number, hold.service) == (DESCRIBED, X, U7)
    assert hold.line() == (f"{X}: no service added: service {U7[:8]} has PDM's description for it already "
                           "(made since the plan's read?): run plan again")
    ready, held = ready_phones(ran.selection, ran.work)
    assert [p.device for p in ready] == ["SEP000000000002"]  # SEP…01 has +33140000101 too: it waits whole
    assert [(h.kind, h.line()) for h in held] == [(SERVICE_WAITS, f"SEP000000000001: its service for {X} is not as "
                                                  "wanted (a service with PDM's description exists already): "
                                                  "skipped, planned again by the next run or pass")]


QUOTED = "Could not insert new row - duplicate value 'Bureau' in a UNIQUE INDEX column"


@pytest.mark.parametrize("kind, faulted, ready", [
    pytest.param("addIpPhoneServices", X, ["SEP000000000002"], id="add"),
    pytest.param("updateIpPhoneServices", Z, ["SEP000000000003"], id="update"),
])
def test_a_faulted_service_write_skips_its_numbers_phones_and_the_run_goes_on(kind, faulted, ready, caplog):
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    fake = renamed_and_new().inject(kind, "fault", text=QUOTED)
    journal = Journal()
    ran = services_run(fake, labels=LABELS, on_write=journal)
    assert ran.run.stopped is None and ran.run.faults == 1
    (fault,) = [r for r in ran.run.results if r.outcome == FAULT]
    assert fault.item.number == faulted
    assert fault.reason == "refused by CUCM: Could not insert new row - duplicate value"
    assert "'Bureau'" in fault.detail  # the whole text: the command line's stdout and the run file only
    assert (fault.item, FAULT) in journal.calls
    assert [r.outcome for r in ran.run.results].count(DONE) == 1  # the other number's write went on
    assert faulted not in ran.work.copies and ran.work.blocked[faulted].endswith("got a SOAP fault")
    phones, held = ready_phones(ran.selection, ran.work)
    assert [p.device for p in phones] == ready and {h.number for h in held} == {faulted}
    assert len(held) == 2  # SEP…01 has both numbers: skipped whole
    assert "Bureau" not in caplog.text and "duplicate value" in caplog.text


def test_the_third_soap_fault_stops_the_run_and_nothing_more_is_sent():
    fake = PhoneAxl()
    for i in range(4):
        fake.phone(f"SEP00000000000{i}", number(i))
    fake.inject("addIpPhoneServices", "fault", call=None)
    ran = services_run(fake, labels={})
    assert fake.kinds() == ["description", "addIpPhoneServices"] * 3  # the 4th number: nothing at all
    assert ran.outcomes() == [(ADD, number(i), FAULT) for i in range(3)]
    assert ran.run.stopped == Stop(FAULTS, f"3 SOAP faults in this run, the last on add {number(2)}: nothing more is "
                                           "sent")


NOT_FOUND = "not found yet: wait a few minutes, then run plan again"


@pytest.mark.parametrize("what, error", [
    pytest.param("timeout", "ReadTimeout: timed out", id="time-out"),
    pytest.param("503", "HTTP 503: CUCM is throttling requests", id="503"),
    pytest.param("rate", "AXL Exceeded allowed rate for Reporting: retry later", id="rate-fault"),
    pytest.param("404", "HTTP 404 from CUCM", id="404"),
    pytest.param("not-xml", "HTTP 502: the response is not XML", id="not-xml"),
    pytest.param("entities", "HTTP 200: the response is not XML", id="entities"),
])
def test_a_maybe_done_add_that_cucm_did_not_store_is_never_resent_and_not_found_yet(what, error):
    fake = two_new_numbers().inject("addIpPhoneServices", what)
    journal = Journal()
    ran = services_run(fake, on_write=journal)
    assert fake.kinds() == ["description", "addIpPhoneServices", "description"]  # one attempt, one read, then stop
    (result,) = ran.run.results
    assert (result.item, result.outcome) == (WriteItem(ADD, number=X), MAYBE_DONE)
    assert result.reason == f"{error}, never sent again; {NOT_FOUND}"
    assert ran.run.stopped == Stop(MAYBE_DONE, f"add {X} maybe done ({NOT_FOUND})")
    assert journal.calls[-1] == (result.item, MAYBE_DONE) and fake.described(X) == []
    assert ran.work.copies == {} and ready_phones(ran.selection, ran.work)[0] == ()


def test_a_maybe_done_add_that_cucm_stored_is_adopted_then_the_run_stops_and_the_next_plan_finds_it():
    fake = two_new_numbers().inject("addIpPhoneServices", "stored-timeout")
    ran = services_run(fake)
    assert fake.kinds() == ["description", "addIpPhoneServices", "description"]
    (x_uuid,) = fake.described(X)
    (result,) = ran.run.results
    assert (result.item, result.outcome) == (WriteItem(ADD, number=X, service=x_uuid), MAYBE_DONE)
    verdict = f"done: service {x_uuid[:8]} has its description, adopted"
    assert result.reason == f"ReadTimeout: timed out, never sent again; {verdict}" and result.after.uuid == x_uuid
    assert ran.run.stopped == Stop(MAYBE_DONE, f"add {X} service {x_uuid[:8]} maybe done ({verdict})")

    async def again():
        fake.reconnect()
        async with fake.client:
            return await prepared(fake)

    plan, _, selection = asyncio.run(again())
    assert [c.wanted.number for c in selection.adds] == [Z]  # never added twice
    assert {(c.number, c.service) for c in plan.subscribe if c.number == X} == {(X, x_uuid)}


def test_a_maybe_done_add_found_twice_or_not_read_back_is_for_an_admin_to_see():
    twice = two_new_numbers().inject("addIpPhoneServices", "stored-timeout")
    twice.hook("addIpPhoneServices", lambda f: f.service(own_row(U7, X, "Bureau")))  # another writer meanwhile
    ran = services_run(twice)
    assert ran.run.stopped == Stop(MAYBE_DONE, f"add {X} maybe done (2 services have PDM's description for it: "
                                               "see to them in CUCM)")
    unread = two_new_numbers().inject("addIpPhoneServices", "timeout").inject("description", "fault", call=2)
    ran = services_run(unread)
    assert unread.kinds() == ["description", "addIpPhoneServices", "description"]
    assert ran.run.stopped.kind == MAYBE_DONE and "unknown: the read by its description failed (Item not valid" in (
        ran.run.stopped.reason)


@pytest.mark.parametrize("status, refusal", [
    pytest.param("401", "CUCM refused PDM's password (HTTP 401)", id="401"),
    pytest.param("403", "CUCM refused PDM: the API user lacks a role (HTTP 403)", id="403"),
])
def test_a_refusal_stops_the_run_at_once_and_nothing_more_is_sent(status, refusal):
    fake = two_new_numbers().inject("addIpPhoneServices", status)
    ran = services_run(fake)
    assert fake.kinds() == ["description", "addIpPhoneServices"]
    assert ran.outcomes() == [(ADD, X, REFUSED)] and ran.run.results[0].reason == refusal
    assert ran.run.stopped == Stop(REFUSED, f"add {X}: {refusal}: nothing more is sent")
    before = two_new_numbers().inject("description", status)  # refused before the write
    ran = services_run(before)
    assert before.kinds() == ["description"] and ran.run.results == [] and ran.run.stopped.kind == REFUSED


@pytest.mark.parametrize("what", ["fault", "timeout", "503"])
def test_a_read_failing_before_a_write_sends_nothing_and_stops_the_run(what):
    fake = renamed_and_new().inject("rows", what)
    ran = services_run(fake, labels=LABELS)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service", "rows"]  # the 503 is not slept off
    assert ran.outcomes() == [(ADD, X, DONE)] and ran.run.stopped.kind == READ
    assert ran.run.stopped.reason.startswith(f"update {Z} service {U8[:8]}: the count of its subscription rows "
                                             "failed (") and ran.run.stopped.reason.endswith("): nothing sent")


def test_a_rename_of_a_service_subscribed_on_a_profile_since_the_plans_read_is_held_with_its_phones():
    def self_care(fake):
        fake.phone("UDP000000000009", tkclass="254", profiletype="1").subscribe(U8, "UDP000000000009",
                                                                                 name="Copie Self Care")

    fake = renamed_and_new()
    ran = services_run(fake, labels=LABELS, meanwhile=self_care)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service", "rows", "unlisted"]  # no update sent
    (hold,) = ran.run.held
    assert (hold.kind, hold.number, hold.service) == (UPDATE_SUBSCRIBED, Z, U8)
    assert hold.line() == (f"{Z}: service {U8[:8]} needs an update (name, ASCII name) and has 1 subscription row now, "
                           "not all in a phone's list (a new name is written only when every row is): "
                           f"held with {Z}'s phone changes")
    assert fake.services[U8]["name"] == "Ancien" and ran.run.stopped is None
    assert [p.device for p in ready_phones(ran.selection, ran.work)[0]] == ["SEP000000000003"]


def self_care_on_a_phone(fake):
    fake.phone("SEP000000000009").subscribe(U8, "SEP000000000009", name="Copie Self Care")


def test_a_rename_of_a_service_subscribed_on_a_phone_since_the_plans_read_is_written():
    fake = renamed_and_new()
    ran = services_run(fake, labels=LABELS, meanwhile=self_care_on_a_phone)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service", "rows", "unlisted", "updateIpPhoneServices",
                            "service"]
    assert ran.outcomes() == [(ADD, X, DONE), (UPDATE, Z, DONE)] and not ran.run.held and ran.run.stopped is None
    assert fake.services[U8]["name"] == "Nouveau"


@pytest.mark.parametrize("what", ["fault", "timeout", "503"])
def test_a_failing_count_of_a_renames_rows_outside_phone_lists_sends_nothing_and_stops_the_run(what):
    fake = renamed_and_new().inject("unlisted", what)
    ran = services_run(fake, labels=LABELS, meanwhile=self_care_on_a_phone)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service", "rows", "unlisted"]
    assert ran.outcomes() == [(ADD, X, DONE)] and ran.run.stopped.kind == READ
    assert ran.run.stopped.reason.startswith(f"update {Z} service {U8[:8]}: the count of its rows outside phone "
                                             "lists failed (") and ran.run.stopped.reason.endswith("): nothing sent")


def test_any_other_update_subscribed_on_a_phone_since_the_plans_read_is_held_without_a_second_count():
    fake = renamed_and_new()
    fake.services[U8]["enabled"] = "f"  # the update is a name and an enabled state: not a rename only
    ran = services_run(fake, labels=LABELS, meanwhile=self_care_on_a_phone)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service", "rows"]  # no update sent
    (hold,) = ran.run.held
    assert hold.line() == (f"{Z}: service {U8[:8]} needs an update (name, ASCII name, enabled) and has 1 "
                           f"subscription row now: held with {Z}'s phone changes")
    assert ready_phones(ran.selection, ran.work)[1][0].line() == (
        f"SEP000000000001: its service for {Z} is not as wanted (its service has subscribers now): skipped, planned "
        "again by the next run or pass")


def test_a_rename_of_a_service_bound_to_a_button_since_the_plans_read_is_held_with_its_phones():
    def button(fake):
        fake.phone("SEP000000000009").subscribe(U8, "SEP000000000009", name="Copie Self Care", button=1)

    fake = renamed_and_new()
    ran = services_run(fake, labels=LABELS, meanwhile=button)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service", "rows", "unlisted"]  # no update sent
    (hold,) = ran.run.held
    assert (hold.kind, hold.number) == (UPDATE_SUBSCRIBED, Z) and "not all in a phone's list" in hold.line()
    assert ready_phones(ran.selection, ran.work)[1][0].line() == (
        f"SEP000000000001: its service for {Z} is not as wanted (its service has a subscription outside a phone's "
        "list now): skipped, planned again by the next run or pass")


NOT_UPDATED = "not done: read back with the differences the plan read"


@pytest.mark.parametrize("what, read_back, error, verdict", [
    pytest.param("timeout", None, "ReadTimeout: timed out", NOT_UPDATED, id="not-stored"),
    pytest.param("503", None, "HTTP 503: CUCM is throttling requests", NOT_UPDATED, id="503"),
    pytest.param("404", None, "HTTP 404 from CUCM", NOT_UPDATED, id="404"),
    pytest.param("stored-timeout", None, "ReadTimeout: timed out", "done: read back as sent", id="stored"),
    pytest.param("stored-timeout", "fault", "ReadTimeout: timed out", "unknown: the read-back failed (Item not valid",
                 id="unread"),
])
def test_a_maybe_done_update_is_read_back_once_then_the_run_stops(what, read_back, error, verdict):
    fake = PhoneAxl().phone("SEP000000000001", Z).service(own_row(U8, Z, "Ancien"))
    fake.inject("updateIpPhoneServices", what)
    if read_back:
        fake.inject("service", read_back)
    ran = services_run(fake, labels={Z: "Nouveau"})
    assert fake.kinds() == ["rows", "updateIpPhoneServices", "service"]  # one attempt, one read-back
    (result,) = ran.run.results
    assert result.outcome == MAYBE_DONE and verdict in result.reason
    assert result.reason.startswith(f"{error}, never sent again; ")
    assert ran.run.stopped.kind == MAYBE_DONE and ran.run.stopped.reason.startswith(f"update {Z} service {U8[:8]} "
                                                                                    f"maybe done ({verdict}")
    assert ran.work.copies == {} and ran.work.blocked == {Z: "its update may have been done"}


@pytest.mark.parametrize("change, differs", [
    pytest.param({"name": "BUREAU"}, "with another name than sent", id="normalised"),
    pytest.param({"enterprise": "t"}, "with another Enterprise Subscription than sent", id="enterprise"),
    pytest.param({"url": None}, "with another URL than sent", id="no-url"),
])
def test_a_service_read_back_other_than_sent_stops_the_run(change, differs):
    def cucm_changes_it(fake):
        (pkid,) = fake.described(X)
        fake.services[pkid].update(change)

    fake = two_new_numbers().hook("service", cucm_changes_it)
    ran = services_run(fake)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service"]  # +33140000555: nothing
    (result,) = ran.run.results
    assert result.outcome == DIFFERS and result.reason == f"read back {differs}"
    assert ran.run.stopped.kind == DIFFERS and ran.work.copies == {} and ran.work.written == {}


def test_a_service_gone_when_read_back_stops_the_run():
    fake = two_new_numbers().hook("service", lambda f: f.services.pop(f.described(X)[0]))
    ran = services_run(fake)
    assert ran.run.results[0].reason == "read back: not found" and ran.run.stopped.kind == DIFFERS


@pytest.mark.parametrize("what", ["503", "rate", "fault", "timeout", "401"])
def test_a_read_back_that_fails_leaves_the_service_written_not_checked(what):
    fake = two_new_numbers().inject("service", what)
    ran = services_run(fake)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service"]  # read under the lock: never slept off
    (x_uuid,) = fake.described(X)
    (result,) = ran.run.results
    assert (result.item, result.outcome) == (WriteItem(ADD, number=X, service=x_uuid), UNCHECKED)
    assert ran.run.stopped.kind == UNCHECKED
    assert ran.run.stopped.reason.startswith(f"add {X} service {x_uuid[:8]} written, not checked: the read-back failed")
    assert ran.work.copies == {}


def test_on_the_command_line_a_throttled_read_back_may_be_slept_off():
    fake = two_new_numbers().inject("service", "503")
    ran = services_run(fake, sleep=True)  # nobody waits behind the command line's lock (retry_delay 0 here)
    assert fake.kinds() == ["description", "addIpPhoneServices", "service", "service"] + ["description",
                                                                                       "addIpPhoneServices", "service"]
    assert ran.outcomes() == [(ADD, X, DONE), (ADD, Z, DONE)]


def test_a_stop_asked_while_a_write_waits_for_the_lock_sends_nothing_for_it():
    fake = two_new_numbers()
    stopper = Stopper()

    async def go():
        async with fake.client:
            _, services, selection = await prepared(fake)
            lock = asyncio.Lock()
            run = Run(fake.client, lock, should_stop=stopper)
            await lock.acquire()  # an admin's Publish holds it
            task = asyncio.create_task(run.apply_services(selection, services))
            for _ in range(5):
                await asyncio.sleep(0)
            assert stopper.asked == 1 and fake.posts == []  # asked before the item; now waiting for the lock
            stopper.now = True  # Stop, from the page or the command line
            lock.release()
            return run, await task

    run, work = asyncio.run(go())
    assert fake.posts == [] and run.results == [] and work.copies == {}
    assert run.stopped == Stop(ASKED, "stop asked: nothing more is sent") and stopper.asked == 2


def test_a_stop_asked_between_two_writes_ends_the_run_before_the_next():
    fake = two_new_numbers()
    stopper = Stopper()
    ran = services_run(fake, should_stop=stopper, report=lambda result: setattr(stopper, "now", True))
    assert fake.kinds() == ["description", "addIpPhoneServices", "service"]
    assert ran.outcomes() == [(ADD, X, DONE)] and ran.run.stopped.kind == ASKED
    failing = two_new_numbers()
    ran = services_run(failing, should_stop=lambda: 1 / 0)  # cannot tell: fails closed
    assert failing.posts == [] and ran.run.stopped == Stop(ASKED, "cannot tell whether to stop (ZeroDivisionError): "
                                                                  "nothing more is sent")


async def async_stop():
    return False


def test_the_hooks_may_be_async():
    calls = []

    async def on_write(item, phase):
        calls.append(phase)

    ran = services_run(two_new_numbers(), should_stop=async_stop, on_write=on_write)
    assert calls == [BEFORE, DONE, BEFORE, DONE] and ran.run.stopped is None


def test_a_write_that_cannot_be_stored_first_is_not_sent(caplog):
    caplog.set_level(logging.ERROR, logger="voicepdm")
    fake = two_new_numbers()
    ran = services_run(fake, on_write=Journal(fail=lambda item, phase: phase == BEFORE))
    assert fake.kinds() == ["description"] and ran.run.results == []
    assert ran.run.stopped == Stop(STORE, f"{X}: its add could not be stored before it was sent: nothing sent "
                                          "(OperationalError)")
    assert "could not be stored" in caplog.text
    settled = two_new_numbers()
    ran = services_run(settled, on_write=Journal(fail=lambda item, phase: phase == DONE))
    assert settled.kinds() == ["description", "addIpPhoneServices", "service"]  # +33140000555: nothing
    assert ran.outcomes() == [(ADD, X, DONE)] and ran.run.stopped.kind == STORE


def three_new_numbers():
    fake = PhoneAxl()
    for i in range(3):
        fake.phone(f"SEP00000000000{i}", number(i))
    return fake


def settled(item, phase):
    return phase != BEFORE


@pytest.mark.parametrize("make, fail, kind, why", [
    pytest.param(lambda: two_new_numbers().inject("addIpPhoneServices", "timeout"), settled, MAYBE_DONE, NOT_FOUND,
                 id="maybe-done"),
    pytest.param(lambda: two_new_numbers().inject("addIpPhoneServices", "401"), settled, REFUSED, "HTTP 401",
                 id="refused"),
    pytest.param(lambda: two_new_numbers().inject("service", "503"), settled, UNCHECKED, "HTTP 503", id="unchecked"),
    pytest.param(lambda: two_new_numbers().hook("service", lambda f: f.services[f.described(X)[0]].update(
        name="BUREAU")), settled, DIFFERS, "another name", id="differs"),
    pytest.param(lambda: three_new_numbers().inject("addIpPhoneServices", "fault", call=None),
                 lambda item, phase: phase == FAULT and item.number == number(2), FAULTS, "3 SOAP faults",
                 id="third-fault"),
])
def test_a_settled_write_that_cannot_be_stored_never_hides_why_the_run_stopped(make, fail, kind, why, caplog):
    """The job's brake gives a maybe-done write's verdict, and the command line sees a refusal,
    even when the database fails as the write is settled: that failure is logged (ERROR)."""
    caplog.set_level(logging.ERROR, logger="voicepdm")
    fake = make()
    ran = services_run(fake, labels={}, on_write=Journal(fail=fail))
    assert ran.run.stopped.kind == kind and why in ran.run.stopped.reason
    assert "could not be stored once" in caplog.text


def test_each_service_write_holds_the_write_lock_with_its_reads_and_lets_it_go_before_the_next():
    """An admin's Publish waits for one write at most (3.11): every request of a write, from the
    read before it to its read-back, goes under the write lock, and the lock is free again when
    the next item is asked about."""
    lock = asyncio.Lock()
    seen, asked = [], []
    fake = renamed_and_new()
    for kind in ("description", "addIpPhoneServices", "service", "rows", "updateIpPhoneServices"):
        fake.hook(kind, lambda f, kind=kind: seen.append((kind, lock.locked())), call=None)
    ran = services_run(fake, labels=LABELS, lock=lock, should_stop=lambda: asked.append(lock.locked()))
    assert ran.outcomes() == [(ADD, X, DONE), (UPDATE, Z, DONE)]
    assert seen == [(kind, True) for kind in ("description", "addIpPhoneServices", "service", "rows",
                                              "updateIpPhoneServices", "service")]
    # Before each item, then under the lock: before its read, and again right before its POST.
    assert asked == [False, True, True, False, True, True] and not lock.locked()


def test_a_second_write_of_a_number_or_a_service_in_one_run_is_a_bug_and_is_never_sent(caplog):
    """The selection makes one write of each; a second one (a bug) could add a second service."""
    caplog.set_level(logging.ERROR, logger="voicepdm")
    fake = renamed_and_new()

    async def go():
        async with fake.client:
            _, services, selection = await prepared(fake, LABELS)
            (add,), (update,) = selection.adds, selection.updates
            twice = Run(fake.client, asyncio.Lock())
            await twice.apply_services(replace(selection, adds=(add, add), updates=()), services)
            sent = fake.kinds()
            fake.posts.clear()
            again = Run(fake.client, asyncio.Lock())
            await again.apply_services(replace(selection, adds=(), updates=(update,)), services)
            await again.apply_services(replace(selection, adds=(), updates=(update,)), services)
            return twice, sent, again

    twice, sent, again = asyncio.run(go())
    fake.check()
    assert sent == ["description", "addIpPhoneServices", "service"] and [r.outcome for r in twice.results] == [DONE]
    assert twice.stopped == Stop(BUG, f"add {X}: a second write of it in this run (a bug): nothing sent")
    assert fake.kinds() == ["rows", "updateIpPhoneServices", "service"] and [r.outcome for r in again.results] == [DONE]
    assert again.stopped == Stop(BUG, f"update {Z} service {U8[:8]}: a second write of it in this run (a bug): "
                                      "nothing sent")
    assert caplog.text.count("a second write of it") == 2


def test_an_add_answered_without_a_usable_uuid_is_maybe_done_and_found_by_its_description():
    fake = two_new_numbers()
    store = fake._addIpPhoneServices
    fake._addIpPhoneServices = lambda el: (store(el), "{not-a-pkid}")[1]  # stored, then an odd answer
    ran = services_run(fake)
    assert fake.kinds() == ["description", "addIpPhoneServices", "description"]  # never sent again
    (x_uuid,) = fake.described(X)
    (result,) = ran.run.results
    assert (result.item, result.outcome) == (WriteItem(ADD, number=X, service=x_uuid), MAYBE_DONE)
    assert result.reason.startswith("addIpPhoneServices returned a uuid that is not a pkid, never sent again; done")
    assert ran.run.stopped.kind == MAYBE_DONE


def test_a_value_that_would_send_an_empty_element_is_never_sent():
    fake = two_new_numbers()

    async def go():
        async with fake.client:
            _, services, selection = await prepared(fake)
            add = selection.adds[0]
            broken = replace(selection, adds=(replace(add, wanted=replace(add.wanted, ascii_name=" ")),))
            run = Run(fake.client, asyncio.Lock())
            await run.apply_services(broken, services)
            return run

    run = asyncio.run(go())
    assert fake.posts == [] and run.stopped.kind == BUG
    assert run.stopped.reason == (f"add {X}: a write with an empty value, xsi:nil or a control character is never "
                                  "sent: nothing sent")


@pytest.mark.parametrize("label", [
    pytest.param("Nou\x01veau", id="C0"), pytest.param("Nou\x07veau", id="bell"),
    pytest.param("Nouveau\x7f", id="DEL"), pytest.param("Nou\x9cveau", id="C1"),
])
def test_a_service_write_whose_name_has_a_control_character_is_never_sent(label, caplog):
    """A directory label set from the command line may hold one (cli.py label; wanted_service
    joins whitespace only). An add or an update that would carry it is a bug, never sent: the run
    stops (BUG) before any read or POST for it. The reasons and the log never quote the label."""
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    added = two_new_numbers()
    ran = services_run(added, labels={X: label})
    assert added.kinds() == [] and ran.run.results == [] and ran.run.faults == 0
    assert ran.run.stopped == Stop(BUG, f"add {X}: a write with an empty value, xsi:nil or a control character is "
                                        "never sent: nothing sent")
    renamed = renamed_and_new()  # +33140000101 added, then +33140000555's service renamed to the label
    ran = services_run(renamed, labels={X: "Bureau", Z: label})
    assert renamed.kinds() == ["description", "addIpPhoneServices", "service"]  # no count, no updateIpPhoneServices
    assert ran.outcomes() == [(ADD, X, DONE)] and ran.run.stopped.kind == BUG and ran.run.faults == 0
    assert ran.run.stopped.reason == (f"update {Z} service {U8[:8]}: a write with an empty value, xsi:nil or a "
                                      "control character is never sent: nothing sent")
    assert Z not in ran.work.copies and renamed.services[U8]["name"] == "Ancien"
    for text in (caplog.text, ran.run.stopped.reason):
        assert label not in text and "Nouveau" not in text and "veau" not in text


def test_ready_phones_skip_a_phone_whole_when_one_of_its_numbers_is_not_as_wanted():
    def change(number, device, service=None):
        return SubscriptionChange(number, device, False, service, "s" if service else None,
                                  device_pkid=device_pkid(device))

    def phone(device, **changes):
        return PhoneWork(device, device_pkid(device), "Cisco 8845", "SIP", **changes)

    phones = (
        phone("SEP000000000001", subscribe=(change(X, "SEP000000000001"),),
              rewrite=(change(Y, "SEP000000000001", U6),)),
        phone("SEP000000000002", unsubscribe=(change(X, "SEP000000000002", U5),)),  # X blocked: waits too
        phone("SEP000000000003", unsubscribe=(change(W, "SEP000000000003", U7),)),  # needs no copy
        phone("SEP000000000004", subscribe=(change(Z, "SEP000000000004"),)),  # its add was not reached
        phone("SEP000000000005", rewrite=(change(Y, "SEP000000000005", U6),)))
    work = ServiceWork(copies={Y: Copy(U6, Y, Y, line_service_url(URL, Y), Y)}, blocked={X: "its add got a SOAP fault"})
    ready, held = ready_phones(Selection(phones=phones), work)
    assert [p.device for p in ready] == ["SEP000000000003", "SEP000000000005"]
    assert [h.line() for h in held] == [
        f"SEP000000000001: its service for {X} is not as wanted (its add got a SOAP fault): skipped, planned again by "
        "the next run or pass",
        f"SEP000000000002: its service for {X} is not as wanted (its add got a SOAP fault): skipped, planned again by "
        "the next run or pass",
        f"SEP000000000004: its service for {Z} is not as wanted (its service write was not reached in this run): "
        "skipped, planned again by the next run or pass"]
    assert {h.kind for h in held} == {SERVICE_WAITS}


def test_no_label_service_name_or_copy_name_reaches_a_log_line_or_a_reason(caplog):
    """Directories named after people, their services named after them, a Self Care copy name, and
    CUCM faults that quote them: the log, the reasons, the holds and the stops name numbers,
    devices and 8-character uuids only. The whole fault text stays in ItemResult.detail."""
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    private = ["Élodie Cœur", "Jean Dupont", "Marie Curie", "Copie Self Care", "Ancien nom"]
    labels = {X: "Élodie Cœur", Z: "Jean Dupont", W: "Marie Curie"}
    fake = PhoneAxl().phone("SEP000000000001", X, Z).phone("SEP000000000002", W).phone("SEP000000000003", Z)
    fake.service(own_row(U8, Z, "Ancien nom")).service(own_row(U7, W, "Ancien nom"))
    fake.inject("addIpPhoneServices", "fault", text="Could not insert: duplicate value 'Élodie Cœur' in an INDEX")
    fake.inject("updateIpPhoneServices", "stored-timeout", target=U8)

    def self_care(f):  # +33140000444's update is then held (a profile's row); +33140000555's comes after it
        f.phone("UDP000000000009", tkclass="254", profiletype="1").subscribe(U7, "UDP000000000009",
                                                                              name="Copie Self Care")

    ran = services_run(fake, labels=labels, meanwhile=self_care)
    assert [r.outcome for r in ran.run.results] == [FAULT, MAYBE_DONE] and ran.run.held[0].kind == UPDATE_SUBSCRIBED
    texts = [caplog.text, ran.run.stopped.reason, *(r.reason for r in ran.run.results),
             *(h.line() for h in ran.run.held), *(h.line() for h in ready_phones(ran.selection, ran.work)[1]),
             *ran.work.blocked.values()]
    for text in texts:
        assert not any(name.casefold() in text.casefold() for name in private), text
    assert "Élodie Cœur" in ran.run.results[0].detail


# ----- The engine: one phone (3.5 steps 1 to 5, 7 and 8) ---------------------------------------

D1, D2, D3 = "SEP000000000001", "SEP000000000002", "SEP000000000003"
VVM = "Application:Cisco/VisualVoiceMail"
SERVICES_Z = ["description", "addIpPhoneServices", "service"]  # +33140000555's add
READS = ["phone", "lines", "getPhone"]  # one phone's reads, under the write lock
WRITTEN = READS + READS + ["updatePhone", "getPhone", "phone", "lines"]  # a phone written and checked


def office(**annuaires):
    """SEP…01 (+33140000101 and +33140000555) lists, in this order: Annuaires (another service,
    with `annuaires` for its row), « Mon nom » (its Self Care copy of +33140000101's service U5),
    VisualVoiceMail, +33140000900 (U6: no line has it any more) and an additional directory.
    SEP…02 (+33140000555) lists nothing. +33140000555 has no service yet. So: an add, then SEP…01
    gets a rewrite, a subscription and an unsubscription in one write, and SEP…02 a subscription."""
    fake = PhoneAxl().phone(D1, X, Z).phone(D2, Z)
    fake.service(service_row(U1, "Annuaires", MENU)).service(service_row(U2, "VisualVoiceMail", VVM))
    fake.service(service_row(U3, "Fournisseurs", SHARED)).service(own_row(U5, X, "Bureau")).service(own_row(U6, Y))
    fake.subscribe(U1, D1, **({"ascii": "Annuaires"} | annuaires)).subscribe(U5, D1, name="Mon nom")
    fake.subscribe(U2, D1).subscribe(U6, D1).subscribe(U3, D1, ascii="Fournisseurs")
    return fake


T0 = 1_764_000_000  # RisPort's TimeStamp (Unix seconds) of every phone's registration before the run


class FakeClock:
    """The run's monotonic clock and its pause: a pause moves the time on at once, and is
    recorded. Nothing really sleeps."""

    def __init__(self, now=1000.0):
        self.now, self.sleeps = now, []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)


@dataclass
class FakeRis:
    """RisPort (RisClient.select) on the fake clock. Each phone is, by `how`: "back" (registered;
    once an updatePhone is stored it restarts: not registered for `down` seconds, then registered
    with a newer TimeStamp), "unregistered" (switched off: before and after), "absent" (in no
    answer), "never" (registered, then never again after its restart) or "same" (registered
    again after its restart with no newer TimeStamp). A phone not set is "back", 10 s down.

    `fail(what, n...)`: the n-th queries (1-based) fail: "rate" (a RateControl fault), "error"
    (no node answered), "401", "403", or "incomplete" (a node did not answer: an answer marked
    incomplete, without the phone). `queries` records each query's time and names."""

    clock: FakeClock
    how: dict = field(default_factory=dict)
    restarted: dict = field(default_factory=dict)  # KEY -> the clock's time of its restart
    queries: list = field(default_factory=list)
    failures: dict = field(default_factory=dict)

    def phone(self, name, how="back", down=10.0):
        self.how[name.upper()] = (how, down)
        return self

    def fail(self, what, *at):
        for n in at:
            self.failures[n] = what
        return self

    def restart(self, name):
        self.restarted[name.upper()] = self.clock()

    def registration(self, name):
        how, down = self.how.get(name.upper(), ("back", 10.0))
        if how == "absent":
            return None
        at = self.restarted.get(name.upper())
        if how == "unregistered":
            status, stamp = "UnRegistered", T0
        elif at is None:
            status, stamp = "Registered", T0
        elif how == "never" or self.clock() < at + down:
            status, stamp = "UnRegistered", T0 + int(at)
        elif how == "same":
            status, stamp = "Registered", T0
        else:
            status, stamp = "Registered", T0 + int(at + down)
        return risport.Registration(name, status, ("10.0.0.1",), "cucm-pub", stamp, model="Cisco 8845")

    async def select(self, names):
        names = list(names)
        self.queries.append((self.clock(), tuple(names)))
        what = self.failures.get(len(self.queries))
        if what == "rate":
            raise soap.CucmRateLimited("RateControl: Exceeded allowed rate for Reporting")
        if what == "error":
            raise soap.CucmError("no RisPort70 node answered: timed out")
        if what == "401":
            raise soap.CucmAuthError("HTTP 401: CUCM refused the user or password", retry_in=2100)
        if what == "403":
            raise soap.CucmForbidden("HTTP 403: the user lacks a role")
        found = risport.Selection()
        if what == "incomplete":
            found.complete = False
            found.problems.append("node(s) did not answer: cucm-sub (Unknown)")
            return found
        for name in names:
            registration = self.registration(name)
            if registration is not None:
                found.devices[name.upper()] = registration
        return found

    def times(self, name=None):
        """The times of the queries (of one phone's)."""
        return [t for t, names in self.queries if name is None or name in names]

    def most_in_a_minute(self):
        """The most queries in any 60 s: [t, t + 60) from each query."""
        times = self.times()
        return max((sum(1 for u in times if t <= u < t + 60) for t in times), default=0)


@dataclass
class PhoneRan(Ran):
    read: PlanRead | None = None
    ris: FakeRis | None = None
    clock: FakeClock | None = None
    report: Report | None = None

    def held(self, device):
        return [h for h in self.run.held if h.device == device]


def phones_run(fake, labels=None, meanwhile=None, lock=None, region="FR", ris=None, whole=False, **kw):
    """Plan and select from fresh reads, then apply_services and apply_phones, as a run does; with
    `whole`, the run's own apply (removals included), which gives the report. RisPort is `ris` (a
    FakeRis; by default every phone is registered, and back 10 s after its write) on its fake
    clock, which the run's clock and pause are too. The plan's requests are forgotten;
    `meanwhile(fake)` changes CUCM between the plan's read and the writes."""
    labels = {X: "Bureau"} if labels is None else labels
    ris = ris or FakeRis(FakeClock())
    fake.on_restart = ris.restart

    async def go():
        async with fake.client:
            carriers = await lineservices.read_carriers(fake.client, region)
            services = await load_services(fake.client)
            plan = plan_line_services(carriers, services, URL, labels)
            holds = await read_holds(fake.client, plan_pkids(plan))
            selection = select(plan, services, holds.devices, labels=labels, phone_base_url=URL, tried=TRIED)
            read = PlanRead(carriers, services, holds, URL, region)
            fake.posts.clear()
            if meanwhile is not None:
                meanwhile(fake)
            run = Run(fake.client, lock or asyncio.Lock(), ris=ris, clock=ris.clock, pause=ris.clock.sleep, **kw)
            if whole:
                return PhoneRan(plan, services, selection, run, None, read, ris, ris.clock,
                                await run.apply(selection, read))
            work = await run.apply_services(selection, services)
            await run.apply_phones(selection, work, read)
            return PhoneRan(plan, services, selection, run, work, read, ris, ris.clock)

    ran = asyncio.run(go())
    fake.check()
    return ran


def sent(uuid_, service, name, url, ascii=""):
    """One entry of an updatePhone body, as CUCM took them in step 8."""
    xml = (f'<service><telecasterServiceName uuid="{{{uuid_.upper()}}}">{escape(service)}</telecasterServiceName>'
           f"<name>{escape(name)}</name><url>{escape(url)}</url><urlButtonIndex>0</urlButtonIndex>")
    return xml + (f"<serviceNameAscii>{escape(ascii)}</serviceNameAscii>" if ascii else "") + "</service>"


def services_sent(body):
    return body.split("<ns:updatePhone>", 1)[1].split("</ns:updatePhone>", 1)[0]


def test_a_phone_is_written_once_with_every_entry_as_read_and_only_the_planned_changes(caplog):
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    fake = office()
    old_rows = {r["pkid"] for r in fake.rows}
    journal, stopper = Journal(), Stopper()
    ran = phones_run(fake, on_write=journal, should_stop=stopper)
    assert fake.kinds() == SERVICES_Z + WRITTEN + WRITTEN
    (z_uuid,) = fake.described(Z)
    first, second = fake.bodies("updatePhone")
    # Foreign services, the additional directory and ASCII names go back value for value, in getPhone's
    # order; the rewrite takes the directory's name and the template; the new entry comes last; the
    # unsubscribed one is gone; getPhone's read-only extras are never sent.
    assert services_sent(first) == (
        f"<name>{D1}</name><services>" + sent(U1, "Annuaires", "Annuaires", MENU, "Annuaires")
        + sent(U5, "Bureau", "Bureau", LINE5, "Bureau") + sent(U2, "VisualVoiceMail", "VisualVoiceMail", VVM)
        + sent(U3, "Fournisseurs", "Fournisseurs", SHARED, "Fournisseurs")
        + sent(z_uuid, Z, Z, line_service_url(URL, Z), Z) + "</services>")
    assert "&amp;name=#DEVICENAME#" in first and "priority" not in first and "phoneService" not in first
    assert services_sent(second) == (f"<name>{D2}</name><services>"
                                     + sent(z_uuid, Z, Z, line_service_url(URL, Z), Z) + "</services>")
    # CUCM created the rows again: new pkids, the lists as sent.
    assert [(r["service"], r["subname"]) for r in fake.rows_of(D1)] == [
        (U1, "Annuaires"), (U5, "Bureau"), (U2, "VisualVoiceMail"), (U3, "Fournisseurs"), (z_uuid, Z)]
    assert not old_rows & {r["pkid"] for r in fake.rows}
    phones = [r for r in ran.run.results if r.item.op == PHONE_WRITE]
    assert [(r.item, r.outcome) for r in phones] == [(WriteItem(PHONE_WRITE, device=D1), DONE),
                                                     (WriteItem(PHONE_WRITE, device=D2), DONE)]
    assert phones[0].reason == f"+1 -1 ~1 for {X}, {Z}, {Y}" and phones[1].reason == f"+1 -0 ~0 for {Z}"
    done = phones[0]
    assert [e.name for e in done.phone_before] == ["Annuaires", "Mon nom", "VisualVoiceMail", Y, "Fournisseurs"]
    assert len(done.phone_sent) == 5 and done.phone_after == done.phone_sent  # as read back
    assert [phase for item, phase in journal.calls if item.op == PHONE_WRITE] == [BEFORE, DONE, BEFORE, DONE]
    # The add: before it, under the lock, and right before its POST; each phone: before it, at each of its two
    # holds of the lock, and right before its POST.
    assert stopper.asked == 3 + 4 * 2
    assert ran.run.stopped is None and ran.run.held == [] and ran.run.faults == 0
    assert f"phone {D1}: done: +1 -1 ~1 for {X}, {Z}, {Y}" in caplog.text
    for name in ("Mon nom", "Bureau", "Annuaires", "Fournisseurs", "VisualVoiceMail"):
        assert name not in caplog.text

    async def again():  # the next plan, from fresh reads, has no phone left to write
        fake.reconnect()
        async with fake.client:
            return await prepared(fake)

    _, _, selection = asyncio.run(again())
    assert (selection.adds, selection.updates, selection.phones) == ((), (), ())
    assert [r.service.uuid for r in selection.removals] == [U6]  # its row went: the service goes last (3.4)


def test_a_foreign_entry_goes_back_with_its_edge_spaces_and_the_run_file_keeps_them(tmp_path):
    """A Self Care copy named "  Annuaires" (leading spaces sort it first on the phone): getPhone's
    texts are never stripped, so it goes back as read, and the before list a restore would send
    is the one CUCM had. A template with an edge space, which the SQL gives stripped, does not make
    its copy stale."""
    fake = office(name="  Annuaires", ascii="Annuaires ", url=MENU + " ")
    fake.services[U1]["url"] = MENU + " "
    run_file = RunFile(tmp_path, actor="job", now=lambda: NOW)
    ran = phones_run(fake, run_file=run_file)
    assert [(r.item.device, r.outcome) for r in ran.run.results if r.item.op == PHONE_WRITE] == [(D1, DONE), (D2, DONE)]
    first = fake.bodies("updatePhone")[0]
    assert services_sent(first).startswith(f"<name>{D1}</name><services>"
                                           + sent(U1, "Annuaires", "  Annuaires", MENU + " ", "Annuaires "))
    assert (fake.rows_of(D1)[0]["subname"], fake.rows_of(D1)[0]["ascii"]) == ("  Annuaires", "Annuaires ")
    done = ran.run.results[1]
    assert done.phone_before[0] == PhoneEntry(U1, "Annuaires", "  Annuaires", MENU + " ", 0, "", "Annuaires ")
    assert done.phone_after == done.phone_sent and done.phone_sent[0] == done.phone_before[0]
    record = read_run_file(run_file.path)["writes"][1]
    assert entries_from(record["before"])[0] == done.phone_before[0] and record["before"][0]["name"] == "  Annuaires"


def test_a_cucm_that_trims_what_it_stores_is_seen_by_the_after_check():
    fake = office(name="  Annuaires")
    store = fake._updatePhone

    def trimming(el):  # CUCM stores the copy names without their edge spaces
        answer = store(el)
        for r in fake.rows:
            r.update(subname=r["subname"].strip())
        return answer

    fake._updatePhone = trimming
    ran = phones_run(fake)
    assert fake.kinds() == SERVICES_Z + WRITTEN  # SEP…02: nothing
    result = ran.run.results[-1]
    assert (result.item.device, result.outcome) == (D1, DIFFERS)
    assert ran.run.stopped == Stop(DIFFERS, f"phone {D1} read back: getPhone gives another list than sent")


class Recorded:
    """A write lock that records when it is taken and let go, and calls `entered(count)` once it is."""

    def __init__(self, entered=None):
        self.lock, self.events, self.entered = asyncio.Lock(), [], entered

    def locked(self):
        return self.lock.locked()

    async def __aenter__(self):
        await self.lock.acquire()
        self.events.append("take")
        if self.entered is not None:
            self.entered(self.events.count("take"))

    async def __aexit__(self, *exc):
        self.events.append("free")
        self.lock.release()


def test_each_phone_holds_the_write_lock_twice_and_every_request_is_made_under_it():
    """An admin's Publish waits for one hold of the lock at most (3.11): a phone takes it for its
    reads and checks, lets it go (RisPort is read outside it, 3.5 step 6), then takes it again for
    its reads, its POST and its after-check."""
    lock = Recorded()
    seen, asked = [], []
    fake = office()
    for kind in ("phone", "lines", "getPhone", "updatePhone"):
        fake.hook(kind, lambda f, kind=kind: seen.append((kind, lock.locked())), call=None)
    ran = phones_run(fake, lock=lock, should_stop=lambda: asked.append(lock.locked()))
    assert [r.outcome for r in ran.run.results] == [DONE] * 3
    assert all(locked for _, locked in seen) and len(seen) == 2 * len(WRITTEN)
    assert lock.events == ["take", "free"] * (1 + 2 * 2)  # the add once, each phone twice
    assert asked == [False, True, True] + [False, True, True, True] * 2


@pytest.mark.parametrize("change, kind, reason", [
    pytest.param(lambda d, rows: d.update(logins=1), EM_LOGIN, "an Extension Mobility login is active", id="login"),
    pytest.param(lambda d, rows: rows[2].update(parameters=1), PARAMETERS,
                 "1 service parameter row (an update would delete it)", id="parameter-row"),
    pytest.param(lambda d, rows: rows[0].update(button=2), BUTTONS,
                 "1 Service URL button: a round trip of buttons is untested", id="button-row"),
    pytest.param(lambda d, rows: d.update(pkid=device_pkid("SEP0000000000AA")), NOT_READ,
                 "CUCM gave no row for it (deleted, or deleted and created again?)", id="gone"),
    pytest.param(lambda d, rows: d.update(name="SEP0000000000AA"), RENAMED,
                 "its name in CUCM is not the one the plan read", id="renamed"),
    pytest.param(lambda d, rows: d.update(tkclass="254"), PROFILE,
                 "a device profile: only phones are written (updateDeviceProfile is untested)", id="profile"),
    pytest.param(lambda d, rows: d.update(model="Cisco 7925", protocol="SCCP"), CHANGED,
                 "CUCM changed since the read (its model or protocol is not the one the hold read gave): skipped, "
                 "planned again by the next run or pass", id="model"),
])
def test_the_phones_sql_read_just_before_its_write_holds_it_with_no_getphone_and_no_post(change, kind, reason):
    """An EM login that starts, a parameter row that appears, the device gone or changed since the
    hold read: the phone is held, the others go on."""
    fake = office()
    ran = phones_run(fake, meanwhile=lambda f: change(f.devices[D1], f.rows_of(D1)))
    assert fake.kinds() == SERVICES_Z + ["phone", "lines"] + WRITTEN
    assert [b for b in fake.bodies("updatePhone") if D1 in b] == []
    (hold,) = ran.held(D1)
    assert (hold.kind, hold.reason) == (kind, reason)
    assert ran.run.stopped is None and ran.run.results[-1].item.device == D2


@pytest.mark.parametrize("scene, meanwhile, kind, reason", [
    pytest.param(dict(shown={"urlButtonIndex": None}), None, BUTTONS,
                 f"entry 1 (service {U1[:8]}) is a Service URL button: a round trip of buttons is untested",
                 id="button-not-read"),
    pytest.param(dict(shown={"urlButtonIndex": "x"}), None, BUTTONS,
                 f"entry 1 (service {U1[:8]}) is a Service URL button: a round trip of buttons is untested",
                 id="button-not-digits"),
    pytest.param(dict(shown={"urlLabel": "Directory"}), None, BUTTONS,
                 f"entry 1 (service {U1[:8]}) is a Service URL button: a round trip of buttons is untested",
                 id="url-label"),
    pytest.param(dict(shown={"uuid": None}), None, ENTRY, "entry 1 has no service uuid of the usual form",
                 id="no-uuid"),
    pytest.param(dict(shown={"name": None}), None, ENTRY, f"entry 1 (service {U1[:8]}) has an empty name or URL",
                 id="empty-name"),
    pytest.param(dict(url="http://old.example.net/pdm/phone/menu?name=#DEVICENAME#"), None, STALE,
                 f"stale copy of service {U1[:8]}: Update Subscriptions on it in CUCM first", id="stale-copy"),
    pytest.param({}, lambda f: f.subscribe(U1, D1), DUPLICATE, f"service {U1[:8]} is listed twice", id="twice"),
    pytest.param({}, lambda f: f.service(service_row(U4, "Intercom", "http://x.test/i")).subscribe(U4, D1), STALE,
                 f"service {U4[:8]} is not among the services read", id="service-not-read"),
])
def test_what_getphone_gives_holds_the_phone_with_no_post(scene, meanwhile, kind, reason):
    """A button that is not read as 0 holds the phone as a button above 0 does; so do a URL label,
    an entry without a uuid or a name, a stale copy of a foreign service, a service listed twice,
    and a service that was not read."""
    fake = office(**scene)
    ran = phones_run(fake, meanwhile=meanwhile)
    assert fake.kinds() == SERVICES_Z + READS + WRITTEN
    (hold,) = ran.held(D1)
    assert (hold.kind, hold.reason) == (kind, reason)
    assert len(fake.bodies("updatePhone")) == 1 and ran.run.stopped is None


@pytest.mark.parametrize("scene, meanwhile, device, reason", [
    pytest.param(lambda f: f.rows_of(D1)[2]["shown"].update(listed=False), None, D1,
                 "getPhone's list is not its subscription rows", id="getphone-misses-a-row"),
    # A second row of the same service, button 0, that getPhone does not list: the same pairs as a
    # set, not as a multiset (the update would drop the hidden row).
    pytest.param(lambda f: f.subscribe(U2, D1, shown={"listed": False}), None, D1,
                 "getPhone's list is not its subscription rows", id="sql-row-twice"),
    pytest.param(None, lambda f: f.subscribe(U5, D2, name="Copie Self Care"), D2,
                 "its entries of PDM's directory services are not those the plan read",
                 id="self-care-subscribed"),
    pytest.param(None, lambda f: f.devices[D2]["lines"].append((2, "\\" + W, None)), D2,
                 "its lines give other numbers than the plan read", id="line-added"),
    pytest.param(None, lambda f: f.devices[D2]["lines"].__setitem__(0, (1, "2556", "+33140000XXX")), D2,
                 "its lines give other numbers than the plan read", id="mask-changed"),
])
def test_a_phone_that_changed_since_the_plans_read_is_skipped_with_no_post(scene, meanwhile, device, reason):
    """The cross-checks (3.5 step 3): getPhone against the SQL rows, PDM's own entries and the
    phone's numbers against the plan's read. A mismatch skips the phone: no POST, and the next run
    or pass plans it again."""
    fake = office()
    if scene is not None:
        scene(fake)
    ran = phones_run(fake, meanwhile=meanwhile)
    (hold,) = ran.held(device)
    assert (hold.kind, hold.line()) == (CHANGED, f"{device}: CUCM changed since the read ({reason}): skipped, planned "
                                                 "again by the next run or pass")
    assert [device in b for b in fake.bodies("updatePhone")] == [False]
    expected = [READS, WRITTEN] if device == D1 else [WRITTEN, READS]
    assert fake.kinds() == SERVICES_Z + expected[0] + expected[1]


def test_a_mask_that_still_gives_the_same_number_changes_nothing():
    fake = office()
    ran = phones_run(fake, meanwhile=lambda f: f.devices[D2]["lines"].__setitem__(0, (1, "555", "+33140000XXX")))
    assert ran.run.held == [] and fake.kinds() == SERVICES_Z + WRITTEN + WRITTEN


def test_a_row_gone_between_the_phones_sql_read_and_its_getphone_skips_it():
    """Someone else's write between the two reads of one hold of the lock (3.16: a change between
    the SQL read and getPhone): getPhone's list no longer matches the rows, so the phone is skipped,
    with no POST, and the others go on."""
    fake = office().hook("getPhone", lambda f: f.rows.remove(f.rows_of(D1)[2]), target=D1)  # VisualVoiceMail's row
    ran = phones_run(fake)
    (hold,) = ran.held(D1)
    assert (hold.kind, hold.reason) == (CHANGED, "CUCM changed since the read (getPhone's list is not its "
                                                 "subscription rows): skipped, planned again by the next run or pass")
    assert fake.kinds() == SERVICES_Z + READS + WRITTEN and ran.run.stopped is None


def new_row_pkids(f):
    for r in f.rows_of(D1):
        r["pkid"] = str(uuid.uuid4())  # the same list written again by someone else: CUCM made new rows


@pytest.mark.parametrize("kind, target, fn", [
    pytest.param("phone", P1, new_row_pkids, id="rows-made-again"),
    pytest.param("lines", P1, lambda f: f.devices[D1]["lines"].__setitem__(0, (1, "101", "+33140000XXX")),
                 id="line-changed"),
    pytest.param("getPhone", D1, lambda f: f.rows_of(D1)[2].update(subname="Autre nom"), id="copy-renamed"),
])
def test_a_change_between_the_first_reads_and_those_just_before_the_write_skips_the_phone(kind, target, fn):
    fake = office().hook(kind, fn, target=target, call=2)
    ran = phones_run(fake)
    (hold,) = ran.held(D1)
    assert (hold.kind, hold.reason) == (CHANGED, "CUCM changed since the read (between its first reads and those "
                                                 "just before its write): skipped, planned again by the next run or "
                                                 "pass")
    assert fake.kinds() == SERVICES_Z + READS + READS + WRITTEN  # SEP…01: no POST
    assert ran.run.stopped is None


def test_a_stop_asked_while_a_phone_is_read_or_waits_for_the_lock_sends_nothing_for_it():
    stopper = Stopper()
    fake = office().hook("getPhone", lambda f: setattr(stopper, "now", True), target=D1)
    ran = phones_run(fake, should_stop=stopper)
    assert fake.kinds() == SERVICES_Z + READS  # its second hold of the lock asks first
    assert ran.run.stopped == Stop(ASKED, "stop asked: nothing more is sent")
    assert [r.item.op for r in ran.run.results] == [ADD]
    waiting = Stopper()
    lock = Recorded(entered=lambda count: count == 3 and setattr(waiting, "now", True))  # SEP…01's second hold
    fake = office()
    ran = phones_run(fake, lock=lock, should_stop=waiting)
    assert fake.kinds() == SERVICES_Z + READS and ran.run.stopped.kind == ASKED
    assert lock.events == ["take", "free"] * 3


@pytest.mark.parametrize("hold, reads", [
    pytest.param(2, [], id="first-hold"),
    pytest.param(3, READS, id="second-hold"),
])
def test_a_stop_asked_while_a_phone_waits_for_the_lock_reads_or_stores_nothing_more_for_it(hold, reads):
    """A Stop that comes while SEP…01 waits for its first hold of the lock: not even read. For its
    second hold: read once, then nothing. Either way no write-log row: on_write(item, BEFORE) is the
    row "in flight" that the job counts as a write of the phone, so it comes only with a POST."""
    waiting, journal = Stopper(), Journal()
    lock = Recorded(entered=lambda count: count == hold and setattr(waiting, "now", True))
    fake = office()
    ran = phones_run(fake, lock=lock, should_stop=waiting, on_write=journal)
    assert fake.kinds() == SERVICES_Z + reads and ran.run.stopped == Stop(ASKED, "stop asked: nothing more is sent")
    assert lock.events == ["take", "free"] * hold
    assert [(item.op, phase) for item, phase in journal.calls] == [(ADD, BEFORE), (ADD, DONE)]


def test_a_phone_write_that_cannot_be_stored_first_is_not_sent(caplog):
    caplog.set_level(logging.ERROR, logger="voicepdm")
    fake = office()
    ran = phones_run(fake, on_write=Journal(fail=lambda item, phase: item.op == PHONE_WRITE and phase == BEFORE))
    assert fake.kinds() == SERVICES_Z + READS + READS  # no updatePhone
    assert ran.run.stopped == Stop(STORE, f"{D1}: its phone could not be stored before it was sent: nothing sent "
                                          "(OperationalError)")
    settled = office()
    ran = phones_run(settled, on_write=Journal(fail=lambda item, phase: item.op == PHONE_WRITE and phase == DONE))
    assert settled.kinds() == SERVICES_Z + WRITTEN  # SEP…02: nothing
    assert ran.run.stopped.kind == STORE and "could not be stored once done" in caplog.text


def four_phones():
    """SEP…00 to SEP…03, each with its own number, whose service exists: one subscription each."""
    fake = PhoneAxl()
    for i, uuid_ in enumerate((U5, U6, U7, U8)):
        fake.phone(f"SEP00000000000{i}", number(i)).service(own_row(uuid_, number(i)))
    return fake


def test_a_soap_fault_on_one_phone_lets_the_others_go_on():
    fake = four_phones().inject("updatePhone", "fault", target="SEP000000000002", text=QUOTED)
    journal = Journal()
    ran = phones_run(fake, labels={}, on_write=journal)
    assert [(r.item.device, r.outcome) for r in ran.run.results] == [
        ("SEP000000000000", DONE), ("SEP000000000001", DONE), ("SEP000000000002", FAULT), ("SEP000000000003", DONE)]
    fault = ran.run.results[2]
    assert fault.reason == "refused by CUCM: Could not insert new row - duplicate value" and "'Bureau'" in fault.detail
    assert fault.phone_sent is not None and fault.phone_after is None
    assert (fault.item, FAULT) in journal.calls and ran.run.faults == 1 and ran.run.stopped is None
    assert fake.rows_of("SEP000000000002") == []  # not stored
    # CUCM's own refusal: a service deleted just before the write.
    gone = four_phones().hook("updatePhone", lambda f: f.services.pop(U5), target="SEP000000000000")
    ran = phones_run(gone, labels={})
    assert [r.outcome for r in ran.run.results] == [FAULT, DONE, DONE, DONE]
    assert ran.run.results[0].reason.startswith("refused by CUCM: Item not valid: The specified IP Phone Service")


def test_the_third_soap_fault_stops_the_run_counting_the_service_writes():
    fake = four_phones().inject("updatePhone", "fault", call=None)
    ran = phones_run(fake, labels={})
    assert [r.outcome for r in ran.run.results] == [FAULT] * 3
    assert ran.run.stopped == Stop(FAULTS, "3 SOAP faults in this run, the last on phone SEP000000000002: nothing more "
                                           "is sent")
    assert fake.kinds() == WRITTEN[:-3] * 3  # SEP…03: not even read
    shared = four_phones()
    shared.services.pop(U8)  # +33140010003's service is added first, and faults
    shared.inject("addIpPhoneServices", "fault").inject("updatePhone", "fault", call=None)
    ran = phones_run(shared, labels={})
    assert [(r.item.op, r.outcome) for r in ran.run.results] == [(ADD, FAULT), (PHONE_WRITE, FAULT),
                                                                 (PHONE_WRITE, FAULT)]
    assert ran.run.stopped.kind == FAULTS and ran.held("SEP000000000003")[0].kind == SERVICE_WAITS


@pytest.mark.parametrize("status, refusal", [
    pytest.param("401", "CUCM refused PDM's password (HTTP 401)", id="401"),
    pytest.param("403", "CUCM refused PDM: the API user lacks a role (HTTP 403)", id="403"),
])
def test_a_refused_phone_write_stops_the_run_at_once(status, refusal):
    fake = office().inject("updatePhone", status)
    ran = phones_run(fake)
    assert fake.kinds() == SERVICES_Z + READS + READS + ["updatePhone"]
    assert ran.run.results[-1].outcome == REFUSED and ran.run.results[-1].reason == refusal
    assert ran.run.stopped == Stop(REFUSED, f"phone {D1}: {refusal}: nothing more is sent")
    before = office().inject("getPhone", status)
    ran = phones_run(before)
    assert before.kinds() == SERVICES_Z + READS and ran.run.stopped.kind == REFUSED
    assert [r.item.op for r in ran.run.results] == [ADD]


NOT_WRITTEN = "not done: read back as before"
AFTER = ["updatePhone", "getPhone", "phone", "lines"]


@pytest.mark.parametrize("what, read_back, error, verdict", [
    pytest.param("timeout", None, "ReadTimeout: timed out", NOT_WRITTEN, id="time-out"),
    pytest.param("503", None, "HTTP 503: CUCM is throttling requests", NOT_WRITTEN, id="503"),
    pytest.param("rate", None, "AXL Exceeded allowed rate for Reporting: retry later", NOT_WRITTEN, id="rate-fault"),
    pytest.param("404", None, "HTTP 404 from CUCM", NOT_WRITTEN, id="404"),
    pytest.param("not-xml", None, "HTTP 502: the response is not XML", NOT_WRITTEN, id="not-xml"),
    # XML defusedxml refuses, or a multi-byte encoding: a ValueError after the POST, never "not sent".
    pytest.param("entities", None, "HTTP 200: the response is not XML", NOT_WRITTEN, id="entities"),
    pytest.param("shift-jis", None, "HTTP 200: the response is not XML", NOT_WRITTEN, id="multi-byte-encoding"),
    pytest.param("stored-entities", None, "HTTP 200: the response is not XML", "done: read back as sent",
                 id="stored-entities"),
    pytest.param("stored-timeout", None, "ReadTimeout: timed out", "done: read back as sent", id="stored"),
    pytest.param("stored-timeout", ("getPhone", "fault"), "ReadTimeout: timed out",
                 "unknown: the read-back failed (Item not valid", id="unread"),
    pytest.param("stored-timeout", ("getPhone", lambda f: f.rows_of(D1)[0].update(subname="ANNUAIRES")),
                 "ReadTimeout: timed out", "unknown: read back neither as sent nor as before", id="neither"),
    # The list as before, but its rows made again (new pkids): someone wrote it meanwhile, so not "not done".
    pytest.param("timeout", ("phone", new_row_pkids), "ReadTimeout: timed out",
                 "unknown: read back neither as sent nor as before", id="as-before-rows-made-again"),
])
def test_a_maybe_done_phone_write_is_never_resent_read_back_once_then_the_run_stops(what, read_back, error, verdict):
    fake = office().inject("updatePhone", what, target=D1)
    if read_back is not None:
        kind, change = read_back
        target = D1 if kind == "getPhone" else P1
        if callable(change):
            fake.hook(kind, change, target=target, call=3)
        else:
            fake.inject(kind, change, target=target, call=3)
    journal = Journal()
    ran = phones_run(fake, on_write=journal)
    read_back_failed = read_back is not None and not callable(read_back[1])
    # One attempt, one read-back (getPhone, then the SQL, unless getPhone failed), then nothing.
    assert fake.kinds() == SERVICES_Z + READS + READS + (AFTER[:2] if read_back_failed else AFTER)
    result = ran.run.results[-1]
    assert (result.item, result.outcome) == (WriteItem(PHONE_WRITE, device=D1), MAYBE_DONE)
    assert result.reason.startswith(f"{error}, never sent again; {verdict}")
    assert ran.run.stopped.kind == MAYBE_DONE
    assert ran.run.stopped.reason.startswith(f"phone {D1} maybe done ({verdict}")
    assert journal.calls[-1] == (result.item, MAYBE_DONE) and result.phone_sent is not None


@pytest.mark.parametrize("kind, fn, problem", [
    pytest.param("getPhone", lambda f: f.rows_of(D1)[0].update(subname="ANNUAIRES"),
                 "getPhone gives another list than sent", id="name-normalised"),
    pytest.param("getPhone", lambda f: f.rows.append(dict(f.rows_of(D1)[0], pkid="twice")),
                 "getPhone gives another list than sent", id="entry-twice"),
    pytest.param("getPhone", lambda f: f.subscribe(U2, D1, shown={"listed": False}),
                 "its subscription rows are not the list sent", id="row-getphone-hides"),
    pytest.param("phone", lambda f: f.rows_of(D1)[0].update(parameters=1), "it has service parameter rows",
                 id="parameter-row"),
    pytest.param("phone", lambda f: f.devices[D1].update(pkid=device_pkid("SEP0000000000AA")),
                 "its SQL read gave no row", id="gone"),
])
def test_a_phone_read_back_other_than_sent_stops_the_run(kind, fn, problem):
    fake = office().hook(kind, fn, target=D1 if kind == "getPhone" else P1, call=3)
    ran = phones_run(fake)
    assert fake.kinds() == SERVICES_Z + WRITTEN  # SEP…02: nothing
    result = ran.run.results[-1]
    assert (result.outcome, result.reason) == (DIFFERS, f"read back: {problem}")
    assert ran.run.stopped == Stop(DIFFERS, f"phone {D1} read back: {problem}") and result.phone_after is not None


@pytest.mark.parametrize("kind, what", [
    ("getPhone", "503"), ("getPhone", "rate"), ("getPhone", "fault"), ("getPhone", "timeout"), ("getPhone", "401"),
    ("phone", "503"), ("lines", "fault"),
])
def test_a_phone_whose_read_after_its_write_fails_is_written_not_checked(kind, what):
    fake = office().inject(kind, what, target=D1 if kind == "getPhone" else P1, call=3)
    ran = phones_run(fake)
    result = ran.run.results[-1]
    assert (result.item.device, result.outcome) == (D1, UNCHECKED)
    assert result.reason.startswith("the read-back failed (")
    assert ran.run.stopped.kind == UNCHECKED
    assert ran.run.stopped.reason.startswith(f"phone {D1} written, not checked: the read-back failed (")
    assert fake.kinds().count("updatePhone") == 1  # never slept off under the lock, never resent


def test_a_getphone_without_the_phones_services_after_the_write_leaves_it_not_checked():
    fake = office().inject("getPhone", "answer", target=D1, call=3, text=f"<phone><name>{D1}</name></phone>")
    ran = phones_run(fake)
    assert ran.run.stopped.kind == UNCHECKED and f"getPhone {D1}: 0 <services> where one was" in ran.run.stopped.reason


ODD_ROWS = xml_rows([phone_row("s1", U5, "0"), phone_row("s2", U6, "0", modelname="Cisco 7925")])


@pytest.mark.parametrize("kind, what, text, held, stop", [
    pytest.param("getPhone", "fault", None, "getPhone failed (Item not valid: The specified IP Phone Service was not "
                 "found): skipped", None, id="getphone-fault"),
    pytest.param("getPhone", "answer", f"<phone><name>{D1}</name></phone>", "getPhone failed (getPhone "
                 f"{D1}: 0 <services> where one was", None, id="no-services"),
    pytest.param("phone", "answer", ODD_ROWS, "its SQL read does not add up (the phone read gave rows that disagree "
                 "on the device): skipped", None, id="rows-disagree"),
    pytest.param("phone", "503", None, None, (READ, "its SQL read failed (HTTP 503: CUCM is throttling requests)"),
                 id="sql-503"),
    pytest.param("lines", "timeout", None, None, (READ, "its SQL read failed (ReadTimeout: timed out)"),
                 id="lines-time-out"),
    pytest.param("phone", "fault", None, None, (READ, "its SQL read failed (Item not valid"), id="sql-fault"),
    pytest.param("getPhone", "503", None, None, (READ, "getPhone failed (HTTP 503: CUCM is throttling requests)"),
                 id="getphone-503"),
    pytest.param("getPhone", "rate", None, None, (READ, "getPhone failed (AXL Exceeded allowed rate"),
                 id="getphone-rate"),
])
def test_a_read_failing_before_a_phone_write_skips_the_phone_or_stops_the_run(kind, what, text, held, stop):
    """A getPhone fault, an answer without <services>, or SQL rows that do not add up skip that
    phone; any other failed read stops the run (3.7). Under the write lock a throttle is never
    slept off: one request, then the run stops, with nothing sent for that phone."""
    kw = {} if text is None else {"text": text}
    fake = office().inject(kind, what, target=D1 if kind == "getPhone" else P1, **kw)
    ran = phones_run(fake)
    assert [b for b in fake.bodies("updatePhone") if D1 in b] == []
    if held is not None:
        (hold,) = ran.held(D1)
        assert hold.kind == UNREADABLE and hold.reason.startswith(held)
        assert ran.run.stopped is None and ran.run.results[-1].item.device == D2
    else:
        kind_, why = stop
        assert ran.run.stopped.kind == kind_ and ran.run.stopped.reason.startswith(f"phone {D1}: {why}")
        assert ran.run.stopped.reason.endswith(": nothing sent") and ran.run.results[-1].item.op == ADD
        assert fake.kinds()[len(SERVICES_Z):] == READS[:READS.index(kind) + 1]  # one request, never resent


def device_gone(f):
    f.devices[D1].update(pkid=device_pkid("SEP0000000000AA"))  # deleted, and created again with another pkid


@pytest.mark.parametrize("kind, what, text, reads, stop, held", [
    pytest.param("phone", "503", None, ["phone"], (READ, "its SQL read failed (HTTP 503: CUCM is throttling"), None,
                 id="sql-503"),
    pytest.param("lines", "timeout", None, ["phone", "lines"], (READ, "its SQL read failed (ReadTimeout"), None,
                 id="lines-time-out"),
    pytest.param("getPhone", "rate", None, READS, (READ, "getPhone failed (AXL Exceeded allowed rate"), None,
                 id="getphone-rate"),
    pytest.param("getPhone", "401", None, READS, (REFUSED, "getPhone failed (HTTP 401"), None, id="getphone-401"),
    pytest.param("getPhone", "fault", None, READS, None, (UNREADABLE, "getPhone failed (Item not valid"),
                 id="getphone-fault"),
    pytest.param("getPhone", "answer", f"<phone><name>{D1}</name></phone>", READS, None,
                 (UNREADABLE, f"getPhone failed (getPhone {D1}: 0 <services>"), id="no-services"),
    pytest.param("phone", "answer", ODD_ROWS, ["phone", "lines"], None,
                 (UNREADABLE, "its SQL read does not add up (the phone read gave rows that disagree"),
                 id="rows-disagree"),
    pytest.param("phone", device_gone, None, ["phone", "lines"], None,
                 (NOT_READ, "CUCM gave no row for it (deleted, or deleted and created again?)"), id="gone"),
    pytest.param("getPhone", lambda f: f.rows_of(D1)[0].update(ascii="ANNUAIRES"), None, READS, None,
                 (CHANGED, "CUCM changed since the read (between its first reads and those just before its write)"),
                 id="changed"),
])
def test_a_read_just_before_a_phone_write_that_fails_or_differs_sends_nothing_and_stores_no_write(
        kind, what, text, reads, stop, held):
    """3.5 step 7: the reads of the second hold of the lock, which never sleep in the job. A failed
    request stops the run; an unusable answer, the device gone or a change since the first reads
    skips the phone, and the others go on. Either way SEP…01 gets no POST and no write-log row (the
    job would count it as a write of the phone)."""
    fake = office()
    target = D1 if kind == "getPhone" else P1
    if callable(what):
        fake.hook(kind, what, target=target, call=2)
    else:
        fake.inject(kind, what, target=target, call=2, **({} if text is None else {"text": text}))
    journal = Journal()
    ran = phones_run(fake, on_write=journal)
    assert [b for b in fake.bodies("updatePhone") if D1 in b] == []
    assert [phase for item, phase in journal.calls if item.device == D1] == []
    if stop is not None:
        kind_, why = stop
        assert fake.kinds() == SERVICES_Z + READS + reads  # one request each, never slept off or resent
        assert ran.run.stopped.kind == kind_ and ran.run.stopped.reason.startswith(f"phone {D1}: {why}")
        assert ran.run.stopped.reason.endswith(": nothing sent") and ran.run.results[-1].item.op == ADD
    else:
        kind_, why = held
        (hold,) = ran.held(D1)
        assert hold.kind == kind_ and hold.reason.startswith(why)
        assert fake.kinds() == SERVICES_Z + READS + reads + WRITTEN and ran.run.stopped is None
        assert [(r.item.device, r.outcome) for r in ran.run.results[1:]] == [(D2, DONE)]


def test_a_getphone_answered_404_is_sent_again_at_once_with_a_new_session():
    fake = office().inject("getPhone", "404", target=D1)
    ran = phones_run(fake)
    assert fake.kinds() == SERVICES_Z + READS + ["getPhone"] + WRITTEN[3:] + WRITTEN
    assert [r.outcome for r in ran.run.results] == [DONE] * 3


def test_on_the_command_line_a_throttled_phone_read_may_be_slept_off():
    fake = office().inject("getPhone", "503", target=D1, call=2)
    ran = phones_run(fake, sleep=True)  # nobody waits behind the command line's lock (retry_delay 0 here)
    assert fake.kinds() == SERVICES_Z + READS + READS + ["getPhone"] + AFTER + WRITTEN
    assert [r.outcome for r in ran.run.results] == [DONE] * 3


def test_a_phone_whose_list_is_already_as_wanted_or_would_be_empty_is_not_written():
    """getPhone already shows the name the plan's SQL read did not see: nothing to send. A phone whose
    only entry is unsubscribed would get an empty <services>, which is never sent."""
    fake = PhoneAxl().phone(D1, X).phone(D3)
    fake.service(own_row(U5, X, "Bureau")).service(own_row(U6, Y))
    fake.subscribe(U5, D1, name="Mon nom", shown={"name": "Bureau", "serviceNameAscii": "Bureau"})
    fake.subscribe(U6, D3)  # no line has +33140000900 any more
    ran = phones_run(fake)
    assert [(h.device, h.kind, h.reason) for h in ran.run.held] == [
        (D1, AS_WANTED, "its list is already as the plan wants it (the plan's read saw otherwise): nothing sent"),
        (D3, EMPTY_LIST, "its list would be left with no entry: an empty <services> is never sent")]
    assert fake.kinds() == READS + READS and ran.run.results == [] and ran.run.stopped is None


@pytest.mark.parametrize("label", ["Bureau\x7f", "Bureau\x9c"])
def test_a_new_list_with_a_control_character_is_held(label):
    """A directory label set from the command line may hold a control character (cli.py label):
    CUCM would fault on it. The phone is held, with nothing sent."""
    fake = PhoneAxl().phone(D1, X).service(own_row(U5, X, label) | {"asciiname": "Bureau"})
    ran = phones_run(fake, labels={X: label})
    assert ran.plan.update == ()  # the service is as the plan wants it
    (hold,) = ran.run.held
    assert (hold.kind, hold.line()) == (BODY, f"{D1}: its new list is not sent: entry 1 has a control character")
    assert fake.kinds() == READS and ran.run.results == []


def test_a_new_list_that_breaks_its_invariant_is_a_bug_and_is_never_sent(monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="voicepdm")
    from voicepdm.cucm import lineapply

    real = lineapply.build_list
    monkeypatch.setattr(lineapply, "build_list", lambda entries, work: real(entries, work)[1:])
    fake = office()
    ran = phones_run(fake)
    assert fake.kinds() == SERVICES_Z + READS and ran.run.stopped == Stop(
        BUG, f"phone {D1}: its new list breaks the rule build_list keeps (a bug): nothing sent")

    def refused(entries, work):
        raise ListError("an unsubscribe of service 66666666, which the list has 0 time(s)")

    monkeypatch.setattr(lineapply, "build_list", refused)
    fake = office()
    ran = phones_run(fake)
    assert fake.kinds() == SERVICES_Z + READS and ran.run.stopped.kind == BUG

    def no_copy(phone, copies):
        raise ValueError("no copy")

    monkeypatch.setattr(lineapply, "entry_changes", no_copy)
    fake = office()
    ran = phones_run(fake)
    assert fake.kinds() == SERVICES_Z and ran.run.stopped == Stop(BUG, f"phone {D1}: no copy: nothing sent")
    assert caplog.text.count("nothing sent") == 3


def test_a_second_write_of_a_phone_in_one_run_is_a_bug_and_is_never_sent():
    fake = office()
    clock = FakeClock()
    ris = FakeRis(clock)
    fake.on_restart = ris.restart

    async def go():
        async with fake.client:
            carriers = await lineservices.read_carriers(fake.client, "FR")
            services = await load_services(fake.client)
            plan = plan_line_services(carriers, services, URL, {X: "Bureau"})
            holds = await read_holds(fake.client, plan_pkids(plan))
            selection = select(plan, services, holds.devices, labels={X: "Bureau"}, phone_base_url=URL, tried=TRIED)
            read = PlanRead(carriers, services, holds, URL, "FR")
            run = Run(fake.client, asyncio.Lock(), ris=ris, clock=clock, pause=clock.sleep)
            work = await run.apply_services(selection, services)
            fake.posts.clear()
            (phone,) = [p for p in selection.phones if p.device == D2]
            await run.apply_phone(phone, work, read)
            await run.apply_phone(phone, work, read)
            return run

    run = asyncio.run(go())
    assert fake.kinds() == WRITTEN and [r.outcome for r in run.results] == [DONE, DONE]
    assert run.stopped == Stop(BUG, f"phone {D2}: a second write of it in this run (a bug): nothing sent")


def test_the_after_check_compares_multisets_and_leaves_no_parameter_row():
    sent_ = (entry(U1, "Annuaires"), entry(U5, "Bureau", LINE5))
    rows = (SubscriptionRow("r1", U1, 0, 0), SubscriptionRow("r2", U5, 0, 0))
    read = PhoneRead(P1, D1, "1", "Cisco 8845", "SIP", 0, rows, ())
    assert after_problem(sent_, read, sent_[::-1]) is None  # CUCM's order is not compared
    assert after_problem(sent_, read, (replace(sent_[0], service_name="Autre"),) + sent_[1:]) is None
    assert after_problem(sent_, read, sent_ + sent_[:1]) == "getPhone gives another list than sent"
    assert after_problem(sent_ + sent_[:1], read, sent_) == "getPhone gives another list than sent"
    assert after_problem(sent_, read, (replace(sent_[0], ascii="A"),) + sent_[1:]) == (
        "getPhone gives another list than sent")
    assert after_problem(sent_, None, sent_) == "its SQL read gave no row"
    assert after_problem(sent_, replace(read, rows=rows + rows[:1]), sent_) == (
        "its subscription rows are not the list sent")
    assert after_problem(sent_, replace(read, rows=(rows[0], replace(rows[1], parameters=1))), sent_) == (
        "it has service parameter rows")


def test_no_label_service_name_or_copy_name_reaches_a_phone_log_line_or_reason(caplog):
    """Directories named after people, services named after them, Self Care copy names, and a CUCM
    fault that quotes one: the log, the holds and the stops name devices, numbers and 8-character
    uuids only. The whole lists and fault text stay in the result, for stdout and the run file."""
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    private = ["Élodie Cœur", "Jean Dupont", "Marie Curie", "Copie Self Care", "Mon répertoire"]
    labels = {X: "Élodie Cœur", Z: "Jean Dupont"}
    fake = PhoneAxl().phone(D1, X).phone(D2, Z).phone(D3, X, Z)
    fake.service(own_row(U5, X, "Élodie Cœur") | {"asciiname": "Elodie Coeur"})
    fake.service(own_row(U6, Z, "Jean Dupont")).service(service_row(U3, "Marie Curie", SHARED))
    fake.subscribe(U5, D1, name="Copie Self Care").subscribe(U3, D1, name="Mon répertoire")
    fake.subscribe(U3, D2, name="Marie Curie", url="http://old.example.net/pdm/phone/dir?d=h3n8p5v2wx7c")  # stale
    fake.inject("updatePhone", "fault", target=D1, text="Could not update: duplicate value 'Copie Self Care' in INDEX")
    fake.hook("getPhone", lambda f: f.subscribe(U3, D3, name="Mon répertoire"), target=D3, call=2)  # Self Care
    ran = phones_run(fake, labels=labels)
    assert [(r.item.device, r.outcome) for r in ran.run.results] == [(D1, FAULT)]
    assert {h.kind for h in ran.run.held} == {STALE, CHANGED}
    texts = [caplog.text, *(r.reason for r in ran.run.results), *(h.line() for h in ran.run.held)]
    for text in texts:
        assert not any(name.casefold() in text.casefold() for name in private), text
    assert "Copie Self Care" in ran.run.results[0].detail
    assert "Copie Self Care" in [e.name for e in ran.run.results[0].phone_before]


# ----- The engine: the run (3.4, 3.5 steps 6, 9 and 10, 3.7, 3.10) ----------------------------

START = 1000.0  # FakeClock's time when a run starts
REMOVAL = ["rows", "removeIpPhoneServices", "service"]  # a removal: the count of its rows, the POST, the read-back


class Timed:
    """on_write and report: every call, with the clock's time."""

    def __init__(self, clock):
        self.clock, self.calls, self.reports = clock, [], []

    def __call__(self, item, phase):
        self.calls.append((item, phase, self.clock.now))

    def report(self, result):
        self.reports.append((result, self.clock.now))


def test_a_run_writes_the_services_then_each_phone_until_it_is_back_then_the_removals(caplog):
    """3.4's order: the add, then each phone (RisPort before, the POST, polls until it is
    registered with a newer TimeStamp), then the service whose rows went, at zero rows."""
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    fake = office()
    ris = FakeRis(FakeClock())
    timed = Timed(ris.clock)
    ran = phones_run(fake, ris=ris, whole=True, on_write=timed, report=timed.report)
    assert fake.kinds() == SERVICES_Z + WRITTEN + WRITTEN + REMOVAL and U6 not in fake.services
    # SEP…01: read at once, written, polled 20 s later: back. SEP…02: read then, its POST 20 s after
    # SEP…01's (the pace asks 15 s at least), polled 20 s later.
    assert ris.queries == [(START, (D1,)), (START + 20, (D1,)), (START + 20, (D2,)), (START + 40, (D2,))]
    assert ris.restarted == {D1: START, D2: START + 20} and ris.clock.sleeps == [20, 20]
    report = ran.report
    assert [(r.item.op, r.outcome, r.back) for r in report.results] == [
        (ADD, DONE, None), (PHONE_WRITE, DONE, 20), (PHONE_WRITE, DONE, 20), (REMOVE, DONE, None)]
    assert (report.stopped, report.held, report.left, report.run_file, report.exit_code) == (None, (), 0, None, 0)
    assert report.line() == "services +1 ~0 -1; 2 phones written; 0 held; 0 not done; 0 maybe done; 0 left; 40 s"
    # Each phone is settled once it is back: its write-log row stays "in flight" until then.
    phone = [(item.device, phase, at) for item, phase, at in timed.calls if item.op == PHONE_WRITE]
    assert phone == [(D1, BEFORE, START), (D1, DONE, START + 20), (D2, BEFORE, START + 20), (D2, DONE, START + 40)]
    assert [(r.item.op, at) for r, at in timed.reports] == [(ADD, START), (PHONE_WRITE, START + 20),
                                                            (PHONE_WRITE, START + 40), (REMOVE, START + 40)]
    # What RisPort showed before rides on the item, for the job's in-flight record.
    (before,) = [item for item, phase, _ in timed.calls if item.device == D1 and phase == BEFORE]
    assert before.seen == RisSeen(True, T0, "Registered") and before == WriteItem(PHONE_WRITE, device=D1)
    assert f"phone {D1}: done: +1 -1 ~1 for {X}, {Z}, {Y}; restarts, back after 20 s" in caplog.text
    assert f"remove {Y} service {U6[:8]}: done" in caplog.text


def test_apply_selection_is_the_entry_point_with_everything_injected():
    fake = office()
    clock = FakeClock()
    ris = FakeRis(clock)
    fake.on_restart = ris.restart

    async def go():
        async with fake.client:
            carriers = await lineservices.read_carriers(fake.client, "FR")
            services = await load_services(fake.client)
            plan = plan_line_services(carriers, services, URL, {X: "Bureau"})
            holds = await read_holds(fake.client, plan_pkids(plan))
            selection = select(plan, services, holds.devices, labels={X: "Bureau"}, phone_base_url=URL, tried=TRIED)
            fake.posts.clear()
            return await apply_selection(fake.client, ris, selection, PlanRead(carriers, services, holds, URL, "FR"),
                                         write_lock=asyncio.Lock(), clock=clock, pause=clock.sleep, actor="job")

    report = asyncio.run(go())
    assert isinstance(report, Report) and report.exit_code == 0 and len(report.results) == 4
    assert fake.kinds() == SERVICES_Z + WRITTEN + WRITTEN + REMOVAL


def test_the_engine_never_writes_a_device_left_out_even_when_a_selection_has_it():
    """The phone's own check just before its write (PlanRead.excluded): a selection made without the
    list (a bug) still never gets SEP…01 written; SEP…02 is, and +33140000900's service, which
    SEP…01 still lists, is not removed."""
    fake = office()
    clock = FakeClock()
    ris = FakeRis(clock)
    fake.on_restart = ris.restart

    async def go():
        async with fake.client:
            carriers = await lineservices.read_carriers(fake.client, "FR")
            services = await load_services(fake.client)
            plan = plan_line_services(carriers, services, URL, {X: "Bureau"})
            holds = await read_holds(fake.client, plan_pkids(plan))
            selection = select(plan, services, holds.devices, labels={X: "Bureau"}, phone_base_url=URL, tried=TRIED)
            assert {p.device for p in selection.phones} == {D1, D2}
            fake.posts.clear()
            read = PlanRead(carriers, services, holds, URL, "FR", excluded=(D1,))
            return await apply_selection(fake.client, ris, selection, read, write_lock=asyncio.Lock(), clock=clock,
                                         pause=clock.sleep, actor="job")

    report = asyncio.run(go())
    assert [(r.item.op, r.item.device, r.outcome) for r in report.results if r.item.op == PHONE_WRITE] == [
        (PHONE_WRITE, D2, DONE)]
    assert [(h.kind, h.device) for h in report.held if h.device == D1] == [(LEFT_OUT, D1)]
    assert "updatePhone" in fake.kinds() and fake.kinds().count("updatePhone") == 1
    assert U6 in fake.services and "removeIpPhoneServices" not in fake.kinds()


EXTRA_UUIDS = ("99999999-9999-9999-9999-999999999999", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
               "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


def unregistered(count, *, then=()):
    """SEP…00 onwards, one number each whose service exists (a subscription each), RisPort showing
    the first `count` not registered; then one phone for each of `then`, as FakeRis.phone says."""
    fake = PhoneAxl()
    ris = FakeRis(FakeClock())
    for i, uuid_ in enumerate((U5, U6, U7, U8, U1, U2, U3, U4, *EXTRA_UUIDS)[:count + len(then)]):
        name = f"SEP0000000000{i:02d}"
        fake.phone(name, number(i)).service(own_row(uuid_, number(i)))
        ris.phone(name, "unregistered" if i < count else then[i - count])
    return fake, ris


def test_a_phone_not_registered_before_is_not_waited_for_and_only_three_go_in_a_run(caplog):
    """Nobody can see an unregistered phone come back (3.5 step 6): it is written, not waited for,
    and the run writes 3 such phones at most. A 4th costs its RisPort read only: it is held for
    this run, with no POST and no pace, and the registered phone after it goes on."""
    caplog.set_level(logging.INFO, logger="voicepdm")
    fake, ris = unregistered(4, then=("back",))
    ran = phones_run(fake, labels={}, ris=ris)
    assert [(r.item.device, r.outcome, r.back) for r in ran.run.results] == [
        ("SEP000000000000", DONE, None), ("SEP000000000001", DONE, None), ("SEP000000000002", DONE, None),
        ("SEP000000000004", DONE, 20)]
    (hold,) = ran.run.held
    assert (hold.device, hold.kind) == ("SEP000000000003", UNREGISTERED)
    assert hold.reason == ("not registered: waits for the next run or pass (at most 3 phones that RisPort does not "
                           "show registered are written in each: nobody can see them come back)")
    assert ["SEP000000000003" in b for b in fake.bodies("updatePhone")] == [False] * 4
    # The POSTs 15 s apart (the pace); the held phone waited for nothing; the last one was polled.
    assert ris.restarted == {"SEP000000000000": START, "SEP000000000001": START + 15, "SEP000000000002": START + 30,
                             "SEP000000000004": START + 45}
    assert ris.times() == [START, START, START + 15, START + 30, START + 30, START + 65]
    assert ris.clock.sleeps == [PACE_SECONDS] * 3 + [20] and ran.run.unverified == 3 and ran.run.stopped is None
    assert ("phone SEP000000000000: done: +1 -0 ~0 for +33140010000; restarts, not waited for (not registered "
            "before)") in caplog.text


def test_the_pace_keeps_15_s_between_two_phones_posts_and_none_after_the_last():
    fake, ris = unregistered(2)
    ran = phones_run(fake, labels={}, ris=ris)
    assert [r.outcome for r in ran.run.results] == [DONE, DONE]
    assert ris.restarted == {"SEP000000000000": START, "SEP000000000001": START + PACE_SECONDS}
    assert ris.clock.sleeps == [PACE_SECONDS] and ris.clock.now == START + PACE_SECONDS  # nothing after the last


def test_a_stop_during_the_pace_sends_nothing_more():
    """The job's pace ends at once on a Stop (it waits on the stop event): the phone it was
    waiting for is not written."""
    fake, ris = unregistered(2)
    stopper, paced = Stopper(), []

    async def pace(seconds):
        paced.append(seconds)
        stopper.now = True  # a Stop comes: the pace ends at once

    ran = phones_run(fake, labels={}, ris=ris, should_stop=stopper, pace=pace)
    assert paced == [PACE_SECONDS] and len(fake.bodies("updatePhone")) == 1
    assert [r.item.device for r in ran.run.results] == ["SEP000000000000"]
    assert ran.run.stopped == Stop(ASKED, "stop asked: nothing more is sent") and ris.clock.sleeps == []


def test_a_stop_during_a_phones_wait_lets_that_phone_finish_and_nothing_else_is_sent():
    fake = office()
    ris = FakeRis(FakeClock())
    ran = phones_run(fake, ris=ris, whole=True, should_stop=lambda: ris.clock.now > START)  # a Stop once it waits
    assert fake.kinds() == SERVICES_Z + WRITTEN  # SEP…01 written; SEP…02 and the removal: nothing
    assert [(r.item.op, r.outcome, r.back) for r in ran.report.results] == [(ADD, DONE, None), (PHONE_WRITE, DONE, 20)]
    assert ran.report.stopped.kind == ASKED and ran.report.left == 2 and ran.report.exit_code == 2


@pytest.mark.parametrize("how, why", [
    pytest.param("never", f"{D1} not registered again within 3 minutes: check it before any other run", id="never"),
    pytest.param("same", f"{D1} registered, with no newer TimeStamp within 3 minutes (no restart seen): check it "
                 "before any other run", id="no-newer-timestamp"),
])
def test_a_phone_not_back_within_3_minutes_stops_the_run(how, why):
    """Polled every 20 s, for 3 minutes after its POST: then the run stops (exit 2; the job brakes),
    and nothing more is sent."""
    fake = office()
    ris = FakeRis(FakeClock()).phone(D1, how)
    journal = Journal()
    ran = phones_run(fake, ris=ris, whole=True, on_write=journal)
    assert fake.kinds() == SERVICES_Z + WRITTEN  # SEP…02 and the removal: nothing
    assert ris.times(D1) == [START] + [START + RIS_POLL_SECONDS * k for k in range(1, 10)]
    assert RIS_WAIT_SECONDS == 180 and ris.most_in_a_minute() <= 5
    report = ran.report
    result = report.results[-1]
    assert (result.item.device, result.outcome, result.back) == (D1, NOT_BACK, None)
    assert result.reason == f"+1 -1 ~1 for {X}, {Z}, {Y}; {why}" and result.phone_after == result.phone_sent
    assert report.stopped == Stop(NOT_BACK, why) and report.exit_code == 2 and report.left == 2
    assert journal.calls[-1] == (result.item, NOT_BACK)


@pytest.mark.parametrize("what", ["rate", "error", "incomplete"])
def test_a_poll_that_fails_is_not_not_back_the_next_one_waits_30_s(what):
    fake = office()
    ris = FakeRis(FakeClock()).fail(what, 2)  # SEP…01's first poll
    ran = phones_run(fake, ris=ris, whole=True)
    assert ris.times(D1) == [START, START + 20, START + 20 + RIS_BACKOFF_SECONDS]
    assert [(r.item.device, r.outcome, r.back) for r in ran.report.results if r.item.op == PHONE_WRITE] == [
        (D1, DONE, 50), (D2, DONE, 20)]
    assert ran.report.exit_code == 0


@pytest.mark.parametrize("what", ["error", "rate", "incomplete"])
def test_a_phone_no_poll_could_read_is_not_confirmed_back_and_the_run_stops(what):
    fake = office()
    ris = FakeRis(FakeClock()).fail(what, *range(2, 20))
    ran = phones_run(fake, ris=ris, whole=True)
    assert ris.times(D1) == [START, START + 20, START + 50, START + 80, START + 110, START + 140, START + 170]
    result = ran.report.results[-1]
    why = f"RisPort did not answer: {D1} not confirmed back"
    assert (result.item.device, result.outcome) == (D1, NOT_CONFIRMED) and result.reason.endswith(why)
    assert ran.report.stopped == Stop(NOT_CONFIRMED, why) and fake.kinds() == SERVICES_Z + WRITTEN


@pytest.mark.parametrize("status, refusal", [
    pytest.param("401", "CUCM refused PDM's password (HTTP 401)", id="401"),
    pytest.param("403", "CUCM refused PDM: the API user lacks a role (HTTP 403)", id="403"),
])
def test_a_refused_poll_ends_the_wait_at_once_and_stops_the_run(status, refusal):
    fake = office()
    ris = FakeRis(FakeClock()).fail(status, 2)
    ran = phones_run(fake, ris=ris, whole=True)
    assert ris.times() == [START, START + 20]  # no further query: it would be refused too
    result = ran.report.results[-1]
    assert (result.outcome, result.reason) == (NOT_CONFIRMED, f"+1 -1 ~1 for {X}, {Z}, {Y}; RisPort refused "
                                                              f"PDM: {D1} not confirmed back")
    assert ran.report.stopped == Stop(REFUSED, f"phone {D1}: {refusal}, on RisPort: nothing more is sent")


@pytest.mark.parametrize("what, kind, why", [
    pytest.param("error", READ, "RisPort's read failed (no RisPort70 node answered: timed out): nothing sent",
                 id="error"),
    pytest.param("rate", READ, "RisPort's read failed (RateControl: Exceeded allowed rate for Reporting): nothing sent",
                 id="rate"),
    pytest.param("incomplete", READ, "RisPort's answer is incomplete (a node did not answer), so nobody could tell "
                 "whether it comes back: nothing sent", id="incomplete"),
    pytest.param("401", REFUSED, "RisPort's read failed (HTTP 401: CUCM refused the user or password): nothing sent",
                 id="401"),
])
def test_risport_unreadable_before_a_phones_write_stops_the_run_with_nothing_sent_for_it(what, kind, why):
    """3.5 step 6: without it, nobody could tell whether the phone comes back (the job: the pass
    ends, with no brake, unless CUCM refused the password). Nothing is sent or stored for it."""
    fake = office()
    journal = Journal()
    ran = phones_run(fake, ris=FakeRis(FakeClock()).fail(what, 1), whole=True, on_write=journal)
    assert fake.kinds() == SERVICES_Z + READS  # SEP…01's first hold of the lock only
    assert ran.report.stopped == Stop(kind, f"phone {D1}: {why}") and ran.report.exit_code == 2
    assert [item.device for item, _ in journal.calls if item.device] == []


def test_a_phone_held_before_risport_costs_no_risport_query():
    fake = office()
    ris = FakeRis(FakeClock())
    ran = phones_run(fake, ris=ris, meanwhile=lambda f: f.devices[D1].update(logins=1))
    assert ran.held(D1)[0].kind == EM_LOGIN and ris.times() == [START, START + 20]  # SEP…02's only
    assert ris.times(D1) == []


def test_the_engine_never_makes_more_than_5_risport_queries_in_a_minute():
    budget_clock = FakeClock(0.0)
    budget = RisBudget(clock=budget_clock, pause=budget_clock.sleep)

    async def go():
        taken = [await budget.take() for _ in range(5)]
        assert budget_clock.sleeps == []  # five at once
        late = await budget.take(deadline=59.0)  # the next slot is at 60: after this deadline
        assert budget_clock.sleeps == [] and not late
        assert await budget.take() and budget_clock.sleeps == [60.0] and budget_clock.now == 60.0
        return taken

    assert asyncio.run(go()) == [True] * 5
    # Ten phones that RisPort shows not registered, none of which may go: ten reads, five a minute.
    fake, ris = unregistered(10)
    ran = phones_run(fake, labels={}, ris=ris, unverified_max=0)
    assert ris.times() == [START] * 5 + [START + 60] * 5 and ris.most_in_a_minute() == 5
    assert [h.kind for h in ran.run.held] == [UNREGISTERED] * 10 and fake.bodies("updatePhone") == []


def test_a_budget_kept_across_runs_counts_their_queries_together():
    """The job keeps one budget for all its passes: a pass that starts at once after another
    waits for the slots the other used."""
    clock = FakeClock()
    budget = RisBudget(clock=clock, pause=clock.sleep)
    fake, ris = unregistered(4)
    ris.clock = clock
    phones_run(fake, labels={}, ris=ris, unverified_max=0, budget=budget)
    fake, again = unregistered(2)
    again.clock = clock
    phones_run(fake, labels={}, ris=again, unverified_max=0, budget=budget)
    assert ris.times() == [START] * 4 and again.times() == [START, START + 60]


async def async_true():
    return True


@pytest.mark.parametrize("lately", [
    pytest.param(lambda name: True, id="plain"),
    pytest.param(lambda name: async_true(), id="async"),
])
def test_risport_contradicting_the_registration_cache_stops_the_run_with_nothing_sent(lately):
    fake = office()
    asked = []

    def hook(name):
        asked.append(name)
        return lately(name)

    ris = FakeRis(FakeClock()).phone(D1, "unregistered")
    ran = phones_run(fake, ris=ris, whole=True, registered_lately=hook)
    assert asked == [D1] and fake.kinds() == SERVICES_Z + READS
    assert ran.report.stopped == Stop(CONTRADICTS, f"RisPort contradicts itself on {D1}: not registered, while the "
                                                   "registration cache saw it registered in the last 5 minutes: "
                                                   "nothing sent")


def test_the_registration_cache_is_asked_only_for_a_phone_risport_does_not_show_registered():
    fake = office()
    asked = []
    ris = FakeRis(FakeClock()).phone(D2, "unregistered")
    ran = phones_run(fake, ris=ris, whole=True, registered_lately=lambda name: asked.append(name) or False)
    assert asked == [D2] and ran.report.exit_code == 0
    assert [(r.item.device, r.back) for r in ran.report.results if r.item.op == PHONE_WRITE] == [(D1, 20), (D2, None)]


def unused():
    """SEP…01 with +33140000101's service, as wanted; +33140000900's service (U6), which no line
    has and nothing subscribes: a removal, and nothing else."""
    fake = PhoneAxl().phone(D1, X).service(own_row(U5, X)).subscribe(U5, D1)
    return fake.service(own_row(U6, Y))


def test_a_service_is_removed_only_at_zero_rows_and_read_back_gone():
    fake = unused()
    journal = Journal()
    ran = phones_run(fake, labels={}, whole=True, on_write=journal)
    assert [r.service.uuid for r in ran.selection.removals] == [U6] and ran.selection.phones == ()
    assert fake.kinds() == REMOVAL and U6 not in fake.services
    (result,) = ran.report.results
    assert (result.item, result.outcome) == (WriteItem(REMOVE, number=Y, service=U6), DONE)
    assert result.before.uuid == U6 and result.after is None
    assert journal.calls == [(result.item, BEFORE), (result.item, DONE)] and ran.report.exit_code == 0
    assert f"<uuid>{{{U6}}}</uuid>" in fake.bodies("removeIpPhoneServices")[0]


def test_a_service_whose_rows_did_not_all_go_is_not_removed_n_subscriptions_remain():
    """SEP…01 should have lost its row of U6 first, but an EM login held it: the fresh count finds
    the row, so the service stays, for a later run."""
    fake = office()
    ran = phones_run(fake, whole=True, meanwhile=lambda f: f.devices[D1].update(logins=1))
    assert fake.kinds() == SERVICES_Z + ["phone", "lines"] + WRITTEN + ["rows"] and U6 in fake.services
    remain = [h for h in ran.report.held if h.kind == REMAIN]
    assert [h.line() for h in remain] == [f"service {U6[:8]}: 1 subscription remains: it is removed once it has none"]
    assert ran.report.stopped is None and ran.report.exit_code == 1
    assert ran.report.left == 0  # held, not left: every selected write ended


def test_a_subscription_made_since_the_plan_keeps_its_service():
    fake = unused()
    ran = phones_run(fake, labels={}, whole=True, meanwhile=lambda f: f.subscribe(U6, D1, button=1))  # a button now
    assert fake.kinds() == ["rows"] and U6 in fake.services
    assert ran.report.results == () and ran.run.held[0].reason.startswith("1 subscription remains")


@pytest.mark.parametrize("what, outcome, verdict, gone", [
    pytest.param("fault", FAULT, "refused by CUCM: Item not valid", False, id="fault"),
    pytest.param("timeout", MAYBE_DONE, "ReadTimeout: timed out, never sent again; not done: the service is still "
                 "there", False, id="maybe-not-done"),
    pytest.param("stored-timeout", MAYBE_DONE, "ReadTimeout: timed out, never sent again; done: the service is gone",
                 True, id="maybe-done"),
    pytest.param("answer", DIFFERS, "read back: the service is still there", False, id="still-there"),
])
def test_a_removal_is_one_attempt_and_its_outcome_is_read_back(what, outcome, verdict, gone):
    fake = unused().inject("removeIpPhoneServices", what)
    ran = phones_run(fake, labels={}, whole=True)
    assert fake.kinds() == (REMOVAL[:2] if outcome == FAULT else REMOVAL)  # a fault: not done, nothing to read back
    assert (U6 not in fake.services) == gone
    (result,) = ran.report.results
    assert result.outcome == outcome and result.reason.startswith(verdict)
    assert (ran.report.stopped is None) == (outcome == FAULT)
    assert ran.report.exit_code == (1 if outcome == FAULT else 2)


def test_a_removal_whose_read_back_fails_is_written_not_checked():
    fake = unused().inject("service", "503")
    ran = phones_run(fake, labels={}, whole=True)
    (result,) = ran.report.results
    assert result.outcome == UNCHECKED and ran.report.stopped.kind == UNCHECKED
    assert fake.kinds() == REMOVAL  # never slept off, never resent


def test_a_stop_asked_while_a_removal_waits_for_the_lock_sends_nothing_for_it():
    fake = unused()
    stopper = Stopper()
    lock = Recorded(entered=lambda count: setattr(stopper, "now", True))
    ran = phones_run(fake, labels={}, whole=True, should_stop=stopper, lock=lock)
    assert fake.kinds() == [] and ran.report.stopped.kind == ASKED and ran.report.left == 1


@pytest.mark.parametrize("scene, labels, kind, call, op, sent", [
    pytest.param(two_new_numbers, None, "description", 1, ADD, ["description"], id="add"),
    pytest.param(renamed_and_new, LABELS, "rows", 1, UPDATE, ["description", "addIpPhoneServices", "service", "rows"],
                 id="update"),
    pytest.param(office, None, "getPhone", 2, PHONE_WRITE, SERVICES_Z + READS + READS, id="phone"),  # its reads again
    pytest.param(unused, {}, "rows", 1, REMOVE, ["rows"], id="removal"),
])
def test_a_stop_asked_while_a_write_is_read_under_the_lock_sends_and_stores_nothing_for_it(scene, labels, kind, call,
                                                                                           op, sent):
    """A Stop that comes while the reads just before a POST are made, under the write lock (the
    read by description before an add, the count of a service's rows, a phone's reads again):
    should_stop is asked once more right before the POST, so nothing is sent for that item and no
    write-log row is stored for it."""
    stopper, journal = Stopper(), Journal()
    fake = scene().hook(kind, lambda f: setattr(stopper, "now", True), call=call)
    ran = phones_run(fake, labels=labels, whole=True, should_stop=stopper, on_write=journal)
    assert fake.kinds() == sent
    assert [phase for item, phase in journal.calls if item.op == op] == []
    assert ran.report.stopped == Stop(ASKED, "stop asked: nothing more is sent")


def test_a_phone_write_the_client_refuses_before_sending_it_is_settled_as_not_sent(monkeypatch, tmp_path, caplog):
    """update_phone_services refusing a list before anything was sent (a bug: body_problem lets no
    such list through): the run stops (BUG), and on_write is told that nothing was sent, so the
    job's write-log row and in-flight record are settled, never left in flight."""
    caplog.set_level(logging.ERROR, logger="voicepdm")
    fake = office()

    async def refuse(name, entries):
        raise ValueError("a list with an empty value is never sent")

    monkeypatch.setattr(fake.client, "update_phone_services", refuse)
    journal, run_file = Journal(), RunFile(tmp_path, actor="job")
    ran = phones_run(fake, whole=True, on_write=journal, run_file=run_file)
    assert "updatePhone" not in fake.kinds() and ran.report.stopped.kind == BUG
    assert [(item.device, phase) for item, phase in journal.calls if item.op == PHONE_WRITE] == [(D1, BEFORE),
                                                                                                 (D1, NOT_SENT)]
    assert read_run_file(ran.report.run_file)["writes"][-1]["outcome"] == NOT_SENT
    assert f"phone {D1}: a list with an empty value is never sent: nothing sent" in caplog.text


def test_a_removal_counts_toward_the_runs_soap_faults():
    fake = four_phones().inject("updatePhone", "fault", call=None)
    fake.service(own_row(EXTRA_UUIDS[0], Y)).inject("removeIpPhoneServices", "fault")
    ran = phones_run(fake, labels={}, whole=True)
    assert [r.outcome for r in ran.report.results] == [FAULT] * 3 and ran.report.stopped.kind == FAULTS
    assert "removeIpPhoneServices" not in fake.kinds()  # the run stopped at the 3rd fault, before the removal


# ----- The run file (3.10) --------------------------------------------------------------------

NOW = datetime(2026, 11, 29, 10, 15, 0, tzinfo=timezone.utc)


def test_the_run_file_lives_beside_the_database_and_is_named_by_its_time_and_digest(tmp_path):
    assert runs_folder(tmp_path / "pdm.db") == tmp_path / "line-services-runs"
    cli = RunFile(tmp_path, actor="command line (jdoe)", digest="0123456789ab", now=lambda: NOW)
    job = RunFile(tmp_path, actor="job", now=lambda: NOW)
    assert cli.path.name == "20261129T101500Z-0123456789ab.json" and job.path.name == "20261129T101500Z-job.json"
    for bad in ("../../etc", "0123456789AB", "0123456789abc", ""):
        with pytest.raises(ValueError):
            RunFile(tmp_path, actor="job", digest=bad, now=lambda: NOW)
    assert not cli.written and list(tmp_path.iterdir()) == []  # nothing until a write is recorded
    job.begin({"op": "phone"})
    again = RunFile(tmp_path, actor="job", now=lambda: NOW)  # a pass chained within the same second
    again.begin({"op": "phone"})
    assert again.path.name == "20261129T101500Z-job-2.json" and read_run_file(job.path)["writes"][0]["op"] == "phone"


def test_a_crash_while_the_run_file_is_written_leaves_the_previous_whole_file(tmp_path, monkeypatch):
    run_file = RunFile(tmp_path, actor="job", now=lambda: NOW)
    run_file.begin({"op": "add", "number": X})

    def crash(source, target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        run_file.begin({"op": "phone", "device": D1})
    assert len(run_file.doc["writes"]) == 1  # a record that was not flushed is not kept
    assert [w["op"] for w in read_run_file(run_file.path)["writes"]] == ["add"]  # still a whole JSON document


def test_the_run_file_has_each_phones_lists_on_disk_before_its_post_and_all_it_takes_to_send_them(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    fake = office()
    run_file = RunFile(runs_folder(tmp_path / "pdm.db"), actor="command line (jdoe)", digest="0123456789ab",
                       numbers=[X], now=lambda: NOW)
    on_disk = []

    def look(f):  # what a crash just before CUCM stores the list would leave
        on_disk.append(read_run_file(run_file.path)["writes"][-1])

    fake.hook("updatePhone", look, call=None)
    ran = phones_run(fake, labels={X: "Bureau", Z: "Jean Dupont"}, whole=True, run_file=run_file)
    report = ran.report
    assert report.run_file == run_file.path and report.run_file.parent.name == "line-services-runs"
    assert report.line().endswith("; run file 20261129T101500Z-0123456789ab.json")
    phones = [r for r in report.results if r.item.op == PHONE_WRITE]
    assert [(w["device"], w["outcome"], w["after"]) for w in on_disk] == [(D1, IN_FLIGHT, None), (D2, IN_FLIGHT, None)]
    for record, result in zip(on_disk, phones):
        assert entries_from(record["before"]) == result.phone_before
        assert entries_from(record["sent"]) == result.phone_sent
        assert record["ris_before"] == {"registered": True, "timestamp": T0, "status": "Registered"}
    doc = read_run_file(run_file.path)
    assert (doc["actor"], doc["digest"], doc["scope"], doc["started"]) == (
        "command line (jdoe)", "0123456789ab", {"numbers": [X], "devices": []}, "2026-11-29T10:15:00Z")
    assert doc["ended"] == "2026-11-29T10:15:00Z" and doc["stopped"] is None
    assert [(w["op"], w["outcome"]) for w in doc["writes"]] == [(ADD, DONE), (PHONE_WRITE, DONE), (PHONE_WRITE, DONE),
                                                                (REMOVE, DONE)]
    add, first, _, removal = doc["writes"]
    (z_uuid,) = fake.described(Z)
    assert add["service"] == z_uuid and add["sent"]["serviceDescription"] == f"PDM: line directory {Z}"
    assert add["before"] is None and add["after"]["uuid"] == z_uuid
    assert (first["pkid"], first["model"], first["protocol"], first["numbers"]) == (P1, "Cisco 8845", "SIP", [X, Z, Y])
    assert first["back"] == 20 and first["changes"] == [
        {"op": REWRITE, "service": U5}, {"op": SUBSCRIBE, "service": z_uuid}, {"op": UNSUBSCRIBE, "service": U6}]
    # Every field updatePhone takes back, with full uuids: the before list can be sent again as it was.
    assert entries_from(first["before"]) == phones[0].phone_before
    assert entries_from(first["after"]) == phones[0].phone_after
    assert first["before"][1] == {"uuid": U5, "service_name": "Bureau", "name": "Mon nom", "url": LINE5,
                                  "button": 0, "label": "", "ascii": ""}
    assert first["sent"][-1]["name"] == "Jean Dupont" and add["sent"]["serviceName"] == "Jean Dupont"
    assert removal["before"]["uuid"] == U6 and removal["service"] == U6
    # Names are in the run file, never in the log.
    assert "Jean Dupont" in run_file.path.read_text(encoding="utf-8")
    assert "Jean Dupont" not in caplog.text and "Mon nom" not in caplog.text
    if os.name != "nt":
        assert stat.S_IMODE(run_file.path.stat().st_mode) == 0o600
    assert [p.name for p in run_file.folder.iterdir()] == [run_file.path.name]  # no temporary file left


def test_a_run_that_writes_nothing_leaves_no_run_file(tmp_path):
    fake = PhoneAxl().phone(D1, X).service(own_row(U5, X, "Bureau")).subscribe(U5, D1, name="Mon nom")
    run_file = RunFile(tmp_path / "runs", actor="job", now=lambda: NOW)
    ran = phones_run(fake, whole=True, run_file=run_file, meanwhile=lambda f: f.devices[D1].update(logins=1))
    assert ran.report.results == () and ran.report.run_file is None and not (tmp_path / "runs").exists()
    assert ran.report.exit_code == 1  # held


def test_a_write_whose_record_cannot_be_flushed_is_never_sent(tmp_path, caplog):
    caplog.set_level(logging.ERROR, logger="voicepdm")
    blocker = tmp_path / "pdm.db"
    blocker.write_text("")  # the folder cannot be made under a file
    fake = office()
    journal = Journal()
    ran = phones_run(fake, whole=True, on_write=journal, run_file=RunFile(blocker / "runs", actor="job"))
    assert fake.kinds() == ["description"] and journal.calls == []  # no add, no write-log row
    assert ran.report.stopped.kind == STORE and ran.report.stopped.reason.startswith(
        f"{Z}: its add could not be recorded in the run file before it was sent: nothing sent (")
    assert ran.report.run_file is None and "could not be recorded in the run file" in caplog.text


def test_a_phone_whose_record_cannot_be_flushed_is_not_sent_and_the_file_keeps_the_others(tmp_path, monkeypatch):
    real = RunFile._save

    def full(self):  # the disk is full once the second phone is to be recorded
        if len(self.doc["writes"]) == 2:
            raise OSError(28, "No space left on device")
        real(self)

    monkeypatch.setattr(RunFile, "_save", full)
    fake = four_phones()
    journal = Journal()
    run_file = RunFile(tmp_path, actor="job", now=lambda: NOW)
    ran = phones_run(fake, labels={}, whole=True, on_write=journal, run_file=run_file)
    assert fake.kinds() == WRITTEN + READS + READS  # SEP…01: read twice, never sent
    assert [(item.device, phase) for item, phase in journal.calls] == [("SEP000000000000", BEFORE),
                                                                       ("SEP000000000000", DONE)]
    assert ran.report.stopped == Stop(STORE, "SEP000000000001: its phone could not be recorded in the run file before "
                                             "it was sent: nothing sent (OSError)")
    doc = read_run_file(run_file.path)
    assert [(w["device"], w["outcome"]) for w in doc["writes"]] == [("SEP000000000000", DONE)]
    assert doc["stopped"] == {"kind": STORE, "reason": ran.report.stopped.reason}


def test_a_write_whose_write_log_row_cannot_be_stored_is_marked_not_sent_in_the_run_file(tmp_path):
    fake = four_phones()
    run_file = RunFile(tmp_path, actor="job", now=lambda: NOW)
    journal = Journal(fail=lambda item, phase: phase == BEFORE)
    ran = phones_run(fake, labels={}, whole=True, on_write=journal, run_file=run_file)
    assert fake.bodies("updatePhone") == [] and ran.report.stopped.kind == STORE
    (record,) = read_run_file(run_file.path)["writes"]
    assert (record["outcome"], record["reason"]) == (NOT_SENT, "its row in the write log could not be stored")


def test_a_phones_after_list_is_in_the_run_file_while_it_restarts(tmp_path):
    """3.5 step 8: once checked, the after list goes into the run file, before the RisPort wait."""
    fake = four_phones()
    run_file = RunFile(tmp_path, actor="job", now=lambda: NOW)
    seen = []
    ris = FakeRis(FakeClock())
    real = ris.select

    async def select_(names):  # what a crash during the wait would leave
        if run_file.written:
            record = read_run_file(run_file.path)["writes"][-1]
            seen.append((record["device"], record["outcome"], record["after"] is not None))
        return await real(names)

    ris.select = select_
    phones_run(fake, labels={}, ris=ris, run_file=run_file)
    assert seen[0] == ("SEP000000000000", WAITING, True)  # SEP…00's first poll


@pytest.mark.parametrize("ris, kind, why", [
    pytest.param(lambda: FakeRis(FakeClock()).phone(D1, "never"), NOT_BACK,
                 f"{D1} not registered again within 3 minutes: check it before any other run", id="not-back"),
    pytest.param(lambda: FakeRis(FakeClock()).fail("401", 2), REFUSED,
                 f"phone {D1}: CUCM refused PDM's password (HTTP 401), on RisPort: nothing more is sent",
                 id="refused-poll"),
    pytest.param(lambda: FakeRis(FakeClock()), STORE, None, id="back"),
])
def test_a_phone_record_not_stored_once_checked_never_hides_that_the_phone_is_not_back(tmp_path, monkeypatch, ris,
                                                                                       kind, why):
    """3.18: "SEP… not registered again within 3 minutes: check it before any other run" is the
    brake reason an admin must see, even when the disk filled between the phone's record and its
    after list. The run file's failure is kept in the same reason. A phone that is back keeps it
    as the reason."""
    real = RunFile.update

    def full(self, index, fields):  # the disk is full once the phone is checked
        if fields.get("outcome") == WAITING:
            raise OSError(28, "No space left on device")
        real(self, index, fields)

    monkeypatch.setattr(RunFile, "update", full)
    stored = f"{D1}: its phone could not be recorded in the run file once checked (OSError)"
    fake = office()
    ran = phones_run(fake, ris=ris(), whole=True, run_file=RunFile(tmp_path, actor="job", now=lambda: NOW))
    assert fake.kinds() == SERVICES_Z + WRITTEN  # SEP…02 and the removal: nothing
    result = ran.report.results[-1]
    assert result.item.device == D1
    assert result.outcome == {NOT_BACK: NOT_BACK, REFUSED: NOT_CONFIRMED, STORE: DONE}[kind]
    assert ran.report.stopped == Stop(kind, stored if why is None else f"{why}; {stored}")
    assert read_run_file(ran.report.run_file)["stopped"] == {"kind": kind, "reason": ran.report.stopped.reason}


# ----- What a run did (3.7, 3.14) -------------------------------------------------------------


def test_the_report_gives_the_exit_code_and_counts_with_no_name():
    item = WriteItem(PHONE_WRITE, device=D1)
    done = ItemResult(item, DONE, "+1 -0 ~0 for " + X)
    fault = ItemResult(WriteItem(ADD, number=Z), FAULT, "refused by CUCM: Could not insert new row")
    assert Report((done,), (), None, 0, None, 3.0).exit_code == 0
    assert Report((done,), (Hold(EM_LOGIN, "an Extension Mobility login is active", device=D2),), None, 0, None,
                  3.0).exit_code == 1
    assert Report((done, fault), (), None, 0, None, 3.0).exit_code == 1
    assert Report((done,), (), None, 4, None, 3.0).exit_code == 1  # left for the next run
    stopped = Report((done, ItemResult(item, NOT_BACK, "")), (), Stop(NOT_BACK, f"{D1} not registered again"), 2,
                     Path("20261129T101500Z-job.json"), 200.4)
    assert stopped.exit_code == 2
    assert stopped.line() == ("services +0 ~0 -0; 2 phones written; 0 held; 0 not done; 0 maybe done; 2 left; 200 s; "
                              "stopped (not back); run file 20261129T101500Z-job.json")


def test_a_stop_during_the_services_leaves_every_other_write_for_the_next_run():
    fake = office()
    stopper = Stopper()
    ran = phones_run(fake, whole=True, should_stop=stopper, report=lambda result: setattr(stopper, "now", True))
    assert fake.kinds() == SERVICES_Z and ran.report.left == 3 and ran.report.exit_code == 2


def test_no_label_service_name_or_copy_name_reaches_the_log_in_a_whole_run(caplog):
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    private = ["Élodie Cœur", "Jean Dupont", "Mon nom", "Bureau", "Annuaires", "Fournisseurs"]
    fake = office()
    ris = FakeRis(FakeClock()).phone(D2, "never").fail("rate", 2)
    ran = phones_run(fake, labels={X: "Élodie Cœur", Z: "Jean Dupont"}, ris=ris, whole=True)
    assert ran.report.stopped.kind == NOT_BACK
    texts = [caplog.text, ran.report.line(), ran.report.stopped.reason, *(r.reason for r in ran.report.results),
             *(h.line() for h in ran.report.held)]
    for text in texts:
        assert not any(name.casefold() in text.casefold() for name in private), text


def test_a_phone_down_longer_than_a_poll_is_polled_until_it_is_back():
    """The SCCP 7925 was down 33 to 40 s in step 8: its first poll finds it down, the next one back."""
    fake = office()
    ris = FakeRis(FakeClock()).phone(D2, down=35.0)
    ran = phones_run(fake, ris=ris, whole=True)
    assert ris.times(D2) == [START + 20, START + 40, START + 60]
    assert [(r.item.device, r.back) for r in ran.report.results if r.item.op == PHONE_WRITE] == [(D1, 20), (D2, 40)]


def test_a_phone_absent_from_risports_complete_answer_counts_as_not_registered():
    fake = office()
    ris = FakeRis(FakeClock()).phone(D2, "absent")
    ran = phones_run(fake, ris=ris, whole=True)
    (result,) = [r for r in ran.report.results if r.item.device == D2]
    assert (result.outcome, result.back, result.item.seen) == (DONE, None, RisSeen(False))
    assert ris.times(D2) == [START + 20] and ran.run.unverified == 1  # read once, not waited for


def test_risport_and_the_pace_wait_with_the_write_lock_free():
    """3.5 and 3.11: the RisPort reads (before the write, and the polls while the phone restarts),
    the budget's waits and the pace are all outside the write lock, so an admin's Publish never
    waits behind them."""
    lock = Recorded()
    fake, ris = unregistered(1, then=("back",))  # SEP…00: written, not waited for; SEP…01 paced, then polled
    queried, slept = [], []
    select_, sleep_ = ris.select, ris.clock.sleep

    async def select_free(names):
        queried.append(lock.locked())
        return await select_(names)

    async def sleep_free(seconds):
        slept.append(lock.locked())
        await sleep_(seconds)

    ris.select, ris.clock.sleep = select_free, sleep_free
    ran = phones_run(fake, labels={}, ris=ris, lock=lock)
    assert [(r.item.device, r.outcome, r.back) for r in ran.run.results] == [
        ("SEP000000000000", DONE, None), ("SEP000000000001", DONE, 20)]
    assert ris.clock.sleeps == [PACE_SECONDS, 20]  # the pace, then the wait for the first poll
    assert queried == [False] * 3 and slept == [False] * 2


def test_a_stop_during_the_risport_read_before_a_write_sends_and_stores_nothing():
    """A Stop that comes while RisPort is read for SEP…01 (3.17): its second hold of the lock asks
    first, so nothing is sent or stored for it, and the rest is left for the next run."""
    fake = office()
    ris = FakeRis(FakeClock())
    stopper, journal = Stopper(), Journal()
    select_ = ris.select

    async def select_then_stop(names):
        found = await select_(names)
        stopper.now = True
        return found

    ris.select = select_then_stop
    ran = phones_run(fake, ris=ris, whole=True, should_stop=stopper, on_write=journal)
    assert fake.kinds() == SERVICES_Z + READS and ris.times() == [START]  # SEP…01's first hold of the lock only
    assert [(item.op, phase) for item, phase in journal.calls] == [(ADD, BEFORE), (ADD, DONE)]
    assert ran.report.stopped == Stop(ASKED, "stop asked: nothing more is sent")
    assert (ran.report.held, ran.report.left, ran.report.exit_code) == ((), 3, 2)


def test_a_pace_that_ends_early_with_no_stop_is_waited_out_in_full():
    """The job's pace ends early on a Stop only. One that ends early without one (an event left
    set) is never spun on, which would block the event loop: the rest is waited with pause."""
    fake, ris = unregistered(2)
    paced = []

    async def pace(seconds):
        paced.append(seconds)
        if len(paced) > 1:
            raise AssertionError("the pace was asked again at once: a loop that never sleeps")

    ran = phones_run(fake, labels={}, ris=ris, pace=pace)
    assert paced == [PACE_SECONDS] and ris.clock.sleeps == [PACE_SECONDS]
    assert ris.restarted == {"SEP000000000000": START, "SEP000000000001": START + PACE_SECONDS}
    assert [r.outcome for r in ran.run.results] == [DONE, DONE] and ran.run.stopped is None


def test_a_poll_whose_risport_slot_comes_after_the_3_minutes_is_never_made():
    """3.5 step 9: a phone's wait lasts RIS_WAIT_SECONDS at most, its budget slots included. Here
    the budget (2 queries a minute) has a slot held until START + 130 by another query, so after
    the phone's read the next slot comes at START + 190: no poll then, and the phone, which would
    be back by then, is not confirmed back (the run stops)."""
    clock = FakeClock()
    ris = FakeRis(clock)
    budget = RisBudget(2, clock=clock, pause=clock.sleep)
    budget.sent.append(clock() + 130)
    ran = phones_run(office(), ris=ris, whole=True, budget=budget)
    first = next(r for r in ran.report.results if r.item.op == PHONE_WRITE)
    assert (first.item.device, first.outcome, first.back) == (D1, NOT_CONFIRMED, None)
    assert ris.queries and all(t <= ris.restarted[D1] + RIS_WAIT_SECONDS for t, _ in ris.queries)


def test_a_budget_of_one_query_a_minute_spaces_the_reads_and_the_polls():
    """RisPort's budget binds the wait too: a poll waits for its slot (within the 3 minutes), and
    the next phone's read waits for the next one."""
    clock = FakeClock()
    ris = FakeRis(clock)
    budget = RisBudget(1, clock=clock, pause=clock.sleep)
    ran = phones_run(office(), ris=ris, whole=True, budget=budget)
    assert ris.queries == [(START, (D1,)), (START + 60, (D1,)), (START + 120, (D2,)), (START + 180, (D2,))]
    assert ris.restarted == {D1: START, D2: START + 120} and ris.most_in_a_minute() == 1
    assert [(r.item.device, r.outcome, r.back) for r in ran.report.results if r.item.op == PHONE_WRITE] == [
        (D1, DONE, 60), (D2, DONE, 60)]
    assert ran.report.exit_code == 0


def test_a_run_file_that_cannot_be_completed_stops_the_run(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="voicepdm")

    def full(self, fields):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(RunFile, "finish", full)
    run_file = RunFile(tmp_path, actor="job", now=lambda: NOW)
    ran = phones_run(unused(), labels={}, whole=True, run_file=run_file)
    assert [r.outcome for r in ran.report.results] == [DONE]
    assert ran.report.stopped == Stop(STORE, "the run file could not be completed (OSError)")
    assert ran.report.exit_code == 2 and ran.report.run_file == run_file.path
    doc = read_run_file(run_file.path)
    assert [(w["op"], w["outcome"]) for w in doc["writes"]] == [(REMOVE, DONE)] and doc["ended"] is None
    assert "the run file could not be completed (OSError)" in caplog.text


def test_a_run_file_whose_folder_cannot_be_flushed_keeps_its_name_and_is_completed(tmp_path, monkeypatch):
    """The file was renamed into place, then the folder's fsync failed: nothing is sent, and the run's
    end rewrites that same file without the write that was not sent (never a second file)."""
    calls = []

    def flaky(folder):
        calls.append(folder)
        if len(calls) == 1:
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(lineapply, "_fsync_folder", flaky)
    run_file = RunFile(tmp_path, actor="job", now=lambda: NOW)
    journal = Journal()
    fake = unused()
    ran = phones_run(fake, labels={}, whole=True, run_file=run_file, on_write=journal)
    assert fake.kinds() == ["rows"] and journal.calls == [] and ran.report.results == ()  # no removal sent
    assert ran.report.stopped.kind == STORE and ran.report.run_file == run_file.path
    assert [p.name for p in tmp_path.iterdir()] == ["20261129T101500Z-job.json"]
    doc = read_run_file(run_file.path)
    assert doc["writes"] == [] and doc["stopped"]["kind"] == STORE and doc["ended"] == "2026-11-29T10:15:00Z"


def test_a_run_stopped_in_its_service_writes_holds_no_phone_and_leaves_them_all():
    """A refused add stops the run: its phones were not reached, so they are left for the next run,
    not held for a service write that the stop kept from being made."""
    fake = office().inject("addIpPhoneServices", "401")
    ris = FakeRis(FakeClock())
    ran = phones_run(fake, ris=ris, whole=True)
    assert fake.kinds() == ["description", "addIpPhoneServices"] and ris.times() == []
    assert [(r.item.op, r.outcome) for r in ran.report.results] == [(ADD, REFUSED)]
    assert ran.report.stopped.kind == REFUSED and ran.report.held == () and ran.report.left == 3
    assert ran.report.exit_code == 2


# ----- Restore (3.10): one phone's list put back from a run file -----------------------------------------


def target_of(before, left, *, kind=lineapply.AFTER, added=()):
    return lineapply.RestoreTarget(Path("runs/20261129T101500Z-0123456789ab.json"), D1, P1, "Cisco 8845", "SIP", DONE,
                                   "2026-11-29T10:15:00Z", tuple(before), tuple(left), kind, tuple(added))


def read_of(entries, *, parameters=0, model="Cisco 8845", logins=0):
    """SEP…01's SQL read with one subscription row per entry (the first with `parameters`)."""
    rows = tuple(SubscriptionRow(f"row-{i}", e.uuid, e.button, parameters if i == 0 else 0)
                 for i, e in enumerate(entries))
    return PhoneRead(P1, D1, "1", model, "SIP", logins, rows, ())


MON_NOM = (entry(U1, "Annuaires", ascii="Annuaires"), entry(U5, "Mon nom", LINE5, "Bureau"))  # before a rename
BUREAU = (MON_NOM[0], entry(U5, "Bureau", LINE5, "Bureau", ascii="Bureau"))  # after it
SERVICES = build_services([service_row(U1, "Annuaires", MENU), own_row(U5, X, "Bureau")], [], now=0).by_uuid


def phone_write(**kw):
    record = {"op": PHONE_WRITE, "device": D1, "pkid": P1, "model": "Cisco 8845", "protocol": "SIP",
              "outcome": DONE, "at": "2026-11-29T10:15:00Z", "before": lineapply._entries(MON_NOM),
              "sent": lineapply._entries(BUREAU), "after": lineapply._entries(BUREAU)}
    return record | kw


def test_restore_takes_the_phones_one_write_in_a_run_file_with_its_lists_and_the_services_that_run_added():
    z_add = {"op": ADD, "number": Z, "service": U7, "outcome": DONE}
    doc = {"format": lineapply.RUN_FILE_FORMAT, "writes": [
        {"op": ADD, "number": W, "service": None, "outcome": FAULT}, z_add, phone_write(device="sep000000000001"),
        phone_write(device=D2, pkid=P2)]}
    target = lineapply.restore_target(doc, D1, "runs/x.json")
    assert (target.device, target.pkid, target.model, target.protocol, target.outcome, target.at) == (
        "sep000000000001", P1, "Cisco 8845", "SIP", DONE, "2026-11-29T10:15:00Z")
    assert (target.before, target.left, target.left_kind) == (MON_NOM, BUREAU, lineapply.AFTER)
    assert target.run_file == Path("runs/x.json") and target.added == ((U7, Z),)  # a faulted add has no service
    assert target.added_taken_off() == ()  # no entry of U7 on the phone
    # A crash cut the run once the write was recorded: no after list, so CUCM must have the sent list.
    with_z = (*BUREAU, entry(U7, Z, line_service_url(URL, Z)))
    doc["writes"][2] = phone_write(outcome=IN_FLIGHT, after=None, sent=lineapply._entries(with_z))
    target = lineapply.restore_target(doc, D1, "runs/x.json")
    assert (target.outcome, target.left, target.left_kind) == (IN_FLIGHT, with_z, lineapply.SENT)
    assert target.added_taken_off() == ((U7, Z),)  # the restore takes that run's new service off the phone


def test_restores_digest_covers_the_device_its_pkid_and_every_field_of_the_list_sent_back_only():
    target = target_of(MON_NOM, BUREAU)
    found = lineapply.restore_digest(target)
    assert re.fullmatch(r"[0-9a-f]{12}", found)
    assert lineapply.restore_digest(replace(target, device=D1.lower(), left=MON_NOM, outcome=IN_FLIGHT)) == found
    for other in (replace(target, device=D2), replace(target, pkid=P2),
                  replace(target, before=(MON_NOM[1], MON_NOM[0])),
                  *(replace(target, before=(MON_NOM[0], replace(MON_NOM[1], **{k: v})))
                    for k, v in (("name", "Mon nom2"), ("url", LINE5 + "&x=1"), ("ascii", "Mon nom"),
                                 ("service_name", "Autre"), ("label", "B"), ("button", 1), ("uuid", U6)))):
        assert lineapply.restore_digest(other) != found


def test_what_keeps_a_phone_from_getting_its_list_back():
    target = target_of(MON_NOM, BUREAU)
    holds = lineapply.restore_holds
    assert holds(target, read_of(BUREAU), BUREAU, SERVICES) == ()  # as that write left it: it goes
    assert holds(target, read_of(BUREAU), tuple(reversed(BUREAU)), SERVICES) == ()  # compared as multisets
    (hold,) = holds(target, read_of(MON_NOM), MON_NOM, SERVICES)
    assert (hold.kind, hold.line()) == (AS_WANTED, f"{D1}: its list is already the one before that write: nothing sent")
    for entries in ((*BUREAU, entry(U2, "VisualVoiceMail", VVM)), BUREAU[:1],
                    (BUREAU[0], replace(BUREAU[1], name="X"))):
        (hold,) = holds(target, read_of(entries), entries, SERVICES)
        assert hold.kind == CHANGED and "neither the run file's after list nor its before list" in hold.reason
    (hold,) = holds(target, read_of(BUREAU[:1]), BUREAU, SERVICES)  # getPhone and SQL disagree
    assert hold.kind == CHANGED
    # An entry to send back whose service is gone, or whose copy URL is no longer its template.
    (hold,) = holds(target, read_of(BUREAU), BUREAU, {U1: SERVICES[U1]})
    assert (hold.kind, hold.reason) == (STALE, f"service {U5[:8]} is not among the services read")
    moved = {**SERVICES, U5: replace(SERVICES[U5], url=line_service_url("http://new.example/pdm", X))}
    (hold,) = holds(target, read_of(BUREAU), BUREAU, moved)
    assert hold.reason == f"stale copy of service {U5[:8]}: Update Subscriptions on it in CUCM first"
    # body_problem, with no name measured: a long Self Care name goes back as it was read.
    long_name = target_of((MON_NOM[0], replace(MON_NOM[1], name="N" * 40)), BUREAU)
    assert holds(long_name, read_of(BUREAU), BUREAU, SERVICES) == ()
    (hold,) = holds(target_of((MON_NOM[0], replace(MON_NOM[1], name="Mon\x1bnom")), BUREAU), read_of(BUREAU), BUREAU,
                    SERVICES)
    assert (hold.kind, hold.reason) == (BODY, "its list before that write is not sent: entry 2 has a control character")
    # The SQL read, as before any write, and a model or protocol other than the run file's.
    device_hold_ = lineapply.restore_device_hold
    assert device_hold_(target, read_of(BUREAU), ("SEP",)) is None
    assert device_hold_(target, None, ("SEP",)).kind == NOT_READ
    assert device_hold_(target, read_of(BUREAU, logins=1), ("SEP",)).kind == EM_LOGIN
    assert device_hold_(target, read_of(BUREAU, parameters=1), ("SEP",)).kind == PARAMETERS
    assert device_hold_(target, read_of(BUREAU), ("ATA",)).kind == NOT_DESK_PHONE
    assert device_hold_(target, read_of(BUREAU), ("SEP",), (target.device.lower(),)).kind == LEFT_OUT
    assert device_hold_(target, None, ("SEP",), (target.device,)).kind == LEFT_OUT
    hold = device_hold_(target, read_of(BUREAU, model="Cisco 8865"), ("SEP",))
    assert (hold.kind, hold.reason) == (CHANGED,
                                        "its model or protocol is not the one the run file gives: nothing sent")


def test_list_counts_give_what_a_new_list_adds_takes_off_and_renames_by_service():
    assert lineapply.list_counts(BUREAU, MON_NOM) == "+0 -0 ~1"
    assert lineapply.list_counts((*BUREAU, entry(U7, Z)), (MON_NOM[1], entry(U6, Y))) == "+1 -2 ~1"
    assert lineapply.list_counts(BUREAU, BUREAU) == "+0 -0 ~0"


def renamed_run(tmp_path):
    """SEP…01 lists Annuaires and « Mon nom », its Self Care copy of +33140000101's service U5; a
    whole run renames it 'Bureau', with its run file. Gives the fake (with a new client), the run
    and the run file's path."""
    fake = PhoneAxl().phone(D1, X).service(service_row(U1, "Annuaires", MENU)).service(own_row(U5, X, "Bureau"))
    fake.subscribe(U1, D1, ascii="Annuaires").subscribe(U5, D1, name="Mon nom")
    run_file = RunFile(tmp_path / "runs", actor="command line (jdoe)", digest="0123456789ab", now=lambda: NOW)
    ran = phones_run(fake, whole=True, run_file=run_file)
    assert ran.report.exit_code == 0 and [r["subname"] for r in fake.rows_of(D1)] == ["Annuaires", "Bureau"]
    fake.reconnect()
    return fake, ran, run_file.path


def restored(fake, ris, target, clock=None, **kw):
    """Run.restore on the fake, as the command line makes it (a lock of its own, reads that may
    sleep), on RisPort's fake clock."""
    clock = clock or ris.clock

    async def go():
        async with fake.client:
            run = Run(fake.client, asyncio.Lock(), ris=ris, clock=clock, pause=clock.sleep, sleep=True, **kw)
            return run, await run.restore(target, COLUMN)

    found = asyncio.run(go())
    fake.check()
    return found


def test_a_restore_sends_the_list_before_back_with_a_phones_checks_and_records_it(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="voicepdm")
    fake, ran, path = renamed_run(tmp_path)
    target = lineapply.restore_target(read_run_file(path), D1, path)
    digest = lineapply.restore_digest(target)
    fake.posts.clear()
    journal = Journal()
    run_file = RunFile(tmp_path / "runs", actor="command line (jdoe)", digest=digest, devices=[D1],
                       restored_from=str(path), now=lambda: NOW)
    _, report = restored(fake, ran.ris, target, on_write=journal, run_file=run_file, actor="command line (jdoe)")
    # Its reads under the lock (the services of the list to send, by pkid), the same again, the one updatePhone and
    # the after-check; then RisPort until it is back.
    assert fake.kinds() == ["phone", "lines", "getPhone", "service", "service", "phone", "lines", "getPhone",
                            "updatePhone", "getPhone", "phone", "lines"]
    assert [(r["subname"], r["ascii"]) for r in fake.rows_of(D1)] == [("Annuaires", "Annuaires"), ("Mon nom", "")]
    assert services_sent(fake.bodies("updatePhone")[0]) == (
        f"<name>{D1}</name><services>" + sent(U1, "Annuaires", "Annuaires", MENU, "Annuaires")
        + sent(U5, "Bureau", "Mon nom", LINE5) + "</services>")
    (result,) = report.results
    assert (result.item.op, result.outcome, result.back) == (PHONE_WRITE, DONE, 20)
    assert result.reason == f"restored from {path.name}: +0 -0 ~1"
    assert report.exit_code == 0 and report.held == () and report.stopped is None and report.left == 0
    assert [(item.op, item.device, phase) for item, phase in journal.calls] == [(PHONE_WRITE, D1, BEFORE),
                                                                                (PHONE_WRITE, D1, DONE)]
    doc = read_run_file(run_file.path)
    assert doc[lineapply.RESTORED_FROM] == str(path) and doc["digest"] == digest and doc["ended"] is not None
    (write,) = doc["writes"]
    assert entries_from(write["before"]) == target.left == BUREAU  # the phone as the restore found it
    assert entries_from(write["sent"]) == entries_from(write["after"]) == target.before
    assert write["changes"] == [] and write["outcome"] == DONE
    assert (f"line services: command line (jdoe): phone {D1}: done: restored from {path.name}: +0 -0 ~1; restarts"
            in caplog.text) and "Mon nom" not in caplog.text
    # Restored from its own run file, the phone gets the run's list again: a restore is undone the same way.
    fake.reconnect()
    again = lineapply.restore_target(read_run_file(run_file.path), D1, run_file.path)
    assert again.before == target.left and lineapply.restore_digest(again) != digest
    _, report = restored(fake, ran.ris, again)
    assert report.exit_code == 0 and [r["subname"] for r in fake.rows_of(D1)] == ["Annuaires", "Bureau"]


def test_a_restore_with_no_risport_is_a_bug_and_one_asked_to_stop_reads_nothing(tmp_path):
    fake, ran, path = renamed_run(tmp_path)
    target = lineapply.restore_target(read_run_file(path), D1, path)
    fake.posts.clear()
    _, report = restored(fake, None, target, clock=ran.clock)
    assert fake.posts == [] and report.stopped.kind == BUG and report.exit_code == 2
    assert "no RisPort client" in report.stopped.reason
    fake.reconnect()
    _, report = restored(fake, ran.ris, target, should_stop=lambda: True)
    assert fake.posts == [] and report.stopped.kind == ASKED and report.left == 1 and report.exit_code == 2


def test_a_restore_skips_a_phone_changed_between_its_reads_and_reads_a_maybe_done_write_back_once(tmp_path):
    fake, ran, path = renamed_run(tmp_path)
    target = lineapply.restore_target(read_run_file(path), D1, path)

    def renamed(f):  # someone else's change between the first reads and those just before the write
        f.rows_of(D1)[0]["subname"] = "Annuaire"

    fake.hook("getPhone", renamed, call=2)
    fake.posts.clear()
    _, report = restored(fake, ran.ris, target)
    assert "updatePhone" not in fake.kinds() and report.results == () and report.exit_code == 1
    (hold,) = report.held
    assert hold.kind == CHANGED and "between its first reads and those just before its write" in hold.reason
    # Sent, and the answer lost: never sent again, read back once (done: as sent), and the run stops.
    fake.rows_of(D1)[0]["subname"] = "Annuaires"
    fake.injections.clear()
    fake.inject("updatePhone", "stored-timeout")
    fake.reconnect()
    fake.posts.clear()
    _, report = restored(fake, ran.ris, target)
    assert fake.kinds().count("updatePhone") == 1
    assert [r["subname"] for r in fake.rows_of(D1)] == ["Annuaires", "Mon nom"]
    (result,) = report.results
    assert result.outcome == MAYBE_DONE and result.reason.endswith("never sent again; done: read back as sent")
    assert report.stopped.kind == MAYBE_DONE and report.exit_code == 2


@pytest.mark.parametrize("what", ["write log", "run file", "risport"])
def test_what_keeps_a_restore_from_being_recorded_or_seen_come_back_sends_nothing(tmp_path, what):
    """A restore's POST needs, as a run's: RisPort's read just before it, its record in the run
    file, then its row in the write log. Any of them failing stops the restore (2) with no
    updatePhone; a record left "not sent" in its own run file gives nothing to restore from."""
    fake, ran, path = renamed_run(tmp_path)
    target = lineapply.restore_target(read_run_file(path), D1, path)
    journal = Journal(fail=lambda item, phase: what == "write log" and phase == BEFORE)
    folder = tmp_path / "restores"
    if what == "run file":
        folder.write_text("a file where the run files' folder goes", encoding="utf-8")
    if what == "risport":
        ran.ris.fail("error", len(ran.ris.queries) + 1)
    run_file = RunFile(folder, actor="command line (jdoe)", digest=lineapply.restore_digest(target), now=lambda: NOW)
    fake.posts.clear()
    _, report = restored(fake, ran.ris, target, on_write=journal, run_file=run_file)
    assert "updatePhone" not in fake.kinds() and report.results == () and report.exit_code == 2
    assert [r["subname"] for r in fake.rows_of(D1)] == ["Annuaires", "Bureau"]  # as the run left it
    assert report.stopped.kind == {"write log": STORE, "run file": STORE, "risport": READ}[what]
    assert ": nothing sent" in report.stopped.reason
    assert [phase for _, phase in journal.calls] == ([BEFORE] if what == "write log" else [])
    if what != "write log":
        assert report.run_file is None
        return
    (write,) = read_run_file(run_file.path)["writes"]
    assert write["outcome"] == NOT_SENT
    with pytest.raises(lineapply.RestoreError, match=r"was not taken by CUCM \(not sent\)"):
        lineapply.restore_target(read_run_file(run_file.path), D1, run_file.path)


def test_a_restore_refused_read_back_otherwise_or_not_registered_before_settles_as_a_runs_phone_does(tmp_path):
    fake, ran, path = renamed_run(tmp_path)
    target = lineapply.restore_target(read_run_file(path), D1, path)
    # HTTP 401 on its updatePhone: refused, nothing more is sent (2).
    fake.inject("updatePhone", "401")
    fake.posts.clear()
    _, report = restored(fake, ran.ris, target)
    assert fake.kinds().count("updatePhone") == 1 and [r.outcome for r in report.results] == [REFUSED]
    assert report.stopped.kind == REFUSED and report.exit_code == 2
    # Read back other than sent (someone's change right after it): the restore stops (2), the lists kept.
    fake.injections.clear()
    fake.hook("getPhone", lambda f: f.rows_of(D1)[1].update(subname="Autre"), call=3)  # the after-check's
    fake.reconnect()
    fake.posts.clear()
    _, report = restored(fake, ran.ris, target)
    assert fake.kinds().count("updatePhone") == 1 and report.stopped.kind == DIFFERS and report.exit_code == 2
    (result,) = report.results
    assert result.outcome == DIFFERS and result.phone_sent == target.before and result.phone_before == target.left
    # A phone RisPort does not show registered: written, checked, and not waited for (0).
    fake.injections.clear()
    fake.rows_of(D1)[1].update(subname="Bureau", ascii="Bureau")  # as the run left it
    fake.reconnect()
    ran.ris.phone(D1, "unregistered")
    asked = len(ran.ris.queries)
    fake.posts.clear()
    _, report = restored(fake, ran.ris, target)
    (result,) = report.results
    assert (result.outcome, result.back, report.exit_code) == (DONE, None, 0)
    assert len(ran.ris.queries) == asked + 1  # its read before the write only
    assert [r["subname"] for r in fake.rows_of(D1)] == ["Annuaires", "Mon nom"]
