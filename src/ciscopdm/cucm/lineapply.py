"""Writing the line services' plan (cucm/lineservices.py) to CUCM: the pure part, the hold read,
and the engine that sends the writes.

What is here: the SQL that reads what holds a device back (the hold read) and one phone's rows
just before its write, with their parsing; the selection of what a command-line run or a job pass
writes (select); the digest that approves a command-line run; a phone's new list of services
(build_list) and the invariant it must keep; the checks of a list before it is sent; the restart
list; and the engine (Run, whose apply() is the entry point: apply_selection), which sends the
writes, each as one attempt, in the order of 3.4: the service adds and updates, each checked and
read back; then each phone's updatePhone, made from its own fresh reads, checked against the
plan's read, sent once, read back, and waited for until RisPort shows it registered again (3.5),
at a pace; then the service removals, each only once a fresh count finds none of its rows. Every
RisPort query of the engine goes through a RisBudget, and every write is recorded in the run file
(RunFile, 3.10) before its POST. Run.restore puts one phone's list back from a run file
(RestoreTarget, `directory-sync restore`), with the same checks around its one updatePhone.

Why a phone is written this way (the design notes, 3.5; as measured on CUCM):
- updatePhone <services> replaces the phone's whole list, and restarts the phone. So a phone gets
  one write with all its changes, built from a fresh getPhone: every entry as read, value for
  value, minus the planned unsubscriptions, with only the planned rewrites changed and the planned
  subscriptions appended (build_list). list_invariant_ok checks that rule again, written apart:
  a list that fails it is a bug, and the run stops;
- every updatePhone creates the subscription rows again with new pkids, so entries are matched by
  (service uuid, urlButtonIndex), and the digest leaves pkids out;
- a device is selected by its pkid (services.checked_pkid): no device name is ever quoted in SQL.

What holds a device back (3.3, 3.6): its name in phones.line_services_excluded (an admin's
choice on System > Phone Settings: Cisco PDM never writes it), service parameter rows (an
updatePhone would delete them), Service URL button rows (a round trip of buttons is untested), an
active Extension Mobility login, and anything that is not a desk phone (class 1, a name in
phones.device_prefixes, a model and a protocol read). The hold read fails closed: one row per
device (LEFT JOINs and COUNTs grouped by device), a device with no row is held, and the column of
telecastersubscribedparameter that points to telecastersubscribedservice is found in syscolumns
at run time (its name is not documented): none, or more than one, fails the read.

Reasons (Hold.reason) name devices, numbers and services, a service by the first 8 characters of
its uuid only: never a service name, a directory label or a copy name, which can be a person's
name (3.13). So the job may store, show and log them. The command line adds names on its stdout.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import time
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from typing import Any

from ciscopdm.cucm import lineservices, risport, soap
from ciscopdm.cucm.axl import AxlClient, PhoneEntry, PhoneReadError
from ciscopdm.cucm.lineservices import (
    Carriers,
    LinePlan,
    Removal,
    ServiceChange,
    SubscriptionChange,
    WantedService,
    service_description,
    update_fields,
    wanted_service,
)
from ciscopdm.cucm.services import (
    IN_LIST_MAX,
    LINE_DIGITS_RE,
    SERVICE_NAME_MAX,
    SERVICES_SQL,
    PhoneService,
    PhoneServices,
    Subscription,
    build_services,
    checked_pkid,
    normalize_uuid,
)
from ciscopdm.numbers import line_e164
from ciscopdm.plural import plural

PHONE = "1"  # typeclass Phone
DEVICE_PROFILE = "254"  # typeclass Device Profile

# A phone's usual time down after an updatePhone, by protocol (step 8: the 8845 SIP was back in
# about 10 s, the 7925 SCCP in 33 to 40 s).
DOWNTIME = {"SIP": 10, "SCCP": 40}

# What a phone's write does to one of its entries.
SUBSCRIBE, UNSUBSCRIBE, REWRITE = "subscribe", "unsubscribe", "rewrite"

# Hold.kind: what keeps an item out (the Directory Sync Jobs page counts each kind).
LEFT_OUT = "left out on Phone Settings"  # phones.line_services_excluded: until that setting changes
NOT_READ = "not read"
RENAMED = "renamed"
PROFILE = "device profile"
NOT_PHONE = "not a phone"
NOT_DESK_PHONE = "not a desk phone"
NO_MODEL = "model not read"
EM_LOGIN = "Extension Mobility login"
PARAMETERS = "service parameter rows"
BUTTONS = "Service URL buttons"
ENTRY = "unusable entry"
DUPLICATE = "listed twice"
STALE = "stale copy"
UPDATE_SUBSCRIBED = "service update with subscribers"
NEEDS_UPDATE = "service needs an update"
REMAIN = "subscriptions remain"
NO_PKID = "no pkid"
DESCRIBED = "description taken"
BODY = "list refused"
SERVICE_WAITS = "service not as wanted"  # a phone whose number's service write was held, refused or not reached
# The phone's own reads just before its write (3.5): skipped for this run or pass, planned again by the next.
UNREADABLE = "not readable"  # getPhone's fault or answer without <services>, or SQL rows that do not add up
CHANGED = "changed since the read"  # CUCM's answers differ, or differ from the plan's read
AS_WANTED = "already as wanted"  # the new list is the list read: nothing to send
EMPTY_LIST = "would have no entry"  # an empty <services> is never sent
# RisPort does not show it registered, and the run wrote UNVERIFIED_PER_PASS such phones already (3.5 step 6)
UNREGISTERED = "not registered"

LEFT_OUT_REASON = "left out on System > Phone Settings"  # Devices Left Out of Directory Sync

# The columns of telecastersubscribedparameter (a service parameter's value on one subscription).
# The one that points to telecastersubscribedservice is told by its name, as measured on CUCM.
PARAMETER_COLUMNS_SQL = """
SELECT c.colname AS colname
FROM syscolumns c
INNER JOIN systables t ON t.tabid = c.tabid
WHERE t.tabname = 'telecastersubscribedparameter'
ORDER BY c.colno
"""
_COLUMN_RE = re.compile(r"[a-z_][a-z0-9_]{0,127}")  # an Informix column name: safe in SQL text

# The hold read: one row per device asked for ({pkids}: at most IN_LIST_MAX PKID_RE-checked pkids),
# whatever it has. The LEFT JOINs multiply rows, so each count is DISTINCT. The button rows are
# joined a second time, with their condition in the ON clause (no Informix CASE). A login counts
# only with its profile row, as EM_LOGINS_SQL (inventory.py) reads them.
HOLDS_SQL = """
SELECT d.pkid AS pkid, d.name AS devicename, d.tkclass AS tkclass, tm.name AS modelname, tp.name AS protocol,
       COUNT(DISTINCT p.pkid) AS parameters, COUNT(DISTINCT tsb.pkid) AS buttons, COUNT(DISTINCT lp.pkid) AS logins
FROM device d
LEFT OUTER JOIN typemodel tm ON tm.enum = d.tkmodel
LEFT OUTER JOIN typedeviceprotocol tp ON tp.enum = d.tkdeviceprotocol
LEFT OUTER JOIN telecastersubscribedservice tss ON tss.fkdevice = d.pkid
LEFT OUTER JOIN telecastersubscribedparameter p ON p.{column} = tss.pkid
LEFT OUTER JOIN telecastersubscribedservice tsb ON tsb.fkdevice = d.pkid AND tsb.urlbuttonindex > 0
LEFT OUTER JOIN extensionmobilitydynamic emd ON emd.fkdevice = d.pkid
LEFT OUTER JOIN device lp ON lp.pkid = emd.fkdevice_currentloginprofile
WHERE d.pkid IN ({pkids})
GROUP BY d.pkid, d.name, d.tkclass, tm.name, tp.name
ORDER BY d.pkid
"""

# One phone just before its write (3.5 step 1), by pkid: the device LEFT JOINed with each of its
# subscription rows, for any service, so a device without one still gives one row. Each row has its
# own count of parameter rows; the device's columns and its logins repeat on every row.
PHONE_SQL = """
SELECT d.pkid AS pkid, d.name AS devicename, d.tkclass AS tkclass, tm.name AS modelname, tp.name AS protocol,
       tss.pkid AS subpkid, tss.fktelecasterservice AS service, tss.urlbuttonindex AS button,
       COUNT(DISTINCT p.pkid) AS parameters, COUNT(DISTINCT lp.pkid) AS logins
FROM device d
LEFT OUTER JOIN typemodel tm ON tm.enum = d.tkmodel
LEFT OUTER JOIN typedeviceprotocol tp ON tp.enum = d.tkdeviceprotocol
LEFT OUTER JOIN extensionmobilitydynamic emd ON emd.fkdevice = d.pkid
LEFT OUTER JOIN device lp ON lp.pkid = emd.fkdevice_currentloginprofile
LEFT OUTER JOIN telecastersubscribedservice tss ON tss.fkdevice = d.pkid
LEFT OUTER JOIN telecastersubscribedparameter p ON p.{column} = tss.pkid
WHERE d.pkid = '{pkid}'
GROUP BY d.pkid, d.name, d.tkclass, tm.name, tp.name, tss.pkid, tss.fktelecasterservice, tss.urlbuttonindex
ORDER BY tss.pkid
"""

# Its line appearances, as CARRIERS_SQL (lineservices.py) reads them. A query of its own, so that
# its rows and the subscription rows above do not multiply each other.
PHONE_LINES_SQL = """
SELECT dnpm.pkid AS pkid, dnpm.numplanindex AS lineindex, n.dnorpattern AS dnpattern, dnpm.e164mask AS e164mask
FROM devicenumplanmap dnpm
INNER JOIN numplan n ON n.pkid = dnpm.fknumplan AND n.tkpatternusage = 2
WHERE dnpm.fkdevice = '{pkid}'
ORDER BY dnpm.pkid
"""


def short(uuid: str) -> str:
    """A service as reasons name it: the first 8 characters of its uuid ("803576ce")."""
    return uuid[:8]


@dataclass(frozen=True)
class Hold:
    """Something kept out of a run or pass, and why.

    `reason` names devices, numbers and services (short()) only, never a service name, a label or
    a copy name. The subject (the device, else the model, else the number, else the service) is
    not repeated in it: line() puts it in front.

    In select(held=...), a hold keeps out: with a device, every change of that phone (it waits
    whole, so all its changes later go in one write); else with a model, every change of the
    phones of that model and protocol; else with a number, everything of that number; else with a
    service, that service's update (with its number's phone changes), or its removal with every
    phone that has one of its rows, whole (those unsubscriptions are removals too, and wait with
    it). The holds select makes follow the same rule, except NEEDS_UPDATE, which keeps out
    one number's changes of the device only (the number is in it for its reason), and REMAIN,
    which keeps out the removal only; they are select's answer, never passed back to it."""

    kind: str
    reason: str
    device: str | None = None
    number: str | None = None
    service: str | None = None  # a service's uuid
    model: str | None = None
    protocol: str | None = None
    devices: tuple[str, ...] = ()  # the devices concerned (an update's subscribers: they may restart)

    @property
    def subject(self) -> str:
        if self.device:
            return self.device
        if self.model is not None:
            return f"{self.model} {self.protocol or ''}".strip()
        if self.number:
            return self.number
        return f"service {short(self.service)}" if self.service else ""

    def line(self) -> str:
        return f"{self.subject}: {self.reason}" if self.subject else self.reason


# ----- The hold read ---------------------------------------------------------------------


@dataclass(frozen=True)
class DeviceHolds:
    """What the hold read gives for one device: what it is, and what a write of its list would lose."""

    pkid: str
    name: str  # as CUCM spells it
    tkclass: str | None  # typeclass: PHONE, DEVICE_PROFILE
    model: str | None  # typemodel's name ("Cisco 8845")
    protocol: str | None  # typedeviceprotocol's name ("SIP", "SCCP")
    parameters: int  # service parameter rows under its subscriptions
    buttons: int  # its subscription rows bound to a Service URL button
    logins: int  # active Extension Mobility logins on it


@dataclass(frozen=True)
class HoldRead:
    column: str  # telecastersubscribedparameter's column to telecastersubscribedservice (the phone reads use it)
    devices: Mapping[str, DeviceHolds]  # by pkid; a device asked for and not here was not read: it is held


def parameter_column(rows: Iterable[Mapping[str, str | None]]) -> str:
    """The column of telecastersubscribedparameter that points to telecastersubscribedservice, from
    the rows of PARAMETER_COLUMNS_SQL. Exactly one must exist, else no hold read is made."""
    found = [(r.get("colname") or "").strip().lower() for r in rows]
    matches = [c for c in found if "subscribedservice" in c]
    if len(matches) != 1:
        raise soap.CucmError(f"telecastersubscribedparameter has {len(matches)} column(s) to "
                             "telecastersubscribedservice, not one: no hold read")
    if not _COLUMN_RE.fullmatch(matches[0]):
        raise soap.CucmError("telecastersubscribedparameter's column to telecastersubscribedservice has an "
                             "unexpected name: no hold read")
    return matches[0]


def _checked_pkids(pkids: Iterable[str]) -> list[str]:
    checked = list(pkids)
    if any(checked_pkid(p) != p for p in checked):
        raise ValueError("not a pkid as CUCM's SQL gives it: never put in SQL text")
    return checked


def _checked_column(column: str) -> str:
    if not _COLUMN_RE.fullmatch(column):
        raise ValueError("not a column name: never put in SQL text")
    return column


def holds_query(pkids: Sequence[str], column: str) -> str:
    """HOLDS_SQL for 1 to IN_LIST_MAX devices."""
    checked = _checked_pkids(pkids)
    if not 0 < len(checked) <= IN_LIST_MAX:
        raise ValueError(f"a hold query reads 1 to {IN_LIST_MAX} devices")
    in_list = ", ".join(f"'{p}'" for p in checked)  # PKID_RE-checked: no quote can get in
    return HOLDS_SQL.replace("{column}", _checked_column(column)).replace("{pkids}", in_list)


def _count(row: Mapping[str, str | None], column: str, what: str) -> int:
    value = (row.get(column) or "").strip()
    if not value.isascii() or not value.isdigit():
        raise soap.CucmError(f"{what} gave a {column} count that is not a number")
    return int(value)


def parse_holds(rows: Iterable[Mapping[str, str | None]], asked: Collection[str]) -> dict[str, DeviceHolds]:
    """The rows of HOLDS_SQL, by pkid. A device asked for with no row is not in the result (held).
    Anything else unexpected (a second row for a device, a row for a device not asked for, a count
    that is not a number) fails the whole read: nothing is written from it."""
    wanted = set(asked)
    found: dict[str, DeviceHolds] = {}
    for r in rows:
        pkid = checked_pkid(r.get("pkid"))
        if pkid is None or pkid not in wanted:
            raise soap.CucmError("the hold read gave a row for a device it did not ask for")
        if pkid in found:
            raise soap.CucmError("the hold read gave two rows for one device")
        if not r.get("devicename"):
            raise soap.CucmError("the hold read gave a device without a name")
        found[pkid] = DeviceHolds(
            pkid=pkid,
            name=r["devicename"],
            tkclass=r.get("tkclass"),
            model=r.get("modelname"),
            protocol=r.get("protocol"),
            parameters=_count(r, "parameters", "the hold read"),
            buttons=_count(r, "buttons", "the hold read"),
            logins=_count(r, "logins", "the hold read"),
        )
    return found


async def read_holds(axl: AxlClient, pkids: Iterable[str]) -> HoldRead:
    """The hold read at the start of a run or pass (3.3 step 2): the column to the subscriptions
    first, then IN_LIST_MAX devices per query. Any error fails it (soap.CucmError): nothing is
    written from a read that may have missed a row."""
    column = parameter_column(await axl.sql(PARAMETER_COLUMNS_SQL))
    asked = sorted(set(_checked_pkids(pkids)))
    found: dict[str, DeviceHolds] = {}
    for i in range(0, len(asked), IN_LIST_MAX):
        chunk = asked[i : i + IN_LIST_MAX]
        found.update(parse_holds(await axl.sql(holds_query(chunk, column)), chunk))
    return HoldRead(column, found)


def plan_pkids(plan: LinePlan) -> tuple[str, ...]:
    """The pkids of the devices the plan changes: those the hold read reads."""
    changes = (*plan.subscribe, *plan.unsubscribe, *plan.rewrite, *(c for r in plan.remove for c in r.devices))
    return tuple(sorted({c.device_pkid for c in changes if c.device_pkid}))


# ----- One phone's read, just before its write ------------------------------------------------


@dataclass(frozen=True)
class SubscriptionRow:
    pkid: str  # the row's own pkid (a write by anyone else creates the rows again, with new ones)
    uuid: str | None  # its service (checked_pkid; None: not of the usual form)
    button: int | None  # urlbuttonindex (None: not read as a number)
    parameters: int  # its service parameter rows


@dataclass(frozen=True)
class LineRow:
    index: int | None
    dn: str | None
    mask: str | None


@dataclass(frozen=True)
class PhoneRead:
    """One phone as PHONE_SQL and PHONE_LINES_SQL give it. Two reads are equal only when nothing
    changed in between, the rows' own pkids included."""

    pkid: str
    name: str
    tkclass: str | None
    model: str | None
    protocol: str | None
    logins: int
    rows: tuple[SubscriptionRow, ...]  # every subscription row, for any service, by row pkid
    lines: tuple[LineRow, ...]

    @property
    def parameters(self) -> int:
        return sum(r.parameters for r in self.rows)

    @property
    def buttons(self) -> int:
        """Rows that are not in the phone's list (a Service URL button, or a button not read)."""
        return sum(1 for r in self.rows if r.button != 0)

    @property
    def pairs(self) -> Counter[tuple[str | None, int | None]]:
        """The rows as a multiset of (service uuid, button): what getPhone's entries must match."""
        return Counter((r.uuid, r.button) for r in self.rows)


def phone_query(pkid: str, column: str) -> str:
    (checked,) = _checked_pkids([pkid])
    return PHONE_SQL.replace("{column}", _checked_column(column)).replace("{pkid}", checked)


def phone_lines_query(pkid: str) -> str:
    (checked,) = _checked_pkids([pkid])
    return PHONE_LINES_SQL.replace("{pkid}", checked)


def _digits(value: str | None) -> int | None:
    value = (value or "").strip()
    return int(value) if value.isascii() and value.isdigit() else None


def parse_phone(
    pkid: str, rows: Sequence[Mapping[str, str | None]], line_rows: Iterable[Mapping[str, str | None]],
) -> PhoneRead | None:
    """The rows of phone_query and phone_lines_query. None when the device gave no row (it is gone,
    or was deleted and created again). Rows that disagree on the device, a subscription row twice,
    or a count that is not a number fail the read (soap.CucmError): the phone is not written."""
    if not rows:
        return None
    device = {(r.get("pkid"), r.get("devicename"), r.get("tkclass"), r.get("modelname"), r.get("protocol"),
               _count(r, "logins", "the phone read")) for r in rows}
    if len(device) != 1:
        raise soap.CucmError("the phone read gave rows that disagree on the device")
    ((found_pkid, name, tkclass, model, protocol, logins),) = device
    if checked_pkid(found_pkid) != pkid or not name:
        raise soap.CucmError("the phone read gave another device, or one without a name")
    subscriptions: dict[str, SubscriptionRow] = {}
    for r in rows:
        sub = r.get("subpkid")
        if sub is None:  # the LEFT JOIN's row of a device without any subscription
            if len(rows) != 1:
                raise soap.CucmError("the phone read gave a row without a subscription among others")
            continue
        if sub in subscriptions:
            raise soap.CucmError("the phone read gave one subscription row twice")
        subscriptions[sub] = SubscriptionRow(sub, checked_pkid(r.get("service")), _digits(r.get("button")),
                                             _count(r, "parameters", "the phone read"))
    lines = tuple(LineRow(_digits(r.get("lineindex")), r.get("dnpattern"), r.get("e164mask")) for r in line_rows)
    return PhoneRead(pkid, name, tkclass, model, protocol, logins,
                     tuple(subscriptions[k] for k in sorted(subscriptions)), lines)


async def phone_rows(
    axl: AxlClient, pkid: str, column: str, *, sleep: bool = True,
) -> tuple[list[dict[str, str | None]], list[dict[str, str | None]]]:
    """The rows of phone_query, then those of phone_lines_query: one request each, in that order.
    sleep=False under the write lock (AxlClient._call). Any error raises, as AxlClient.sql's do."""
    rows = await axl.sql(phone_query(pkid, column), sleep=sleep)
    return rows, await axl.sql(phone_lines_query(pkid), sleep=sleep)


async def read_phone(axl: AxlClient, pkid: str, column: str, *, sleep: bool = True) -> PhoneRead | None:
    """One phone's fresh read by pkid (3.5 step 1): its device with every subscription row, and its
    line appearances (parse_phone; None: the device gave no row). Any error raises: a request's,
    or soap.CucmError for rows that do not add up."""
    return parse_phone(pkid, *await phone_rows(axl, pkid, column, sleep=sleep))


def phone_numbers(lines: Iterable[LineRow], region: str) -> frozenset[str]:
    """The numbers a phone's lines give, derived as lineservices.build_carriers derives them: the
    External Phone Number Mask applied to the DN (numbers.line_e164 with general.default_region)."""
    return frozenset(n for line in lines if line.dn and (n := line_e164(line.dn, line.mask, region)) is not None)


def carried_numbers(carriers: Carriers, device: str) -> frozenset[str]:
    """The numbers the plan's read gave this device: what phone_numbers must give again."""
    key = device.upper()
    return frozenset(n for n, holders in carriers.by_number.items() if any(h.key == key for h in holders))


def left_out(device: str, excluded: Collection[str]) -> bool:
    """Is the device in phones.line_services_excluded (`excluded`)? Names compare ignoring case."""
    key = device.upper()
    return any(key == name.upper() for name in excluded)


def device_hold(found: DeviceHolds | PhoneRead | None, device: str, device_prefixes: Sequence[str],
                excluded: Collection[str] = ()) -> Hold | None:
    """Why this device's list may not be written, or None: what the hold read (3.3) and the phone's
    read just before its write (3.5 step 1) check alike. `device` is the name the plan has for it.
    A device in `excluded` (phones.line_services_excluded) is held first, whatever CUCM gives for
    it: an admin left it out, and only that setting releases it."""
    def held(kind: str, reason: str) -> Hold:
        return Hold(kind, reason, device=device)

    if left_out(device, excluded):
        return held(LEFT_OUT, LEFT_OUT_REASON)
    if found is None:
        return held(NOT_READ, "CUCM gave no row for it (deleted, or deleted and created again?)")
    if found.name.upper() != device.upper():
        return held(RENAMED, "its name in CUCM is not the one the plan read")
    if found.tkclass == DEVICE_PROFILE:
        return held(PROFILE, "a device profile: only phones are written (updateDeviceProfile is untested)")
    if found.tkclass != PHONE:
        return held(NOT_PHONE, "not a phone")
    if not device.upper().startswith(tuple(p.upper() for p in device_prefixes)):
        return held(NOT_DESK_PHONE, "not a desk phone (phones.device_prefixes)")
    if not found.model or not found.protocol:
        return held(NO_MODEL, "its model or protocol was not read")
    if found.logins:
        return held(EM_LOGIN, "an Extension Mobility login is active")
    if found.parameters:
        return held(PARAMETERS, plural("1 service parameter row (an update would delete it)",
                                       "{n} service parameter rows (an update would delete them)",
                                       found.parameters).format(n=found.parameters))
    if found.buttons:
        return held(BUTTONS, plural("1 Service URL button", "{n} Service URL buttons", found.buttons).format(
            n=found.buttons) + ": a round trip of buttons is untested")
    return None


# ----- The selection -------------------------------------------------------------------------


@dataclass(frozen=True)
class PhoneWork:
    """One phone's write: all its selected changes, across the selected numbers (one updatePhone,
    so one restart)."""

    device: str  # as the plan spells it
    pkid: str
    model: str
    protocol: str
    subscribe: tuple[SubscriptionChange, ...] = ()
    unsubscribe: tuple[SubscriptionChange, ...] = ()
    rewrite: tuple[SubscriptionChange, ...] = ()

    @property
    def key(self) -> str:
        return self.device.upper()

    def changes(self) -> tuple[tuple[str, SubscriptionChange], ...]:
        """(operation, change), by number."""
        found = [(SUBSCRIBE, c) for c in self.subscribe] + [(UNSUBSCRIBE, c) for c in self.unsubscribe] + [
            (REWRITE, c) for c in self.rewrite]
        return tuple(sorted(found, key=lambda oc: (oc[1].number, _OPS.index(oc[0]), oc[1].subscription or "")))

    @property
    def numbers(self) -> tuple[str, ...]:
        return tuple(sorted({c.number for _, c in self.changes()}))


_OPS = (SUBSCRIBE, REWRITE, UNSUBSCRIBE)


@dataclass(frozen=True)
class Selection:
    """What one command-line run or one job pass writes, in the plan's words, and what it holds."""

    adds: tuple[ServiceChange, ...] = ()  # by number
    # by number; services with no subscription row, or a rename whose rows are all in phones' lists (renamable)
    updates: tuple[ServiceChange, ...] = ()
    phones: tuple[PhoneWork, ...] = ()  # by device name
    removals: tuple[Removal, ...] = ()  # by number, then uuid; each only once its rows go in this run
    wanted: Mapping[str, WantedService] = field(default_factory=dict)  # each selected number's names
    held: tuple[Hold, ...] = ()  # what was kept out, in the scope, by subject (Hold.subject)
    left: int = 0  # writes left for the next run or pass (the cap, the first of a model)
    again: tuple[str, ...] = ()  # phones written now that other changes will restart again later
    first: str | None = None  # the first phone of a model not tried yet, written alone
    numbers: tuple[str, ...] = ()  # the scope (--number)
    devices: tuple[str, ...] = ()  # the scope (--device), in upper case

    def writes(self) -> int:
        return len(self.adds) + len(self.updates) + len(self.phones) + len(self.removals)

    @property
    def empty(self) -> bool:
        return not self.writes()


def _number_of(removal: Removal) -> str:
    return removal.service.number or ""


RENAME_FIELDS = frozenset({"name", "ASCII name"})
# Why a rename is held, after "has N subscription rows" (the plan's read, then the engine's).
NOT_ALL_LISTED = ", not all in a phone's list (a new name is written only when every row is)"


def is_rename(change: ServiceChange) -> bool:
    """An update that changes the service's name only (its ASCII name goes with it)."""
    return bool(change.fields) and set(change.fields) <= RENAME_FIELDS


def renamable(change: ServiceChange, rows: Sequence[Subscription]) -> bool:
    """May this update be written although the service has subscription rows? Only a
    rename, and only while every row is an entry of a phone's list: a test on CUCM 15 renamed a
    subscribed service (updateIpPhoneServices newServiceName) and no subscribed phone
    restarted; CUCM rewrote their cnf.xml <name> only, and each phone kept showing its own copy
    of the name, which the plan's rewrites then change, one phone write each. Rows on device
    profiles (Autogenerated Profiles included) and on Service URL buttons were not tried, nor was
    any other field: those updates stay held with their number."""
    return is_rename(change) and all(not r.profile and not r.button for r in rows)


def _subscribed(number: str, change: ServiceChange, rows: Sequence[Subscription]) -> Hold:
    devices = tuple(sorted({r.device for r in rows}, key=str.upper))
    uuid = change.current.uuid
    return Hold(UPDATE_SUBSCRIBED,
                f"service {short(uuid)} needs an update ({', '.join(change.fields)}) and has "
                + plural("1 subscription row", "{n} subscription rows", len(rows)).format(n=len(rows))
                + (NOT_ALL_LISTED if is_rename(change) else "")
                + f": held with {number}'s phone changes ("
                + plural("its subscriber", "each of its {n} subscribers", len(devices)).format(n=len(devices))
                + " may restart at once if it is written)",
                number=number, service=uuid, devices=devices)


def select(
    plan: LinePlan,
    services: PhoneServices,
    holds: Mapping[str, DeviceHolds],
    *,
    labels: Mapping[str, str | None],
    phone_base_url: str,
    device_prefixes: Sequence[str] = ("SEP",),
    tried: Collection[tuple[str, str]] = (),
    numbers: Collection[str] = (),
    devices: Collection[str] = (),
    cap: int | None = None,
    held: Iterable[Hold] = (),
    excluded: Collection[str] = (),
) -> Selection:
    """What a run or pass writes of the plan (3.3 step 3, 3.6). Pure.

    `services` and `labels` are what the plan was made from (an update's subscriber rows, the
    numbers' names), `holds` the hold read's devices (HoldRead.devices), `tried` the (model,
    protocol) pairs Cisco PDM has written, checked and seen back, `held` the job's own holds
    (Hold says what each keeps out), its waiting removals included: a service removal waiting
    holds the phones of its rows with it, so one missed read never unsubscribes them all, and
    `excluded` phones.line_services_excluded, the devices never written.

    1. The holds come out first. A device in `excluded` (LEFT_OUT), one the hold read did not
       give, or that it shows is not a desk phone, or with parameter rows, Service URL buttons or
       a login: all its changes. A number's service add or update is not held for it. An update of
       a service with any subscription row (any device, buttons and Autogenerated Profiles
       included), unless it is a rename and every row is in a phone's list (renamable): that
       number, whole. A removal whose rows cannot all go in this run: "N
       subscriptions remain" (a device left out keeps its row, so the removal waits as long as it
       is left out).
    2. Then the scope. `numbers`: those numbers only. `devices`: those phones' changes only, with
       the service adds they need, never an update or a removal; a change of a number whose service
       needs an update is held then.
    3. Then the first phone of a model not tried: if there is one, the run is cut to the first such
       phone (by name), with the service writes it needs. Else the cap: numbers are taken whole, in
       sorted order, each with its service write, its phones and its removals, until the next would
       go over `cap` writes (one per service write, one per phone); a first number alone bigger
       than the cap is cut by device name, without its removals. A phone is taken whole: with
       all its changes in the scope, for every number, and the service writes they need.

    A phone touched by several numbers gets all their changes in one write (one restart); only a
    scope (`numbers`) or a hold on one of its numbers leaves some for later (Selection.again)."""
    cap = lineservices.MAX_WRITES_PER_PASS if cap is None else cap
    prefixes = tuple(p.upper() for p in device_prefixes)
    in_numbers = frozenset(numbers)
    in_devices = frozenset(d.upper() for d in devices)
    tried = frozenset(tried)

    changes: list[tuple[str, SubscriptionChange]] = [
        *((SUBSCRIBE, c) for c in plan.subscribe), *((UNSUBSCRIBE, c) for c in plan.unsubscribe),
        *((REWRITE, c) for c in plan.rewrite), *((UNSUBSCRIBE, c) for r in plan.remove for c in r.devices)]
    adds = {c.wanted.number: c for c in plan.add}
    updates = {c.wanted.number: c for c in plan.update}
    removals = sorted(plan.remove, key=lambda r: (_number_of(r), r.service.uuid))

    # The holds, by what they keep out.
    by_device: dict[str, list[Hold]] = defaultdict(list)
    by_model: dict[tuple[str, str | None], list[Hold]] = defaultdict(list)
    by_number: dict[str, list[Hold]] = defaultdict(list)
    by_service: dict[str, list[Hold]] = defaultdict(list)
    for hold in held:
        if hold.device:
            by_device[hold.device.upper()].append(hold)
        elif hold.model is not None:
            by_model[(hold.model, hold.protocol)].append(hold)
        elif hold.number:
            by_number[hold.number].append(hold)
        elif hold.service:
            by_service[hold.service].append(hold)
    for number, change in updates.items():
        rows = services.subscriptions_of(change.current.uuid)
        if rows and not renamable(change, rows):
            by_number[number].append(_subscribed(number, change, rows))
        by_number[number] += by_service.get(change.current.uuid, [])  # an update held takes its number
    for removal in removals:  # a removal held takes the phones of its rows, whole
        for c in removal.devices:
            by_device[c.key] += by_service.get(removal.service.uuid, [])
    found_by_key: dict[str, DeviceHolds | None] = {}
    for _, c in changes:
        if c.key in found_by_key:
            continue
        found = found_by_key[c.key] = holds.get(c.device_pkid or "")
        problem = device_hold(found, c.device, prefixes, excluded)
        if problem is not None:
            by_device[c.key].insert(0, problem)
        if found is not None:
            by_device[c.key] += by_model.get((found.model, found.protocol), [])

    collected: dict[Hold, None] = {}

    def blocked(found: Iterable[Hold]) -> bool:
        found = list(found)
        collected.update(dict.fromkeys(found))
        return bool(found)

    def in_scope(number: str) -> bool:
        return not in_numbers or number in in_numbers

    live: list[tuple[str, SubscriptionChange]] = []
    for op, c in changes:
        if not in_scope(c.number) or (in_devices and c.key not in in_devices):
            continue
        found = [*by_device.get(c.key, ()), *by_number.get(c.number, ())]
        if not found and in_devices and c.number in updates:
            found = [Hold(NEEDS_UPDATE, f"its service for {c.number} needs an update, which a run limited to devices "
                                        "never sends", device=c.device, number=c.number)]
        if not blocked(found):
            live.append((op, c))
    needed = {c.number for op, c in live if op == SUBSCRIBE and c.service is None}
    live_adds: dict[str, ServiceChange] = {}
    for number, change in adds.items():
        if in_scope(number) and (not in_devices or number in needed) and not blocked(by_number.get(number, ())):
            live_adds[number] = change
    live_updates: dict[str, ServiceChange] = {}
    live_removals: list[Removal] = []
    if not in_devices:
        for number, change in updates.items():
            if in_scope(number) and not blocked(by_number.get(number, ())):
                live_updates[number] = change
        unsubscribed = {c for op, c in live if op == UNSUBSCRIBE}
        for removal in removals:
            number, uuid = _number_of(removal), removal.service.uuid
            if not in_scope(number) or blocked([*by_number.get(number, ()), *by_service.get(uuid, ())]):
                continue
            remaining = removal.subscriptions + removal.buttons - sum(1 for c in removal.devices if c in unsubscribed)
            kept = sum(1 for c in removal.devices if left_out(c.device, excluded))
            why = (" (" + plural("1 on a device", "{n} on devices", kept).format(n=kept) + f" {LEFT_OUT_REASON})"
                   if kept else "")
            if remaining > 0 and blocked([Hold(REMAIN, plural("1 subscription remains", "{n} subscriptions remain",
                                                              remaining).format(n=remaining)
                                               + f"{why}: it is removed once it has none", service=uuid)]):
                continue
            live_removals.append(removal)

    live_keys = sorted({c.key for _, c in live})
    untried = [k for k in live_keys if (found_by_key[k].model, found_by_key[k].protocol) not in tried]
    first = untried[0] if untried else None
    if first is not None:  # written alone, with the service writes its subscriptions and rewrites need
        taken = [(op, c) for op, c in live if c.key == first]
        need = sorted({c.number for op, c in taken if op != UNSUBSCRIBE})
        take_adds = [live_adds[n] for n in need if n in live_adds]
        take_updates = [live_updates[n] for n in need if n in live_updates]
        take_removals: list[Removal] = []
    else:
        taken, take_adds, take_updates, take_removals = _whole_numbers(live, live_adds, live_updates,
                                                                       live_removals, cap)

    phones = _phones(taken, found_by_key)
    want = {c.wanted.number: c.wanted for c in (*plan.add, *plan.update)}
    chosen = sorted({*(c.wanted.number for c in (*take_adds, *take_updates)),
                     *(c.number for op, c in taken if op != UNSUBSCRIBE)})
    wanted = {n: want.get(n) or wanted_service(n, labels.get(n), phone_base_url) for n in chosen}

    planned: dict[str, set[tuple[str, SubscriptionChange]]] = defaultdict(set)
    for op, c in changes:
        planned[c.key].add((op, c))
    done = set(taken)
    again = tuple(p.device for p in phones if not planned[p.key] <= done)

    for device in plan.no_pkid:
        if not in_devices or device.upper() in in_devices:
            collected[Hold(NO_PKID, "CUCM gave no pkid of the usual form for it, or two different ones: it gets no "
                                    "change", device=device)] = None
    for number, found in plan.held_adds.items():
        if in_scope(number):
            for service in found:
                collected[Hold(DESCRIBED, f"no service added while service {short(service.uuid)} has Cisco PDM's "
                                          "description for it: correct or delete it in CUCM first",
                               number=number, service=service.uuid)] = None

    selection = Selection(
        adds=tuple(take_adds),
        updates=tuple(take_updates),
        phones=phones,
        removals=tuple(take_removals),
        wanted=wanted,
        held=tuple(sorted(collected, key=lambda h: (h.subject.upper(), h.kind, h.reason))),
        again=again,
        first=next((p.device for p in phones if p.key == first), None),
        numbers=tuple(sorted(in_numbers)),
        devices=tuple(sorted(in_devices)),
    )
    live_writes = len(live_adds) + len(live_updates) + len(live_removals) + len(live_keys)
    return replace(selection, left=live_writes - selection.writes())


def _whole_numbers(
    live: Sequence[tuple[str, SubscriptionChange]],
    adds: Mapping[str, ServiceChange],
    updates: Mapping[str, ServiceChange],
    removals: Sequence[Removal],
    cap: int,
) -> tuple[list[tuple[str, SubscriptionChange]], list[ServiceChange], list[ServiceChange], list[Removal]]:
    """The cap (3.6): numbers taken whole, in sorted order, each with its service write, its
    removals and its phones, until the next would go over `cap`. Each phone goes whole: with every
    live change it has, for any number, and the service write each of its subscriptions and
    rewrites needs. So no phone is written in two runs or passes for the changes it has now (one
    restart: 3.6, 3.18), and a phone or a service write an earlier number brought costs nothing
    more. A first number alone bigger than the cap is cut by device name: its service write, then
    as many of its phones as fit, each whole with the service writes it needs; its removals wait
    (their rows would not all go). A removal goes only with its own number."""
    by_key: dict[str, list[tuple[str, SubscriptionChange]]] = defaultdict(list)
    for op, c in live:
        by_key[c.key].append((op, c))

    def writes(number: str) -> int:  # its service writes
        return (number in adds) + (number in updates)

    def needs(key: str) -> set[str]:  # the numbers whose service writes the phone's changes need
        return {c.number for op, c in by_key[key] if op != UNSUBSCRIBE and writes(c.number)}

    phones: set[str] = set()
    serviced: set[str] = set()  # the numbers whose service writes are taken
    take_removals: list[Removal] = []
    total = 0
    numbers = sorted({*adds, *updates, *(_number_of(r) for r in removals), *(c.number for _, c in live)})
    for number in numbers:
        mine = [r for r in removals if _number_of(r) == number]
        new = sorted({c.key for _, c in live if c.number == number} - phones)
        services = ({number} if writes(number) else set()).union(*map(needs, new)) - serviced
        cost = sum(map(writes, services)) + len(mine) + len(new)
        if total + cost > cap:
            if total == 0 and writes(number) <= cap:
                room = cap - writes(number)
                serviced |= {number} if writes(number) else set()
                for key in new:
                    more = needs(key) - serviced
                    price = 1 + sum(map(writes, more))
                    if price > room:
                        break
                    room -= price
                    phones.add(key)
                    serviced |= more
            break
        phones.update(new)
        serviced |= services
        take_removals += mine
        total += cost
    taken = [(op, c) for op, c in live if c.key in phones]
    take_adds = [adds[n] for n in sorted(serviced) if n in adds]
    take_updates = [updates[n] for n in sorted(serviced) if n in updates]
    return taken, take_adds, take_updates, take_removals


def _phones(taken: Iterable[tuple[str, SubscriptionChange]],
            found_by_key: Mapping[str, DeviceHolds | None]) -> tuple[PhoneWork, ...]:
    grouped: dict[str, list[tuple[str, SubscriptionChange]]] = defaultdict(list)
    for op, c in taken:
        grouped[c.key].append((op, c))
    phones = []
    for key in sorted(grouped):
        found = found_by_key[key]
        assert found is not None and found.model and found.protocol  # held otherwise (device_hold)
        mine = grouped[key]

        def of(op: str) -> tuple[SubscriptionChange, ...]:
            return tuple(sorted((c for o, c in mine if o == op), key=lambda c: (c.number, c.subscription or "")))

        phones.append(PhoneWork(mine[0][1].device, found.pkid, found.model, found.protocol,
                                subscribe=of(SUBSCRIBE), unsubscribe=of(UNSUBSCRIBE), rewrite=of(REWRITE)))
    return tuple(phones)


def digest(selection: Selection) -> str:
    """12 hex characters of SHA-256 over what the selection writes: the sorted list of (operation,
    number, device, service uuid or "new", wanted name, URL, ASCII name), plus the scope (3.3 step 4).
    pkids are left out: every updatePhone creates the rows again. An update's operation names its
    fields, so a field that differs since the list was shown changes the digest too.

    It approves the changes, not the bodies: each phone's body is built at write time from a fresh
    getPhone, and the checks of 3.5 skip the phone or stop the run on any surprise."""
    def names(number: str) -> tuple[str, str, str]:
        wanted = selection.wanted[number]
        return wanted.name, wanted.url, wanted.ascii_name

    items: list[tuple[str, ...]] = []
    for change in selection.adds:
        items.append(("add", change.wanted.number, "", "new", *names(change.wanted.number)))
    for change in selection.updates:
        items.append((f"update {', '.join(change.fields)}", change.wanted.number, "", change.current.uuid,
                      *names(change.wanted.number)))
    for phone in selection.phones:
        for op, c in phone.changes():
            details = ("", "", "") if op == UNSUBSCRIBE else names(c.number)
            items.append((op, c.number, phone.key, c.service or "new", *details))
    for removal in selection.removals:
        items.append(("remove", _number_of(removal), "", removal.service.uuid, "", "", ""))
    payload = json.dumps([sorted(items), ["scope", list(selection.numbers), list(selection.devices)]],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


# ----- A phone's new list --------------------------------------------------------------------


@dataclass(frozen=True)
class Copy:
    """What a phone's entry for a number's service must hold: the service as read back (its uuid,
    name and URL template, after its add or update) and the directory's names (copy_for)."""

    uuid: str
    service_name: str
    name: str
    url: str
    ascii: str = ""


def copy_for(uuid: str, service_name: str, template: str, wanted: WantedService) -> Copy:
    """The copy for a number: the template and the service name as CUCM gives them back, never
    computed ones; the copy name and its ASCII form as the directory wants them. The uuid is
    taken in either form (an add returns "{UPPER}") and kept as getPhone's entries have it, so
    build_list and the after-check compare like with like; one that is not a pkid raises
    ValueError."""
    checked = checked_pkid(uuid)
    if checked is None:
        raise ValueError("a copy for a service whose uuid is not a pkid")
    return Copy(checked, service_name, wanted.name, template, wanted.ascii_name)


@dataclass(frozen=True)
class EntryChange:
    """One change to a phone's list, resolved: the service's uuid (an added one's included)."""

    op: str  # SUBSCRIBE, UNSUBSCRIBE or REWRITE
    uuid: str
    copy: Copy | None = None  # SUBSCRIBE and REWRITE


def entry_changes(phone: PhoneWork, copies: Mapping[str, Copy]) -> tuple[EntryChange, ...]:
    """The phone's changes as build_list takes them. `copies`: number -> the copy its entries must
    hold (copy_for); a subscription to the service to add takes the uuid the add returned. A number
    without a copy (its service is not as wanted), or a copy of another service, raises ValueError."""
    found = []
    for op, c in phone.changes():
        if op == UNSUBSCRIBE:
            if not c.service:
                raise ValueError(f"an unsubscription of {phone.device} without its service")
            found.append(EntryChange(UNSUBSCRIBE, c.service))
            continue
        copy = copies.get(c.number)
        if copy is None:
            raise ValueError(f"no copy for {c.number}: its service is not as wanted")
        if c.service is not None and c.service != copy.uuid:
            raise ValueError(f"the copy for {c.number} is of service {short(copy.uuid)}, not {short(c.service)}")
        found.append(EntryChange(op, copy.uuid, copy))
    return tuple(found)


class ListError(ValueError):
    """The planned changes do not fit the phone's list as read: one to remove or rewrite is not
    there once, or one to add is there already. The cross-checks run before build_list, so this is
    a bug: the run stops."""


def build_list(entries: Sequence[PhoneEntry], work: Sequence[EntryChange]) -> tuple[PhoneEntry, ...]:
    """The phone's new list (3.5 step 4), in getPhone's order: every entry as read, value for value
    (foreign services, additional directories, ASCII names), minus the planned unsubscriptions,
    with the planned rewrites given the copy's name, URL and ASCII name, then the planned
    subscriptions appended. Only entries in the list (button 0) are changed; at most one change per
    service, which must find its entry there exactly once (a subscription: not at all). A change's
    uuid must be as getPhone's entries have it (lower case, no braces: copy_for)."""
    changes: dict[str, EntryChange] = {}
    for change in work:
        if checked_pkid(change.uuid) != change.uuid:
            raise ListError("a change for a service uuid not in the form getPhone's entries have")
        if change.uuid in changes:
            raise ListError(f"two changes for service {short(change.uuid)}")
        if change.op not in _OPS or (change.op != UNSUBSCRIBE and (change.copy is None
                                                                    or change.copy.uuid != change.uuid)):
            raise ListError(f"a change for service {short(change.uuid)} that cannot be made")
        changes[change.uuid] = change
    listed = Counter(e.uuid for e in entries if e.button == 0)
    for uuid, change in changes.items():
        if listed[uuid] != (0 if change.op == SUBSCRIBE else 1):
            raise ListError(f"a {change.op} of service {short(uuid)}, which the list has {listed[uuid]} time(s)")
    new = []
    for entry in entries:
        change = changes.get(entry.uuid or "") if entry.button == 0 else None
        if change is None:
            new.append(entry)
        elif change.op == REWRITE:
            new.append(replace(entry, name=change.copy.name, url=change.copy.url, ascii=change.copy.ascii))
    for change in work:
        if change.op == SUBSCRIBE:
            new.append(PhoneEntry(change.uuid, change.copy.service_name, change.copy.name, change.copy.url, 0, "",
                                  change.copy.ascii))
    return tuple(new)


def list_invariant_ok(read: Sequence[PhoneEntry], new: Sequence[PhoneEntry], work: Sequence[EntryChange]) -> bool:
    """The rule build_list keeps, checked apart (3.5 step 4): the new list is the read list minus
    exactly the planned unsubscriptions, in the same order, with only the planned rewrites changed
    (name, URL and ASCII name only), then only the planned subscriptions, each of a service the list
    did not have. The work is one change per service, each uuid in getPhone's form. A list that
    fails it is never sent: it is a bug."""
    if len({c.uuid for c in work}) != len(work) or any(checked_pkid(c.uuid) != c.uuid for c in work):
        return False
    unsubscribe = Counter(c.uuid for c in work if c.op == UNSUBSCRIBE)
    rewrites = [c for c in work if c.op == REWRITE]
    subscribes = [c for c in work if c.op == SUBSCRIBE]
    rewrite = {c.uuid: c.copy for c in rewrites}
    if len(rewrites) + len(subscribes) + sum(unsubscribe.values()) != len(work):
        return False  # an operation that is none of the three
    kept, removed = [], Counter()
    for entry in read:
        if entry.button == 0 and entry.uuid in unsubscribe:
            removed[entry.uuid] += 1
        else:
            kept.append(entry)
    if removed != unsubscribe or len(new) != len(kept) + len(subscribes):
        return False
    rewritten: Counter[str] = Counter()
    for before, after in zip(kept, new):
        copy = rewrite.get(before.uuid or "") if before.button == 0 else None
        if copy is None:
            if after != before:
                return False
            continue
        if after != replace(before, name=copy.name, url=copy.url, ascii=copy.ascii):
            return False
        rewritten[before.uuid] += 1
    if any(rewritten[uuid] != 1 for uuid in rewrite):
        return False
    listed = {e.uuid for e in read if e.button == 0}
    for change, after in zip(subscribes, new[len(kept):]):
        copy = change.copy
        if copy is None or change.uuid in listed or after != PhoneEntry(
                change.uuid, copy.service_name, copy.name, copy.url, 0, "", copy.ascii):
            return False
    return True


# ----- Checks before a write ----------------------------------------------------------------


def _uuid(entry: PhoneEntry) -> str:
    """As axl.update_phone_services reads it."""
    return (entry.uuid or "").strip().strip("{}").lower()


def entry_hold(device: str, entries: Sequence[PhoneEntry]) -> Hold | None:
    """Why getPhone's list holds the phone (3.5 step 2), or None: an entry without a usable uuid, or
    with an empty service name, name or URL; a Service URL button entry (a button other than 0, or
    a URL label: never written back); a service listed twice."""
    seen: set[str] = set()
    for place, entry in enumerate(entries, 1):
        uuid = _uuid(entry)
        if checked_pkid(uuid) is None:
            return Hold(ENTRY, f"entry {place} has no service uuid of the usual form", device=device)
        if not (entry.service_name.strip() and entry.name.strip() and entry.url.strip()):
            return Hold(ENTRY, f"entry {place} (service {short(uuid)}) has an empty name or URL", device=device,
                        service=uuid)
        if entry.button != 0 or entry.label:
            return Hold(BUTTONS, f"entry {place} (service {short(uuid)}) is a Service URL button: a round trip "
                                 "of buttons is untested", device=device, service=uuid)
        if uuid in seen:
            return Hold(DUPLICATE, f"service {short(uuid)} is listed twice", device=device, service=uuid)
        seen.add(uuid)
    return None


def _current_copy(url: str, template: str | None) -> bool:
    """A copy URL CUCM takes back: the service's template, or that template followed by its
    parameters (as PhoneService.current reads a subscription's copy). getPhone's URL is compared
    without its edge whitespace, as the SQL gives the template (AxlClient.sql strips it); the
    entry still goes back as read."""
    if not template:
        return False
    url = url.strip()
    return url == template or url.startswith((template + "&", template + "?"))


def stale_entries(entries: Sequence[PhoneEntry], services: Mapping[str, PhoneService],
                  work: Iterable[EntryChange]) -> tuple[PhoneEntry, ...]:
    """The entries that hold the phone (3.5 step 2): their service is not among `services` (the
    services read, by uuid, with those this run wrote as read back), or their URL is neither the
    service's template nor that template followed by & or ?. CUCM may refuse such a copy sent back
    (as measured on CUCM). An entry the work rewrites or unsubscribes does not hold the phone."""
    covered = {c.uuid for c in work if c.op != SUBSCRIBE}
    found = []
    for entry in entries:
        uuid = _uuid(entry)
        if entry.button == 0 and uuid in covered:
            continue
        service = services.get(uuid)
        if service is None or not _current_copy(entry.url, service.url):
            found.append(entry)
    return tuple(found)


def stale_hold(device: str, entry: PhoneEntry, services: Mapping[str, PhoneService]) -> Hold:
    """The hold for an entry of stale_entries, its service by uuid only (its name can be a label)."""
    uuid = _uuid(entry)
    if uuid not in services:
        return Hold(STALE, f"service {short(uuid)} is not among the services read", device=device, service=uuid)
    return Hold(STALE, f"stale copy of service {short(uuid)}: Update Subscriptions on it in CUCM first",
                device=device, service=uuid)


# A control character: C0, DEL or C1. A directory's label set from the command line may hold one
# (wanted_service joins whitespace only), and CUCM would fault on it, or worse: XML cannot even
# carry most C0 characters.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def body_problem(new: Sequence[PhoneEntry], written: Collection[str] = ()) -> str | None:
    """Why this list must not be sent (3.5 step 5), or None: an empty list; an empty element or
    xsi:nil (axl.update_phone_services would refuse it too); a control character (C0, DEL, C1) in
    any entry's text, whoever wrote it; a service twice in the list; a Service URL button entry;
    and, only on the entries Cisco PDM writes (`written`: their services' uuids, new or rewritten),
    a name or ASCII name of more than SERVICE_NAME_MAX characters. Entries sent back as read are
    not measured: the subscription column's real limit is unknown. The reasons give the entry's
    place, never its names."""
    if not new:
        return "the list would be empty: an empty <services> is never sent"
    written = {normalize_uuid(u) for u in written}  # in either form, as the entries' are read
    seen: set[str] = set()
    for place, entry in enumerate(new, 1):
        uuid = _uuid(entry)
        if checked_pkid(uuid) is None:
            return f"entry {place} has no service uuid of the usual form"
        texts = (entry.service_name, entry.name, entry.url, entry.ascii, entry.label)
        if any("xsi:nil" in t for t in texts):
            return f"entry {place} holds xsi:nil"
        if not (entry.service_name.strip() and entry.name.strip() and entry.url.strip()):
            return f"entry {place} has an empty element"
        if entry.ascii and not entry.ascii.strip():
            return f"entry {place} has a blank ASCII name"
        if any(_CONTROL_RE.search(t) for t in texts):
            return f"entry {place} has a control character"
        if entry.button != 0 or entry.label:
            return f"entry {place} is a Service URL button"
        if uuid in seen:
            return f"service {short(uuid)} is in the list twice"
        seen.add(uuid)
        if uuid in written and max(len(entry.name), len(entry.ascii)) > SERVICE_NAME_MAX:
            return f"entry {place} has a name of more than {SERVICE_NAME_MAX} characters"
    return None


def body_ok(new: Sequence[PhoneEntry], written: Collection[str] = ()) -> bool:
    return body_problem(new, written) is None


def _as_listed(entry: PhoneEntry) -> tuple[str | None, str, str, int | None, str]:
    """What the after-check compares (3.5 step 8). Not telecasterServiceName: CUCM gives the
    service's own name there, whatever was sent; not the URL label: none is ever sent."""
    return entry.uuid, entry.name, entry.url, entry.button, entry.ascii


def after_problem(sent: Sequence[PhoneEntry], read: PhoneRead | None, entries: Sequence[PhoneEntry]) -> str | None:
    """How the phone as read after its write (getPhone's `entries`, the SQL `read`) differs from
    the list sent, or None (3.5 step 8). Both are compared as multisets, so an entry CUCM holds
    twice is a difference: getPhone's entries by (uuid, name, URL, button, ASCII name), the SQL
    rows by (uuid, button), and no service parameter row may be left."""
    if Counter(map(_as_listed, entries)) != Counter(map(_as_listed, sent)):
        return "getPhone gives another list than sent"
    if read is None:
        return "its SQL read gave no row"
    if read.pairs != Counter((e.uuid, e.button) for e in sent):
        return "its subscription rows are not the list sent"
    if read.parameters:
        return "it has service parameter rows"
    return None


# ----- The restart list ---------------------------------------------------------------------


@dataclass(frozen=True)
class Restart:
    """A phone the run writes: each write restarts it."""

    device: str
    model: str
    protocol: str
    downtime: int | None  # usual seconds down (DOWNTIME; None: not known for this protocol)
    changes: tuple[tuple[str, str], ...]  # (operation, number), by number
    first: bool  # the first of its model: written alone
    again: bool  # other changes will restart it again later


def usual_downtime(protocol: str | None) -> int | None:
    return DOWNTIME.get((protocol or "").upper())


def restart_list(selection: Selection) -> tuple[Restart, ...]:
    """Every phone the selection restarts, by name, with its model, protocol, usual downtime and
    why (no copy name: the command line adds those on its stdout)."""
    again = {d.upper() for d in selection.again}
    first = (selection.first or "").upper()
    return tuple(
        Restart(p.device, p.model, p.protocol, usual_downtime(p.protocol),
                tuple((op, c.number) for op, c in p.changes()), p.key == first, p.key in again)
        for p in selection.phones)


def run_minutes(restarts: Sequence[Restart]) -> str:
    """How long the phones' writes take (3.9): each phone is waited for until it is back, through
    RisPort's budget: about 2 to 3 SIP phones a minute, about 1 SCCP phone (a protocol whose
    downtime is not known counts as SCCP). The command line's list and the Start confirmation."""
    low = sum(20 if (r.protocol or "").upper() == "SIP" else 40 for r in restarts)
    high = sum(30 if (r.protocol or "").upper() == "SIP" else 60 for r in restarts)
    lo, hi = max(1, round(low / 60)), max(1, math.ceil(high / 60))
    return f"about {lo} min" if lo >= hi else f"about {lo} to {hi} min"


# ----- The engine: what it sends, and what became of it -----------------------------------------

log = logging.getLogger(__name__)

# WriteItem.op: what one write does.
ADD, UPDATE, REMOVE, PHONE_WRITE = "add", "update", "remove", "phone"

# What became of a write (3.7): ItemResult.outcome, and on_write's call once the item is settled.
DONE = "done"
FAULT = "fault"  # a SOAP fault: CUCM did not do it (as measured on CUCM)
REFUSED = "refused"  # HTTP 401 or 403: not done, and nothing more is sent
MAYBE_DONE = "maybe done"  # sent, and no answer tells whether CUCM did it: one read settles it, then the run stops
UNCHECKED = "written, not checked"  # done, and the read after it failed: the run stops
DIFFERS = "written, differs"  # done, and read back other than sent: the run stops
# A phone written and checked, then not seen back (3.5 step 9): the run stops.
NOT_BACK = "not back"  # RisPort did not show it registered again with a newer TimeStamp within RIS_WAIT_SECONDS
NOT_CONFIRMED = "not confirmed back"  # RisPort could not be read in that time
BEFORE = "before"  # on_write's call before the POST
WRITTEN_OUTCOMES = (DONE, UNCHECKED, DIFFERS, NOT_BACK, NOT_CONFIRMED)  # CUCM took the POST

# Stop.kind: why a run stopped before its end. Besides these, the outcome that stopped it
# (REFUSED, MAYBE_DONE, UNCHECKED, DIFFERS, NOT_BACK, NOT_CONFIRMED). The job brakes on all
# but ASKED and READ.
ASKED = "asked"  # should_stop() said so (a Stop, a brake, the pass's time limit), or could not tell
READ = "read failed"  # a read before a write failed (RisPort's included): nothing was sent for that item
FAULTS = "faults"  # the MAX_FAULTS-th SOAP fault of the run
STORE = "not stored"  # on_write could not store its row, or the run file could not be written
BUG = "bug"  # something not foreseen, found before anything was sent for that item
CONTRADICTS = "RisPort contradicts itself"  # not registered, while the registration cache saw it registered lately

MAX_FAULTS = 3  # the run stops at its 3rd SOAP fault (3.7)

# The pace and RisPort (3.5 steps 6, 9 and 10).
PACE_SECONDS = 15  # at least this long between two phones' POSTs; none after the last phone
RIS_JOB_PER_MINUTE = 5  # the engine's RisPort queries in any RIS_WINDOW_SECONDS (RisBudget)
RIS_WINDOW_SECONDS = 60
RIS_POLL_SECONDS = 20  # between two polls while a phone restarts
RIS_BACKOFF_SECONDS = 30  # after a poll that failed, was throttled or was incomplete
RIS_WAIT_SECONDS = 180  # how long after its POST a phone may take to be registered again
UNVERIFIED_PER_PASS = 3  # phones RisPort does not show registered (nobody sees them come back): per run or pass
# The job's "RisPort contradicts itself": the registration cache saw the phone registered this recently.
RECENT_REGISTRATION_SECONDS = 300
FAULT_WORDS_MAX = 60  # a fault's first words, as the log and the job's reasons keep them (3.13)
_QUOTES = "'\"`«»‘’‚‛“”„‹›"
# soap.post's "SOAP fault <code>: " (CucmFault), or "<code>: " (a rate fault's CucmRateLimited)
_SOAP_FAULT_PREFIX = re.compile(r"^(?:SOAP fault \S*|[\w.-]+:[\w.-]+):\s+")

# A service by its exact description, or by its pkid, with the columns of services.SERVICES_SQL
# (build_services reads them): the read before an add (3.4 step 1), and the read-back of a
# written service (3.4 step 3). A few rows at most: no paging.
_SERVICE_SQL = SERVICES_SQL.replace("{paging} ", "").replace("ORDER BY ts.pkid", "WHERE {where}\nORDER BY ts.pkid")
assert "{paging}" not in _SERVICE_SQL and "WHERE {where}" in _SERVICE_SQL

# Every subscription row of a service, on any device (phones, device profiles, Autogenerated
# Profiles), in a list or on a Service URL button: a service is updated only when it has none,
# since nothing shows which of its other fields reach the subscribed phones, or for a
# rename (renamable), when SERVICE_UNLISTED_ROWS_SQL finds none.
SERVICE_ROWS_SQL = """
SELECT COUNT(*) AS n
FROM telecastersubscribedservice tss
WHERE tss.fktelecasterservice = '{pkid}'
"""

# The rows of a service that renamable refuses, in one count (never two counts compared, which
# a change between them could match): on a device profile (an Autogenerated Profile is one too),
# bound to a Service URL button (an index of 1 or more, as build_services reads it), or on a
# device that is not found.
SERVICE_UNLISTED_ROWS_SQL = f"""
SELECT COUNT(*) AS unlisted
FROM telecastersubscribedservice tss
LEFT OUTER JOIN device d ON d.pkid = tss.fkdevice
WHERE tss.fktelecasterservice = '{{pkid}}'
AND (d.pkid IS NULL OR d.tkclass = {DEVICE_PROFILE} OR tss.urlbuttonindex >= 1)
"""


def description_query(number: str) -> str:
    """The services whose description is exactly Cisco PDM's for the number (3.4 step 1), however
    their URL reads. The number is checked first (+ and 4 to 15 digits, as the planner gives
    them): nothing else goes into SQL text."""
    if not (number.startswith("+") and LINE_DIGITS_RE.fullmatch(number[1:])):
        raise ValueError("not a line number as the planner gives it: never put in SQL text")
    return _SERVICE_SQL.replace("{where}", f"ts.description = '{service_description(number)}'")


def service_query(uuid: str) -> str:
    """One service by its pkid: the read-back after its write."""
    (checked,) = _checked_pkids([uuid])
    return _SERVICE_SQL.replace("{where}", f"ts.pkid = '{checked}'")


def service_rows_query(uuid: str) -> str:
    (checked,) = _checked_pkids([uuid])
    return SERVICE_ROWS_SQL.replace("{pkid}", checked)


def parse_services(rows: Sequence[Mapping[str, str | None]]) -> tuple[PhoneService, ...]:
    """The rows of description_query or service_query, by uuid, as the services job reads them. A
    row without a pkid of the usual form, or one twice, fails the read: a service that is there
    is never counted as none."""
    found = build_services(rows, [], now=0).by_uuid
    if len(found) != len(rows):
        raise soap.CucmError("the read gave a service without a pkid of the usual form, or one twice")
    return tuple(found[uuid] for uuid in sorted(found))


def parse_service_rows(rows: Sequence[Mapping[str, str | None]]) -> int:
    if len(rows) != 1:
        raise soap.CucmError("the count of a service's subscription rows gave no row, or several")
    return _count(rows[0], "n", "the count of a service's subscription rows")


def service_unlisted_rows_query(uuid: str) -> str:
    (checked,) = _checked_pkids([uuid])
    return SERVICE_UNLISTED_ROWS_SQL.replace("{pkid}", checked)


def parse_service_unlisted_rows(rows: Sequence[Mapping[str, str | None]]) -> int:
    if len(rows) != 1:
        raise soap.CucmError("the count of a service's rows outside phone lists gave no row, or several")
    return _count(rows[0], "unlisted", "the count of a service's rows outside phone lists")


def service_differences(service: PhoneService, wanted: WantedService) -> tuple[str, ...]:
    """What a service read back has other than its number wants, in the planner's words: the
    planner's own comparison (name, ASCII name, URL with the secure URL, description, enabled,
    Service Type, Service Category; never the priority, which AXL cannot write), on purpose, so
    that a write the read-back accepts is not planned again; and Enterprise Subscription, which
    Cisco PDM never sets."""
    found = lineservices._differences(service, wanted)
    return (*found, "Enterprise Subscription") if service.enterprise else found


def cut(text: object) -> str:
    """A fault's or an error's first words, as reasons, the log and the page may hold them (3.13):
    without soap.post's "SOAP fault <code>: " or "<code>: ", cut before the first quote character (CUCM may
    quote a value that was sent, such as a copy name) and at FAULT_WORDS_MAX characters. The whole
    text goes to the command line's stdout and the run file only (ItemResult.detail)."""
    words = _SOAP_FAULT_PREFIX.sub("", " ".join(str(text).split()))
    quote = next((i for i, c in enumerate(words) if c in _QUOTES), len(words))
    return words[:quote][:FAULT_WORDS_MAX].rstrip(" :;,.-(")


def _error(exc: BaseException) -> str:
    """An error in a few words (cut): its type first when it is not one of soap's."""
    words = cut(exc)
    if isinstance(exc, soap.CucmError):
        return words or type(exc).__name__
    return f"{type(exc).__name__}: {words}" if words else type(exc).__name__


def _refusal(exc: BaseException) -> str:
    if isinstance(exc, soap.CucmForbidden):
        return "CUCM refused Cisco PDM: the API user lacks a role (HTTP 403)"
    return "CUCM refused Cisco PDM's password (HTTP 401)"


def _sendable(*values: str) -> None:
    """ValueError for a value that would send an empty element, xsi:nil or a control character
    (C0, DEL, C1; body_problem refuses them in a phone's list too): never sent to CUCM. A label
    set from the command line may hold one (wanted_service joins whitespace only). The message
    names no value."""
    if any(not value.strip() or "xsi:nil" in value or _CONTROL_RE.search(value) for value in values):
        raise ValueError("a write with an empty value, xsi:nil or a control character is never sent")


@dataclass(frozen=True)
class RisSeen:
    """What RisPort showed of a phone just before its write (3.5 step 6). A phone absent from a
    complete answer counts as not registered."""

    registered: bool
    timestamp: int | None = None  # RisPort's TimeStamp (None: absent from the answer)
    status: str | None = None  # Registered, UnRegistered, ... (None: absent)

    @classmethod
    def of(cls, found: risport.Registration | None) -> RisSeen:
        return cls(False) if found is None else cls(found.registered, found.timestamp, found.status)


@dataclass(frozen=True)
class WriteItem:
    """One write of a run, as on_write, the log and the results name it: the operation, and the
    number, device and service it concerns, never a name.

    A phone's write also carries what RisPort showed of it just before (`seen`, set once it was
    read; not compared): the job's in-flight record keeps it, so that a write cut by a restart of
    Cisco PDM is settled by waiting for a TimeStamp newer than that one (3.18)."""

    op: str  # ADD, UPDATE, REMOVE, PHONE_WRITE
    number: str | None = None
    device: str | None = None
    service: str | None = None  # the service's uuid (an add's once CUCM returned it, or once it was found)
    seen: RisSeen | None = field(default=None, compare=False)

    @property
    def subject(self) -> str:
        """"SEP00AA00000002", "+33199001899 service 803576ce": devices, numbers, 8-character uuids."""
        found = [part for part in (self.device, self.number) if part]
        if self.service:
            found.append(f"service {short(self.service)}")
        return " ".join(found)


@dataclass(frozen=True)
class ItemResult:
    """What became of one write."""

    item: WriteItem
    outcome: str  # DONE, FAULT, REFUSED, MAYBE_DONE, UNCHECKED, DIFFERS, NOT_BACK, NOT_CONFIRMED
    # Why, with a maybe-done write's verdict: numbers, devices, 8-character uuids and an error's first
    # words (cut) only, so that the job may store, show and log it.
    reason: str = ""
    detail: str = ""  # the error's whole text: the command line's stdout and the run file only
    seconds: float | None = None  # the POST's own time
    before: PhoneService | None = None  # a service write: the service as the plan read it (None: an add)
    after: PhoneService | None = None  # and as read back after it (None: not read, or not found)
    # A phone write: its list as read just before the POST, as sent, and as read after it (None:
    # not read). They hold copy names and labels: the command line's stdout and the run file only.
    phone_before: tuple[PhoneEntry, ...] | None = None
    phone_sent: tuple[PhoneEntry, ...] | None = None
    phone_after: tuple[PhoneEntry, ...] | None = None
    # A phone write: seconds from its POST until RisPort showed it registered again with a newer
    # TimeStamp (None: not waited for, since it was not registered before, or not seen back).
    back: float | None = None


@dataclass(frozen=True)
class Stop:
    """Why a run stopped before its end: nothing more was sent after it."""

    kind: str  # ASKED, READ, FAULTS, STORE, BUG, or the outcome that stopped it (REFUSED, MAYBE_DONE, ...)
    reason: str  # numbers, devices, 8-character uuids and an error's first words only


@dataclass
class ServiceWork:
    """What the phones' writes take from the service writes (3.4 step 4): each number whose
    service is as wanted, with the copy its entries must hold; and each number whose service is
    not, with why (its phones are skipped: ready_phones)."""

    copies: dict[str, Copy] = field(default_factory=dict)  # number -> its copy (copy_for, the template read back)
    written: dict[str, PhoneService] = field(default_factory=dict)  # uuid -> a service this run wrote, read back
    blocked: dict[str, str] = field(default_factory=dict)  # number -> why its service is not as wanted

    def services_read(self, services: PhoneServices) -> dict[str, PhoneService]:
        """The services read, by uuid, with those this run wrote as read back: what stale_entries takes."""
        return {**services.by_uuid, **self.written}


def ready_phones(selection: Selection, work: ServiceWork) -> tuple[tuple[PhoneWork, ...], tuple[Hold, ...]]:
    """The selection's phones that may be written now, and a hold for each other one (3.4 step 4).
    Only the numbers whose service is as wanted take part: added and read back, updated and read
    back, or with no change. A phone with a change of any other number (a subscription, a rewrite
    or an unsubscription of it) is skipped whole, so that it later gets all its changes in one write,
    one restart; the next run or pass plans it again."""
    ready: list[PhoneWork] = []
    held: list[Hold] = []
    for phone in selection.phones:
        why = None
        for op, change in phone.changes():
            if change.number in work.blocked:
                why = (change.number, work.blocked[change.number])
            elif op != UNSUBSCRIBE and change.number not in work.copies:
                why = (change.number, "its service write was not reached in this run")
            if why is not None:
                break
        if why is None:
            ready.append(phone)
        else:
            held.append(Hold(SERVICE_WAITS, f"its service for {why[0]} is not as wanted ({why[1]}): skipped, planned "
                                            "again by the next run or pass", device=phone.device, number=why[0]))
    return tuple(ready), tuple(held)


@dataclass(frozen=True)
class PlanRead:
    """What the run's plan and selection were made from, and the settings they were made with:
    what each phone's own reads are checked against just before its write (3.5 steps 1 and 3).
    `holds` also gives the column the phone reads join the parameter rows by."""

    carriers: Carriers
    services: PhoneServices
    holds: HoldRead
    phone_base_url: str  # web.phone_base_url: which services are Cisco PDM's own (lineservices.is_own)
    region: str  # general.default_region: how the plan's read derived the numbers from the lines
    device_prefixes: Sequence[str] = ("SEP",)
    excluded: Collection[str] = ()  # phones.line_services_excluded: never written

    @cached_property
    def own(self) -> frozenset[str]:
        """The uuids of Cisco PDM's own line services, as the plan tells them."""
        return frozenset(s.uuid for number, found in self.services.by_number.items() for s in found
                         if lineservices.is_own(s, number, self.phone_base_url))

    @cached_property
    def _own_rows(self) -> Mapping[str, Counter[str]]:
        found: dict[str, Counter[str]] = defaultdict(Counter)
        for uuid in self.own:
            for sub in self.services.subscriptions_of(uuid):
                if sub.button == 0 and sub.device_pkid:
                    found[sub.device_pkid][uuid] += 1
        return found

    def own_listed(self, pkid: str) -> Counter[str]:
        """The device's list rows of Cisco PDM's own line services as the plan's read saw them,
        a multiset of service uuids."""
        return Counter(self._own_rows.get(pkid, {}))


@dataclass(frozen=True)
class PreparedPhone:
    """A phone that passed 3.5 steps 1 to 5: its reads, the changes, and the list to send. The
    reads just before its POST must equal these exactly (3.5 step 7)."""

    work: PhoneWork
    item: WriteItem
    read: PhoneRead  # its SQL read
    entries: tuple[PhoneEntry, ...]  # getPhone's list: the before list
    changes: tuple[EntryChange, ...]
    new: tuple[PhoneEntry, ...]  # the list to send
    summary: str = ""  # the reason of its result once done, when not `counts` (a restore's: Run.restore)

    @property
    def counts(self) -> str:
        """"+1 -0 ~1 for +33140000101, +33140000555": the log's counts (3.13), numbers only."""
        ops = Counter(c.op for c in self.changes)
        return f"+{ops[SUBSCRIBE]} -{ops[UNSUBSCRIBE]} ~{ops[REWRITE]} for {', '.join(self.work.numbers)}"


def changed_hold(device: str, what: str) -> Hold:
    """A phone skipped because CUCM's answers differ, or differ from the plan's read (3.5 steps 3
    and 7): nothing is sent, and the next run or pass plans it again from fresh reads."""
    return Hold(CHANGED, f"CUCM changed since the read ({what}): skipped, planned again by the next run or pass",
                device=device)


def phone_holds(phone: PhoneWork, found: PhoneRead, entries: Sequence[PhoneEntry],
                changes: Sequence[EntryChange], work: ServiceWork, read: PlanRead) -> tuple[Hold, ...]:
    """Why getPhone's list holds the phone, or skips it, before its new list is built (3.5 steps 2
    and 3); () when it may go on. Pure.

    - An unusable entry, a Service URL button entry, a service listed twice (entry_hold).
    - A stale entry the work does not rewrite or remove, one hold each (stale_entries): its
      service is not among the services read (with those this run wrote, as read back), or its
      copy URL is not that service's template.
    - The cross-checks, any of which skips the phone ("CUCM changed since the read"): getPhone's
      entries as a multiset of (uuid, button) must be the SQL rows; its entries of Cisco PDM's own
      line services in the list, as a multiset of uuids, what the plan's read saw for this device
      (a service this run added counts as own, with no row in the plan's read); and the numbers
      its lines give (phone_numbers) those the plan's read gave it (carried_numbers), so a line
      moved or a mask changed meanwhile never leads to a write on stale data."""
    hold = entry_hold(phone.device, entries)
    if hold is not None:
        return (hold,)
    services = work.services_read(read.services)
    stale = stale_entries(entries, services, changes)
    if stale:
        return tuple(dict.fromkeys(stale_hold(phone.device, e, services) for e in stale))
    if Counter((e.uuid, e.button) for e in entries) != found.pairs:
        return (changed_hold(phone.device, "getPhone's list is not its subscription rows"),)
    own = read.own | set(work.written)
    if Counter(e.uuid for e in entries if e.button == 0 and e.uuid in own) != read.own_listed(phone.pkid):
        return (changed_hold(phone.device,
                             "its entries of Cisco PDM's directory services are not those the plan read"),)
    if phone_numbers(found.lines, read.region) != carried_numbers(read.carriers, phone.device):
        return (changed_hold(phone.device, "its lines give other numbers than the plan read"),)
    return ()


# ----- RisPort's budget ----------------------------------------------------------------------


class RisBudget:
    """Every RisPort query of the engine waits here for a slot: at most `per_minute` in any
    RIS_WINDOW_SECONDS (3.5 step 9).

    RisPort allows about 15 queries a minute for the whole cluster, shared with RTMT and any other
    application. The service's RegistrationCache makes 1 bulk query a minute and at most 6
    re-queries; with the engine's 5 (each phone's read before its write, and the polls while it
    restarts), Cisco PDM makes 12 at most and leaves 3 to the others. The job keeps one budget
    for all its passes, since a pass can start at once after another; a command-line run, with
    the job stopped, has its own. `pause(seconds)` waits that long (the tests' fake clock)."""

    def __init__(self, per_minute: int = RIS_JOB_PER_MINUTE, *, clock: Callable[[], float] = time.monotonic,
                 pause: Callable[[float], Awaitable[object]] = asyncio.sleep) -> None:
        if per_minute < 1:
            raise ValueError("a RisPort budget allows 1 query a minute at least")
        self.per_minute = per_minute
        self._clock = clock
        self._pause = pause
        self.sent: deque[float] = deque()  # the times of the queries in the last RIS_WINDOW_SECONDS

    def free_at(self) -> float:
        """When the next query may go: now, while fewer than per_minute went in the last window."""
        now = self._clock()
        while self.sent and self.sent[0] <= now - RIS_WINDOW_SECONDS:
            self.sent.popleft()
        return now if len(self.sent) < self.per_minute else self.sent[0] + RIS_WINDOW_SECONDS

    async def take(self, deadline: float | None = None) -> bool:
        """Wait for a slot and take it: the caller then makes one query. False, without waiting,
        when the slot would come after `deadline` (the end of a phone's wait)."""
        while True:
            at, now = self.free_at(), self._clock()
            if at <= now:
                self.sent.append(now)
                return True
            if deadline is not None and at > deadline:
                return False
            await _called(self._pause, at - now)


# ----- The run file (3.10) -------------------------------------------------------------------

RUNS_FOLDER = "line-services-runs"  # beside the database
# The file lock (filelock.py) of the writers of line services, beside the database: the job holds it
# for each pass, `directory-sync apply` and `restore` for their whole run, and Start probes it (3.11).
LOCK_FILE = "line-services.lock"
RUN_FILE_FORMAT = 1
RESTORED_FROM = "restored_from"  # a restore's run file: the run file whose list it put back
# A write's record in the run file before it is settled (ItemResult.outcome then).
IN_FLIGHT = "in flight"  # recorded and flushed before the POST: the POST may have gone
WAITING = "written and checked: waiting for RisPort"  # a phone's after list is in (3.5 step 8)
NOT_SENT = "not sent"  # recorded, then nothing was sent after all
_DIGEST_RE = re.compile(r"[0-9a-f]{12}")


def runs_folder(database: str | os.PathLike[str]) -> Path:
    """Where the run files live: a folder beside the database, owned by cisco-pdm as it is."""
    return Path(database).parent / RUNS_FOLDER


def lock_path(database: str | os.PathLike[str]) -> Path:
    """The writers' file lock (LOCK_FILE), beside the database."""
    return Path(database).parent / LOCK_FILE


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entries(entries: Sequence[PhoneEntry] | None) -> list[dict[str, Any]] | None:
    """A phone's list as the run file holds it: every field updatePhone takes back, full uuids."""
    return None if entries is None else [asdict(e) for e in entries]


def entries_from(records: Iterable[Mapping[str, Any]]) -> tuple[PhoneEntry, ...]:
    """A list of a run file's phone record (its before, sent or after list) as PhoneEntry again:
    what `directory-sync restore` sends back, and what settling a write after a restart compares."""
    return tuple(PhoneEntry(r["uuid"], r["service_name"], r["name"], r["url"], r["button"], r.get("label", ""),
                            r.get("ascii", "")) for r in records)


def _service_fields(service: PhoneService | None) -> dict[str, Any] | None:
    return None if service is None else asdict(service)


def read_run_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    """A run file as written: one JSON document (RunFile)."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _fsync_folder(folder: Path) -> None:
    """The folder's entry for a file just renamed into it, on disk (POSIX; Windows has no such
    call, and the tests only run there)."""
    if os.name == "nt":
        return
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class RunFile:
    """The record of one command-line run or one job pass that writes (3.10): one JSON file in
    runs_folder(), named "<UTC time>-<digest>.json" (a command-line run) or "<UTC time>-job.json"
    (a pass), with mode 0600 like the database. It holds directory labels and copy names, so it
    never goes to the log or the page. It is written only once the run sends its first write, so a
    pass that writes nothing leaves none.

    What it holds: the actor, the scope and the digest; then each write in its order ("writes"):
    its operation, number, device and service; a service write's fields sent, and the service
    before (as the plan read it) and after (as read back); a phone's pkid, model, protocol,
    numbers and changes, what RisPort showed before, and its full lists before, sent and after
    (every field updatePhone takes back: full uuid, service name, name, URL, button, label, ASCII
    name); then the outcome, the reason, the error's whole text and, for a phone, the seconds until
    it was back. A write is recorded IN_FLIGHT, with its before and sent lists, before its POST. A
    restore's file also names the run file whose list it put back (RESTORED_FROM), and can itself
    be restored from: its before list is the phone as that restore found it.

    Why it is written this way: a crash at any moment must leave a file that reads. Each change
    writes the whole document to a temporary file, flushes it to disk (fsync), and renames it over
    the run file (os.replace, atomic): the file on disk is always a whole document, the previous
    one or the new one. A write whose record could not be flushed is never sent (Run)."""

    def __init__(self, folder: str | os.PathLike[str], *, actor: str, digest: str | None = None,
                 numbers: Iterable[str] = (), devices: Iterable[str] = (), restored_from: str | None = None,
                 now: Callable[[], datetime] = _utc_now) -> None:
        if digest is not None and not _DIGEST_RE.fullmatch(digest):
            raise ValueError("a run file's digest is 12 hex characters")
        self._now = now
        started = now()
        self.folder = Path(folder)
        # Final once `written`: the first save takes the next free name if another run has this one.
        # So on_write(item, BEFORE), which comes after the record, may give the job's in-flight record this path.
        self.path = self.folder / f"{started.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}-{digest or 'job'}.json"
        self.written = False  # whether the file exists: once the first write was recorded
        self.doc: dict[str, Any] = {
            "format": RUN_FILE_FORMAT, "actor": actor, "started": _iso(started), "digest": digest,
            "scope": {"numbers": list(numbers), "devices": list(devices)}, "ended": None, "stopped": None,
            "writes": [],
        }
        if restored_from is not None:
            self.doc[RESTORED_FROM] = restored_from

    def begin(self, record: Mapping[str, Any]) -> int:
        """A write's record, flushed to disk before its POST; gives its place, for update(). One
        that could not be flushed raises, and is not kept."""
        writes = self.doc["writes"]
        writes.append({"at": _iso(self._now()), **record})
        try:
            self._save()
        except BaseException:
            writes.pop()
            raise
        return len(writes) - 1

    def update(self, index: int, fields: Mapping[str, Any]) -> None:
        self.doc["writes"][index].update(fields)
        self._save()

    def finish(self, fields: Mapping[str, Any]) -> None:
        """The end of the run: when, and whether it stopped and why (no name in it)."""
        self.doc.update(fields, ended=_iso(self._now()))
        self._save()

    def _save(self) -> None:
        if not self.written:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path = self._free(self.path)
        data = (json.dumps(self.doc, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.unlink(missing_ok=True)  # one left by a crash: made again with this run's mode
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, self.path)
        # The file is there from now on, even if the folder's fsync below fails: the next save then
        # rewrites it under the same name (never a second file), and the run's end completes it.
        self.written = True
        _fsync_folder(self.folder)

    @staticmethod
    def _free(path: Path) -> Path:
        """The name, or the first free one after it: another run's file is never written over
        (two passes may start within one second)."""
        found, n = path, 1
        while found.exists():
            n += 1
            found = path.with_name(f"{path.stem}-{n}{path.suffix}")
        return found


def _service_record(item: WriteItem, sent: Mapping[str, str], before: PhoneService | None) -> dict[str, Any]:
    return {"op": item.op, "number": item.number, "service": item.service, "outcome": IN_FLIGHT,
            "sent": dict(sent), "before": _service_fields(before), "after": None}


def _phone_record(prepared: PreparedPhone) -> dict[str, Any]:
    phone, seen = prepared.work, prepared.item.seen
    return {"op": PHONE_WRITE, "device": phone.device, "pkid": phone.pkid, "model": phone.model,
            "protocol": phone.protocol, "numbers": list(phone.numbers),
            "changes": [{"op": c.op, "service": c.uuid} for c in prepared.changes],
            "ris_before": None if seen is None else asdict(seen), "outcome": IN_FLIGHT,
            "before": _entries(prepared.entries), "sent": _entries(prepared.new), "after": None}


def _result_record(result: ItemResult) -> dict[str, Any]:
    record: dict[str, Any] = {"outcome": result.outcome, "reason": result.reason, "detail": result.detail,
                              "seconds": result.seconds, "service": result.item.service}
    if result.item.op == PHONE_WRITE:
        record.update(after=_entries(result.phone_after), back=result.back)
    else:
        record["after"] = _service_fields(result.after)
    return record


# ----- Restore: one phone's list put back from a run file (3.10) ---------------------------------

AFTER, SENT = "after", "sent"  # the list of a write that restore expects CUCM to have now
# A write's outcomes in a run file that tell CUCM did not take it (3.7: a SOAP fault, a refusal, a
# write recorded and then not sent): it left the phone as it was, so restore has nothing to undo.
NOT_TAKEN = (FAULT, REFUSED, NOT_SENT)
# A run file's entry, field by field, as entries_from takes it and asdict(PhoneEntry) wrote it.
_ENTRY_FIELDS = (("uuid", str), ("service_name", str), ("name", str), ("url", str), ("button", int),
                 ("label", str), ("ascii", str))


class RestoreError(ValueError):
    """A run file that cannot give a phone's list back (restore_target): `directory-sync restore`
    refuses, with nothing read from CUCM and nothing sent. The message names devices, counts and
    the run file's own fields only."""


@dataclass(frozen=True)
class RestoreTarget:
    """One phone's write in a run file, as `directory-sync restore` puts it back (3.10).

    Its list before that write goes back as one updatePhone, and only while CUCM has the phone as
    that write left it (`left`): the run file's after list; or, when it has none, its sent list (a
    crash cut the run once the write was recorded, or the read after the write failed: the POST
    may have gone). A write CUCM did not take (NOT_TAKEN) left the phone as it was, so it gives
    no target: a phone found with its sent list then has it from a later write. A phone CUCM has
    as before needs nothing, and one it has otherwise changed since that write (by hand, Self
    Care, a later run) is not written: restore_holds."""

    run_file: Path
    device: str  # as the run file spells it
    pkid: str
    model: str
    protocol: str
    outcome: str  # the write's outcome in the run file (IN_FLIGHT: a crash cut the run there)
    at: str  # when the write was recorded (UTC, as the run file has it)
    before: tuple[PhoneEntry, ...]  # what is sent back: never empty
    left: tuple[PhoneEntry, ...]  # what CUCM must have now
    left_kind: str  # AFTER or SENT
    added: tuple[tuple[str, str], ...] = ()  # the services that run added: (uuid, number)

    def added_taken_off(self) -> tuple[tuple[str, str], ...]:
        """The services that run added whose entry the restore takes off the phone, (uuid,
        number): restore puts phones back only, and leaves those services as they are (3.10)."""
        added, kept = dict(self.added), {e.uuid for e in self.before}
        return tuple(sorted({(e.uuid, added[e.uuid]) for e in self.left if e.uuid in added and e.uuid not in kept}))


def _run_file_list(write: Mapping[str, Any], what: str, device: str) -> tuple[PhoneEntry, ...] | None:
    """A write's before, sent or after list in a run file, every field checked (None: not
    there). A hand-edited or damaged file fails here, before anything is read or sent."""
    records = write.get(what)
    if records is None:
        return None
    if not isinstance(records, list) or not all(isinstance(r, Mapping) for r in records):
        raise RestoreError(f"the run file's {what} list of {device} is not a list of entries")
    for place, r in enumerate(records, 1):
        for key, kind in _ENTRY_FIELDS:
            value = r.get(key)
            if (not isinstance(value, kind) or isinstance(value, bool)
                    or (key == "uuid" and checked_pkid(value) != value)):
                raise RestoreError(f"entry {place} of the run file's {what} list of {device} has no {key} of the "
                                   "usual form")
    return entries_from(records)


def restore_target(doc: object, device: str, path: str | os.PathLike[str]) -> RestoreTarget:
    """`device`'s phone write in a run file (`doc`, as read_run_file gives it), as restore puts it
    back. RestoreError when the file is not a run file of this format, holds no write of that
    device or more than one (a run writes a phone once), records a write CUCM did not take
    (NOT_TAKEN: nothing to undo; a phone that has its sent list now got it from a later write,
    which restore must not undo from this file), or lacks what restore needs: the device's pkid,
    model and protocol, its before list, not empty (an empty <services> is never sent), and its
    after or its sent list. The services that run added (an add with its uuid, whatever its
    outcome) come along, for restore's note on them."""
    writes = doc.get("writes") if isinstance(doc, Mapping) else None
    if not isinstance(writes, list) or doc.get("format") != RUN_FILE_FORMAT:
        raise RestoreError(f"not a run file of the directory sync of format {RUN_FILE_FORMAT}")
    key = device.upper()
    found = [w for w in writes if isinstance(w, Mapping) and w.get("op") == PHONE_WRITE
             and str(w.get("device") or "").upper() == key]
    if not found:
        raise RestoreError(f"the run file has no write of {device}")
    if len(found) > 1:
        raise RestoreError(f"the run file has {len(found)} writes of {device}, not one (a run writes a phone once)")
    (write,) = found
    name, pkid, model, protocol = (write.get(k) for k in ("device", "pkid", "model", "protocol"))
    if not all(isinstance(v, str) and v.strip() for v in (name, pkid, model, protocol)) or checked_pkid(pkid) != pkid:
        raise RestoreError(f"the run file's write of {device} has no pkid, model or protocol of the usual form")
    outcome = str(write.get("outcome") or "?")
    if outcome in NOT_TAKEN:
        raise RestoreError(f"the run file's write of {name} was not taken by CUCM ({outcome}): it left the phone as it "
                           "was, so there is nothing to put back (if a later write changed it, restore from that "
                           "write's run file)")
    before = _run_file_list(write, "before", name)
    if before is None:
        raise RestoreError(f"the run file's write of {name} has no before list")
    if not before:
        raise RestoreError(f"{name} listed nothing before that write, and an empty <services> is never sent: "
                           "unsubscribe it by hand in CUCM Administration (the phone, Subscribe/Unsubscribe Services)")
    after, sent = _run_file_list(write, AFTER, name), _run_file_list(write, SENT, name)
    if after is None and sent is None:
        raise RestoreError(f"the run file's write of {name} has neither an after nor a sent list")
    added = sorted({(w["service"], str(w.get("number") or "?")) for w in writes
                    if isinstance(w, Mapping) and w.get("op") == ADD and isinstance(w.get("service"), str)
                    and checked_pkid(w["service"]) == w["service"]})
    return RestoreTarget(Path(path), name, pkid, model, protocol, outcome,
                         str(write.get("at") or "?"), before, after if after is not None else sent,
                         AFTER if after is not None else SENT, tuple(added))


def restore_digest(target: RestoreTarget) -> str:
    """12 hex characters of SHA-256 over what restore sends (3.10): the device, its pkid, and the
    list sent back, entry by entry with every field, in order. --confirm takes it, so a run file
    whose list for the device is not the one shown sends nothing. Like apply's, it approves what
    is sent, not CUCM's state: the write checks that again just before its POST."""
    payload = json.dumps(["restore", target.device.upper(), target.pkid, [asdict(e) for e in target.before]],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def restore_device_hold(target: RestoreTarget, found: PhoneRead | None, device_prefixes: Sequence[str],
                        excluded: Collection[str] = ()) -> Hold | None:
    """Why the phone may not get its list back, from its SQL read by the run file's pkid (3.5 step
    1), or None: device_hold, as before any write (left out on System > Phone Settings, gone,
    renamed, not a desk phone, an Extension Mobility login, service parameter rows, Service URL
    buttons), and a model or protocol other than the run file's."""
    hold = device_hold(found, target.device, device_prefixes, excluded)
    if hold is None and found is not None and (found.model, found.protocol) != (target.model, target.protocol):
        hold = Hold(CHANGED, "its model or protocol is not the one the run file gives: nothing sent",
                    device=target.device)
    return hold


def restore_holds(target: RestoreTarget, found: PhoneRead, entries: Sequence[PhoneEntry],
                  services: Mapping[str, PhoneService]) -> tuple[Hold, ...]:
    """Why getPhone's list (`entries`) and the SQL read (`found`) keep the phone from getting its
    list back now, or () (3.10). Pure. Lists compare as the after-check compares them
    (after_problem: getPhone's entries and the SQL rows as multisets, no parameter row).

    - Already as before: nothing to send (AS_WANTED).
    - Not as that write left it (`left`): CUCM changed since, and a write would undo that change
      too (CHANGED).
    - An entry to send back whose service is not among `services` (the services its entries name,
      read just now: one removed since cannot come back) or whose copy URL is not that service's
      template: CUCM may refuse it (STALE, stale_entries).
    - body_problem, with no name measured: every entry goes back as it was read (BODY)."""
    device = target.device
    if after_problem(target.before, found, entries) is None:
        return (Hold(AS_WANTED, "its list is already the one before that write: nothing sent", device=device),)
    if after_problem(target.left, found, entries) is not None:
        return (Hold(CHANGED, f"CUCM changed since that write: its list is neither the run file's {target.left_kind} "
                              "list nor its before list: nothing sent", device=device),)
    stale = stale_entries(target.before, services, ())
    if stale:
        return tuple(dict.fromkeys(stale_hold(device, e, services) for e in stale))
    problem = body_problem(target.before)
    if problem is not None:
        return (Hold(BODY, f"its list before that write is not sent: {problem}", device=device),)
    return ()


def list_counts(current: Sequence[PhoneEntry], new: Sequence[PhoneEntry]) -> str:
    """"+1 -1 ~1": the services a new list adds to the current one, takes off, and gives other
    names or URLs, by service uuid (the log's counts, 3.13)."""
    now, then = {e.uuid: e for e in current}, {e.uuid: e for e in new}
    plus = sum(1 for u in then if u not in now)
    minus = sum(1 for u in now if u not in then)
    tilde = sum(1 for u in then if u in now and _as_listed(then[u]) != _as_listed(now[u]))
    return f"+{plus} -{minus} ~{tilde}"


async def services_of(axl: AxlClient, entries: Iterable[PhoneEntry], *, sleep: bool = True) -> dict[str, PhoneService]:
    """The services a list's entries name, by uuid, read by pkid now (service_query, one request
    each): those CUCM still has. Any error raises."""
    found: dict[str, PhoneService] = {}
    for uuid in sorted({_uuid(e) for e in entries}):
        for service in parse_services(await axl.sql(service_query(uuid), sleep=sleep)):
            found[service.uuid] = service
    return found


# ----- What a run did ------------------------------------------------------------------------


@dataclass(frozen=True)
class Report:
    """What one run or pass did, for the command line's report and exit code and the job's
    summary (3.7, 3.14). Results and holds name numbers, devices and 8-character uuids only;
    the results' lists and whole error texts are for the command line's stdout only."""

    results: tuple[ItemResult, ...]  # each write sent, settled, in order
    held: tuple[Hold, ...]  # the selection's holds, then those the run made at write time
    stopped: Stop | None  # why the run stopped before its end; nothing was sent after it
    left: int  # writes left for the next run or pass: the selection's (its cap), and those not reached
    run_file: Path | None  # None: nothing was written, so no run file
    seconds: float

    def count(self, op: str, *outcomes: str) -> int:
        outcomes = outcomes or (DONE,)
        return sum(1 for r in self.results if r.item.op == op and r.outcome in outcomes)

    @property
    def exit_code(self) -> int:
        """0: everything selected done and checked; 1: something held, refused by a fault, or
        left for the next run; 2: the run stopped (3.14)."""
        if self.stopped is not None:
            return 2
        if self.held or self.left or any(r.outcome != DONE for r in self.results):
            return 1
        return 0

    def line(self) -> str:
        """One summary line for the log (3.13): counts, seconds and the run file's name only."""
        not_done = sum(1 for r in self.results if r.outcome in (FAULT, REFUSED))
        maybe = sum(1 for r in self.results if r.outcome == MAYBE_DONE)
        text = (f"services +{self.count(ADD)} ~{self.count(UPDATE)} -{self.count(REMOVE)}; "
                f"{self.count(PHONE_WRITE, *WRITTEN_OUTCOMES)} phones written; {len(self.held)} held; "
                f"{not_done} not done; {maybe} maybe done; {self.left} left; {self.seconds:.0f} s")
        if self.stopped is not None:
            text += f"; stopped ({self.stopped.kind})"
        return text + (f"; run file {self.run_file.name}" if self.run_file is not None else "")


def _item_key(item: WriteItem) -> tuple[str, str]:
    """What a write is selected by: a phone by its device, a removal by its service, an add or an
    update by its number (Report.left)."""
    if item.op == PHONE_WRITE:
        return "device", (item.device or "").upper()
    if item.op == REMOVE:
        return "service", item.service or ""
    return "number", item.number or ""


def _hold_key(hold: Hold) -> tuple[str, str]:
    if hold.device:
        return "device", hold.device.upper()
    if hold.number:
        return "number", hold.number
    return "service", hold.service or ""


def _never() -> bool:
    return False


async def _called(hook: Callable[..., object], *args: object) -> object:
    """hook(*args), awaited when it gives an awaitable: the hooks may be plain or async."""
    answer = hook(*args)
    if inspect.isawaitable(answer):
        answer = await answer
    return answer


@dataclass(eq=False)
class Run:
    """One command-line run or one job pass of the engine: what it is given, and what it found.

    - write_lock: held for each write with the reads around it: State.cucm_write_lock in the job,
      so an admin's Publish waits for one write at most; a lock of its own on the command line.
      A phone takes it twice (3.5): for its reads and checks, then for its reads again, its POST
      and its after-check. What comes between (the RisPort read) waits outside it.
    - should_stop(): asked before each item, again under the write lock before the item's reads
      (a phone at each of its two holds of the lock), and once more right before its POST, after
      the reads under the lock (3.5 step 7): a Stop that comes while an item waits for the lock,
      or while it is read under it, sends nothing for it. It may return an awaitable (the job
      reads its state in the database), and one that fails counts as "stop": the run fails
      closed.
    - on_write(item, BEFORE) before each POST, and on_write(item, outcome) once the item is
      settled: the write log's row (the job and the command line) and the job's in-flight record.
      A write refused by the client before anything was sent settles as NOT_SENT. A failing call
      stops the run (STORE); a failing BEFORE call sends nothing.
    - report(result): each settled write (the command line prints it with its names).
    - sleep: whether a read under the write lock may sleep off a throttle (AxlClient._call). The
      job passes False (3.5): a throttled read before a write then stops the run with nothing sent
      for that item, and one after a write leaves it "written, not checked". The command line may
      pass True: nobody waits behind its lock. Every read under the write lock takes it, a
      phone's SQL and getPhone included.
    - ris: the RisClient (anything with its select()) that tells whether a phone came back after
      its write (3.5 steps 6 and 9). A run without one writes no phone (BUG).
    - clock and pause(seconds): the time (monotonic) and the sleep of the RisPort waits and the
      budget's; pause must wait the whole time. pace(seconds): the sleep of the pace between two
      phones (PACE_SECONDS), which may end early: the job's ends at once on a Stop, and nothing
      more is then sent (one that ends early with no Stop is waited out with pause); None: pause.
      The tests pass a fake clock: nothing really sleeps.
    - budget: the RisBudget every RisPort query waits for (the job keeps one for all its passes);
      None: one of the run's own.
    - registered_lately(device): the job's registration cache (RECENT_REGISTRATION_SECONDS): a
      phone that RisPort shows not registered while the cache saw it registered lately stops the
      run (CONTRADICTS: the job brakes). None on the command line, which has no cache.
    - unverified_max: how many phones RisPort did not show registered the run writes at most
      (nobody can see them come back, 3.5 step 6); a further one is held for this run or pass.
    - run_file: the RunFile every write is recorded in before its POST (3.10); None: no run file.

    Every write is one attempt (resend=False), and each gets one log line, which names numbers,
    devices and 8-character uuids only, with an error's first words (3.13). A number, a service or
    a phone is written at most once in a run: a second write is a bug, never sent (BUG). A run
    that stops says why in `stopped`, and sends nothing more."""

    axl: AxlClient
    write_lock: AbstractAsyncContextManager[Any]
    should_stop: Callable[[], bool | Awaitable[bool]] = _never
    on_write: Callable[[WriteItem, str], object] | None = None
    report: Callable[[ItemResult], object] | None = None
    actor: str = "command line"  # as the log names who wrote: "command line (<OS user>)", "job"
    sleep: bool = False
    clock: Callable[[], float] = time.monotonic
    ris: risport.RisClient | None = None
    pause: Callable[[float], Awaitable[object]] = asyncio.sleep
    pace: Callable[[float], Awaitable[object]] | None = None
    budget: RisBudget | None = None
    registered_lately: Callable[[str], bool | Awaitable[bool]] | None = None
    unverified_max: int = UNVERIFIED_PER_PASS
    run_file: RunFile | None = None
    results: list[ItemResult] = field(default_factory=list)
    held: list[Hold] = field(default_factory=list)  # what the run itself held, at write time
    stopped: Stop | None = None
    faults: int = 0  # SOAP faults in this run
    unverified: int = 0  # phones written that RisPort did not show registered just before
    _sent: set[str] = field(default_factory=set, init=False, repr=False)  # written, or tried (_first_write)
    _last_phone_post: float | None = field(default=None, init=False, repr=False)  # the pace's start
    _open: int | None = field(default=None, init=False, repr=False)  # the run file's record of the write in flight

    def __post_init__(self) -> None:
        if self.budget is None:
            self.budget = RisBudget(clock=self.clock, pause=self.pause)

    async def apply(self, selection: Selection, read: PlanRead) -> Report:
        """The run: the selection's writes in the order of 3.4, from the plan's read (PlanRead:
        the carriers, services and hold read the plan and the selection were made from). The
        service adds and updates, each read back; then the phones, each from its own fresh
        reads, waited for until it is back, at the pace; then the service removals, each only at
        zero rows. Whatever stops the run (stopped), nothing more is sent. Gives what it did."""
        started = self.clock()
        work = await self.apply_services(selection, read.services)
        await self.apply_phones(selection, work, read)
        await self.apply_removals(selection)
        await self._finish_file()
        return self._report(selection, self.clock() - started)

    async def restore(self, target: RestoreTarget, column: str, device_prefixes: Sequence[str] = ("SEP",),
                      excluded: Collection[str] = ()) -> Report:
        """`directory-sync restore` (3.10): one phone's list before a write of a run file
        (RestoreTarget), sent back as one updatePhone with the checks of a phone's write (3.5).
        Under the write lock: the phone's fresh SQL read by the run file's pkid
        (restore_device_hold), getPhone, and the services of the list to send, read by pkid
        (restore_holds: CUCM must have the phone as that write left it, every entry sent back
        must be a copy CUCM takes, body_problem with no name measured). Then, as each phone of a
        run: RisPort's read, the same reads again under the lock with the POST and its
        after-check, and the wait until RisPort shows it registered again (write_prepared).

        It puts the phone back only: a service that run added, updated or removed is left as it is
        (the command says what that run added). `column`: telecastersubscribedparameter's column
        to the subscriptions (parameter_column); `device_prefixes` and `excluded`, the settings
        device_hold checks. Gives what it did, as apply() does."""
        started = self.clock()
        work = PhoneWork(target.device, target.pkid, target.model, target.protocol)
        item = WriteItem(PHONE_WRITE, device=target.device)
        try:
            _checked_pkids([target.pkid])  # what goes into the phone's SQL: a pkid and a column name only
            _checked_column(column)
            if self.ris is None:
                raise ValueError("no RisPort client, so nobody could see it come back")
        except ValueError as exc:
            self._bug(item, exc)
        else:
            if not await self.stop_asked() and self._first_write(item, f"device {work.key}"):
                prepared = await self._prepare_restore(target, work, item, column, device_prefixes, excluded)
                if prepared is not None:
                    await self.write_prepared(prepared, column)
        await self._finish_file()
        return self._report(Selection(phones=(work,), devices=(work.key,)), self.clock() - started)

    async def _finish_file(self) -> None:
        """The run file's end, once it was written: when, and whether the run stopped and why. One
        that cannot be completed stops the run (STORE)."""
        if self.run_file is None or not self.run_file.written:
            return
        stopped = None if self.stopped is None else {"kind": self.stopped.kind, "reason": self.stopped.reason}
        try:
            await asyncio.to_thread(self.run_file.finish, {"stopped": stopped})
        except Exception as exc:
            reason = f"the run file could not be completed ({type(exc).__name__})"
            log.error("line services: %s: %s", self.actor, reason)
            self.stop(STORE, reason)

    def _report(self, selection: Selection, seconds: float) -> Report:
        ended = {_item_key(r.item) for r in self.results} | {_hold_key(h) for h in self.held}
        selected = [*(("number", c.wanted.number) for c in (*selection.adds, *selection.updates)),
                    *(("device", p.key) for p in selection.phones),
                    *(("service", r.service.uuid) for r in selection.removals)]
        written = self.run_file is not None and self.run_file.written
        return Report(tuple(self.results), (*selection.held, *self.held), self.stopped,
                      selection.left + sum(1 for key in selected if key not in ended),
                      self.run_file.path if written else None, seconds)

    def stop(self, kind: str, reason: str, *, over_store: bool = False) -> None:
        """The run stops: nothing more is sent. The first reason is kept, except that with
        `over_store` this one takes the place of a STORE, keeping its text: a phone's wait verdict
        (a refusal, a phone not back) is never hidden by its own record that could not be stored
        once it was checked (no earlier item's STORE can be there: the phone would not have been
        started)."""
        if self.stopped is None:
            self.stopped = Stop(kind, reason)
        elif over_store and self.stopped.kind == STORE:
            self.stopped = Stop(kind, f"{reason}; {self.stopped.reason}")

    def _bug(self, item: WriteItem, why: object) -> None:
        """Something not foreseen, found before anything was sent for the item: the run stops (BUG)."""
        reason = f"{item.op} {item.subject}: {why}: nothing sent"
        log.error("line services: %s: %s", self.actor, reason)
        self.stop(BUG, reason)

    def _first_write(self, item: WriteItem, *keys: str) -> bool:
        """Whether this is the run's first write of each key ("number +33…", "service <uuid>", a
        phone's device), else a bug: the selection makes one write of each (3.18), and a second
        one could add a second service or restart a phone twice. Checked before anything is read
        or sent for the item."""
        if any(key in self._sent for key in keys):
            self._bug(item, "a second write of it in this run (a bug)")
            return False
        self._sent.update(keys)
        return True

    async def stop_asked(self) -> bool:
        """Whether the run is to stop now: stopped already, or should_stop() says so (or fails)."""
        if self.stopped is not None:
            return True
        try:
            asked = bool(await _called(self.should_stop))
        except Exception as exc:
            self.stop(ASKED, f"cannot tell whether to stop ({type(exc).__name__}): nothing more is sent")
            return True
        if asked:
            self.stop(ASKED, "stop asked: nothing more is sent")
        return asked

    async def _stored(self, item: WriteItem, phase: str) -> bool:
        if self.on_write is None:
            return True
        try:
            await _called(self.on_write, item, phase)
        except Exception as exc:
            when = "before it was sent: nothing sent" if phase == BEFORE else f"once {phase}"
            reason = f"{item.subject}: its {item.op} could not be stored {when} ({type(exc).__name__})"
            log.error("line services: %s: %s", self.actor, reason)
            self.stop(STORE, reason)
            return False
        return True

    async def _settle(self, result: ItemResult) -> None:
        """One sent write settled: its result, its log line, its record in the run file,
        on_write's row, then report(). A write that stops the run calls stop() first, so that a
        row that cannot be stored here (STORE, logged) never hides why the run stopped: a
        refusal, a maybe-done write's verdict, a phone not back."""
        self.results.append(result)
        item = result.item
        took = "" if result.seconds is None else f" ({result.seconds:.2f} s)"
        if result.outcome == DONE:  # a phone's reason gives its counts: +subscribed -unsubscribed ~rewritten
            restart = ""
            if item.op == PHONE_WRITE and item.seen is not None:
                restart = ("; restarts, not waited for (not registered before)" if result.back is None
                           else f"; restarts, back after {result.back:.0f} s")
            log.info("line services: %s: %s %s: done%s%s%s", self.actor, item.op, item.subject,
                     f": {result.reason}" if result.reason else "", restart, took)
        else:
            log.warning("line services: %s: %s %s: %s: %s%s", self.actor, item.op, item.subject, result.outcome,
                        result.reason, took)
        await self._file_update(item, _result_record(result), f"once {result.outcome}")
        self._open = None
        await self._stored(item, result.outcome)  # the write log first: whatever report() does
        if self.report is not None:
            await _called(self.report, result)

    async def _file_begin(self, item: WriteItem, record: Mapping[str, Any]) -> bool:
        """The write's record in the run file, on disk before its POST (3.10): a crash then still
        leaves its before and sent lists. One that cannot be written stops the run (STORE), and
        nothing is sent."""
        if self.run_file is None:
            return True
        try:
            self._open = await asyncio.to_thread(self.run_file.begin, record)
        except Exception as exc:
            reason = (f"{item.subject}: its {item.op} could not be recorded in the run file before it was sent: "
                      f"nothing sent ({type(exc).__name__})")
            log.error("line services: %s: %s", self.actor, reason)
            self.stop(STORE, reason)
            return False
        return True

    async def _file_update(self, item: WriteItem, fields: Mapping[str, Any], when: str) -> bool:
        """More of the write in flight's record (its after list, its outcome). One that cannot be
        written stops the run (STORE): the write itself may still finish (a phone's wait)."""
        if self.run_file is None or self._open is None:
            return True
        try:
            await asyncio.to_thread(self.run_file.update, self._open, fields)
        except Exception as exc:
            reason = (f"{item.subject}: its {item.op} could not be recorded in the run file {when} "
                      f"({type(exc).__name__})")
            log.error("line services: %s: %s", self.actor, reason)
            self.stop(STORE, reason)
            return False
        return True

    async def _file_unsent(self, item: WriteItem, why: str) -> None:
        """A write recorded in flight, then not sent after all."""
        await self._file_update(item, {"outcome": NOT_SENT, "reason": why}, "as not sent")
        self._open = None

    async def _before_post(self, item: WriteItem, record: Mapping[str, Any]) -> bool:
        """What every POST needs first: its record in the run file, then on_write's row "in
        flight" (3.5 step 7). If either fails, nothing is sent and the run stops (STORE)."""
        if not await self._file_begin(item, record):
            return False
        if not await self._stored(item, BEFORE):
            await self._file_unsent(item, "its row in the write log could not be stored")
            return False
        return True

    def _hold(self, hold: Hold, work: ServiceWork, why: str) -> None:
        """A number's service write held at write time: it and its phones wait for the next run."""
        self.held.append(hold)
        work.blocked[hold.number or ""] = why
        log.info("line services: %s: held: %s", self.actor, hold.line())

    def _read_failed(self, item: WriteItem, what: str, exc: Exception) -> None:
        """A read before a write failed: nothing was sent for the item, and the run stops (3.7)."""
        kind = REFUSED if isinstance(exc, soap.CucmAuthError | soap.CucmForbidden) else READ
        reason = f"{item.op} {item.subject}: {what} failed ({_error(exc)}): nothing sent"
        log.warning("line services: %s: %s", self.actor, reason)
        self.stop(kind, reason)

    async def _not_done(self, item: WriteItem, exc: Exception, seconds: float, **lists: Any) -> str:
        """A write CUCM answered with a SOAP fault (the run goes on, up to MAX_FAULTS), or refused
        (HTTP 401 or 403: the run stops at once). Gives why, for the number's phones. `lists`: a
        phone's lists, for its result (ItemResult.phone_before, phone_sent)."""
        if isinstance(exc, soap.CucmFault):
            self.faults += 1
            if self.faults >= MAX_FAULTS:
                self.stop(FAULTS, f"{MAX_FAULTS} SOAP faults in this run, the last on {item.op} {item.subject}: "
                                  "nothing more is sent")
            await self._settle(ItemResult(item, FAULT, f"refused by CUCM: {_error(exc)}", str(exc), seconds, **lists))
            return f"its {item.op} got a SOAP fault"
        self.stop(REFUSED, f"{item.op} {item.subject}: {_refusal(exc)}: nothing more is sent")
        await self._settle(ItemResult(item, REFUSED, _refusal(exc), str(exc), seconds, **lists))
        return f"its {item.op} was refused"

    async def apply_services(self, selection: Selection, services: PhoneServices) -> ServiceWork:
        """The selection's service writes (3.4 steps 1 to 3): the adds, then the updates, by number,
        each under the write lock with the reads before and after it, each written service read
        back. Then the copies the phones' entries take (ServiceWork): for a number whose service
        this run wrote, from its read-back; for one whose service needs no write, from `services`,
        the plan's read. A number whose service write was held or not done, or not reached because
        the run stopped, gets no copy, and its phones are skipped (ready_phones)."""
        work = ServiceWork()
        for change in selection.adds:
            if await self.stop_asked():
                break
            await self._add(change, work)
        for change in selection.updates:
            if await self.stop_asked():
                break
            await self._update(change, work)
        written = {c.wanted.number for c in (*selection.adds, *selection.updates)}
        for phone in selection.phones:
            for op, change in phone.changes():
                number = change.number
                if op == UNSUBSCRIBE or number in written or number in work.copies or number in work.blocked:
                    continue
                service = services.service(change.service) if change.service else None
                wanted = selection.wanted.get(number)
                if service is None or wanted is None or service_differences(service, wanted):
                    work.blocked[number] = "its service is not among the services read as wanted"
                    continue
                work.copies[number] = copy_for(service.uuid, service.name, service.url or "", wanted)
        return work

    async def _add(self, change: ServiceChange, work: ServiceWork) -> None:
        """One add (3.4 step 1): under the write lock, a read by Cisco PDM's exact description,
        which must find no service (else the number is held: a second one would be made), then
        the add, one attempt, then its read-back. A maybe-done add is never sent again: one read by
        its description settles it, and the run stops."""
        wanted = change.wanted
        number = wanted.number
        item = WriteItem(ADD, number=number)
        try:
            query = description_query(number)
            _sendable(wanted.name, wanted.ascii_name, wanted.description, wanted.url)
        except ValueError as exc:
            self._bug(item, exc)
            return
        if not self._first_write(item, f"number {number}"):
            return
        async with self.write_lock:
            if await self.stop_asked():
                return
            try:
                found = parse_services(await self.axl.sql(query, sleep=self.sleep))
            except Exception as exc:
                self._read_failed(item, "the read by Cisco PDM's description", exc)
                return
            if found:
                services = ", ".join(f"service {short(s.uuid)}" for s in found)
                self._hold(Hold(DESCRIBED, f"no service added: {services} has Cisco PDM's description for it already "
                                           "(made since the plan's read?): run plan again",
                                number=number, service=found[0].uuid),
                           work, "a service with Cisco PDM's description exists already")
                return
            sent = {"serviceName": wanted.name, "asciiServiceName": wanted.ascii_name,
                    "serviceDescription": wanted.description, "serviceUrl": wanted.url}
            if await self.stop_asked():  # a Stop that came during the read: nothing is sent
                return
            if not await self._before_post(item, _service_record(item, sent, None)):
                return
            started = self.clock()
            try:
                uuid = checked_pkid(await self.axl.add_phone_service(
                    name=wanted.name, ascii_name=wanted.ascii_name, description=wanted.description, url=wanted.url,
                    enterprise=False, resend=False))
                if uuid is None:
                    raise soap.CucmError("addIpPhoneServices returned a uuid that is not a pkid")
            except (soap.CucmFault, soap.CucmAuthError, soap.CucmForbidden) as exc:
                work.blocked[number] = await self._not_done(item, exc, self.clock() - started)
                return
            except Exception as exc:  # a 404, a 503, a rate fault, a time-out, anything else: maybe done
                work.blocked[number] = "its add may have been done"
                await self._maybe_added(item, exc, self.clock() - started, query)
                return
            await self._read_back(replace(item, service=uuid), change, self.clock() - started, work)

    async def _maybe_added(self, item: WriteItem, exc: Exception, seconds: float, query: str) -> None:
        """One read by the description: one service is adopted (the next run's plan finds it),
        none is "not found yet" (CUCM may still be storing it), more are for an admin to see to.
        Then the run stops, whatever the read says (3.4 step 1; the job brakes)."""
        found: tuple[PhoneService, ...] = ()
        try:
            found = parse_services(await self.axl.sql(query, sleep=self.sleep))
        except Exception as error:
            verdict = f"unknown: the read by its description failed ({_error(error)})"
        else:
            if len(found) == 1:
                item = replace(item, service=found[0].uuid)
                verdict = f"done: service {short(found[0].uuid)} has its description, adopted"
            elif not found:
                verdict = "not found yet: wait a few minutes, then run plan again"
            else:
                verdict = f"{len(found)} services have Cisco PDM's description for it: see to them in CUCM"
        self.stop(MAYBE_DONE, f"{item.op} {item.subject} maybe done ({verdict})")
        await self._settle(ItemResult(item, MAYBE_DONE, f"{_error(exc)}, never sent again; {verdict}", str(exc),
                                      seconds, after=found[0] if len(found) == 1 else None))

    async def _update(self, change: ServiceChange, work: ServiceWork) -> None:
        """One update (3.4 step 2): the mapped fields only (update_fields: never a priority), and
        only while the service has no subscription row at all, or, for a rename, while every row is
        in a phone's list (renamable), counted afresh under the write lock (else it is held with
        its number's phone changes). One attempt, then its read-back. A maybe-done update
        is read back once, then the run stops."""
        current = change.current
        number = change.wanted.number
        item = WriteItem(UPDATE, number=number, service=current.uuid if current else None)
        rename = is_rename(change)
        try:
            fields = update_fields(change)
            _sendable(*fields.values())
            count = service_rows_query(current.uuid)
            unlisted_count = service_unlisted_rows_query(current.uuid)
        except ValueError as exc:
            self._bug(item, exc)
            return
        if not self._first_write(item, f"number {number}", f"service {current.uuid}"):
            return
        async with self.write_lock:
            if await self.stop_asked():
                return
            try:
                rows = parse_service_rows(await self.axl.sql(count, sleep=self.sleep))
            except Exception as exc:
                self._read_failed(item, "the count of its subscription rows", exc)
                return
            unlisted = 0
            if rows and rename:
                try:
                    unlisted = parse_service_unlisted_rows(await self.axl.sql(unlisted_count, sleep=self.sleep))
                except Exception as exc:
                    self._read_failed(item, "the count of its rows outside phone lists", exc)
                    return
            if rows and (not rename or unlisted):
                self._hold(Hold(UPDATE_SUBSCRIBED, f"service {short(current.uuid)} needs an update "
                                                   f"({', '.join(change.fields)}) and has "
                                + plural("1 subscription row", "{n} subscription rows", rows).format(n=rows)
                                + " now" + (NOT_ALL_LISTED if rename else "")
                                + f": held with {number}'s phone changes",
                                number=number, service=current.uuid),
                           work, ("its service has a subscription outside a phone's list now" if rename
                                  else "its service has subscribers now"))
                return
            if await self.stop_asked():  # a Stop that came during the count: nothing is sent
                return
            if not await self._before_post(item, _service_record(item, fields, current)):
                return
            started = self.clock()
            try:
                await self.axl.update_phone_service(current.uuid, fields, resend=False)
            except (soap.CucmFault, soap.CucmAuthError, soap.CucmForbidden) as exc:
                work.blocked[number] = await self._not_done(item, exc, self.clock() - started)
                return
            except Exception as exc:  # maybe done
                work.blocked[number] = "its update may have been done"
                await self._maybe_updated(item, change, exc, self.clock() - started)
                return
            await self._read_back(item, change, self.clock() - started, work)

    async def _maybe_updated(self, item: WriteItem, change: ServiceChange, exc: Exception, seconds: float) -> None:
        """One read-back by pkid tells done (as sent), not done (as the plan read it) or unknown;
        then the run stops (3.7; the job brakes)."""
        service = None
        try:
            found = parse_services(await self.axl.sql(service_query(item.service or ""), sleep=self.sleep))
        except Exception as error:
            verdict = f"unknown: the read-back failed ({_error(error)})"
        else:
            service = found[0] if len(found) == 1 and found[0].uuid == item.service else None
            differences = None if service is None else service_differences(service, change.wanted)
            if service is None:
                verdict = "unknown: the service was not found when read back"
            elif not differences:
                verdict = "done: read back as sent"
            elif differences == tuple(change.fields):
                verdict = "not done: read back with the differences the plan read"
            else:
                verdict = "unknown: read back neither as sent nor as the plan read it"
        self.stop(MAYBE_DONE, f"{item.op} {item.subject} maybe done ({verdict})")
        await self._settle(ItemResult(item, MAYBE_DONE, f"{_error(exc)}, never sent again; {verdict}", str(exc),
                                      seconds, before=change.current, after=service))

    async def _read_back(self, item: WriteItem, change: ServiceChange, seconds: float, work: ServiceWork) -> None:
        """A service CUCM wrote, read back by pkid under the same lock (3.4 step 3). It must be what
        was sent; then its phones' entries take its name and template as read back, never computed
        ones. A read-back that fails leaves it "written, not checked"; one that differs is a surprise.
        Either stops the run."""
        try:
            found = parse_services(await self.axl.sql(service_query(item.service or ""), sleep=self.sleep))
        except Exception as exc:
            reason = f"the read-back failed ({_error(exc)})"
            self.stop(UNCHECKED, f"{item.op} {item.subject} written, not checked: {reason}")
            await self._settle(ItemResult(item, UNCHECKED, reason, str(exc), seconds, before=change.current))
            return
        service = found[0] if len(found) == 1 and found[0].uuid == item.service else None
        differences = ("not found",) if service is None else service_differences(service, change.wanted)
        if differences:
            reason = ("read back: not found" if service is None
                      else f"read back with another {', '.join(differences)} than sent")
            self.stop(DIFFERS, f"{item.op} {item.subject} {reason}")
            await self._settle(ItemResult(item, DIFFERS, reason, "", seconds, before=change.current, after=service))
            return
        work.copies[change.wanted.number] = copy_for(service.uuid, service.name, service.url or "", change.wanted)
        work.written[service.uuid] = service
        await self._settle(ItemResult(item, DONE, "", "", seconds, before=change.current, after=service))

    # ----- The phones (3.5) -----

    def _held(self, hold: Hold) -> None:
        """A phone kept out at write time, with nothing sent for it: for this run or pass."""
        self.held.append(hold)
        log.info("line services: %s: held: %s", self.actor, hold.line())

    async def apply_phones(self, selection: Selection, work: ServiceWork, read: PlanRead) -> None:
        """The selection's phone writes (3.4 step 4), once its service writes gave `work`
        (apply_services): each phone ready_phones lets go, one at a time, by name; the others are
        held whole. should_stop() is asked before each phone, and again under the write lock. A run
        that stopped in its service writes holds no phone: every one is left (Report.left), not
        held for a service write the stop kept from being reached."""
        if self.stopped is not None:
            return
        ready, held = ready_phones(selection, work)
        for hold in held:
            self._held(hold)
        for phone in ready:
            if await self.stop_asked():
                break
            await self.apply_phone(phone, work, read)

    async def apply_phone(self, phone: PhoneWork, work: ServiceWork, read: PlanRead) -> None:
        """One phone's write (3.5): under the write lock, its fresh reads and checks, and its new
        list (steps 1 to 5); outside it, RisPort's read (step 6) and the pace (step 10); then,
        under the write lock again, the same reads, which must give the same answers, the one
        updatePhone and the reads after it (steps 7 and 8); outside it again, the wait until
        RisPort shows it registered again (step 9). A phone that steps 1 to 5 hold or skip costs
        no RisPort query.

        A phone written and checked is settled (on_write, report) once it is back, or once it was
        not seen back (the run stops), or at once when RisPort did not show it registered before
        its write: nobody can see whether it comes back, so it is not waited for, and the run
        writes at most unverified_max such phones. Every other end of the phone settles itself (a
        fault, a refusal, a maybe-done write, a write not checked or read back otherwise) or
        sends nothing (a hold, a skip, a stop)."""
        item = WriteItem(PHONE_WRITE, device=phone.device)
        try:
            changes = entry_changes(phone, work.copies)
            _checked_pkids([phone.pkid])  # what goes into the phone's SQL: a pkid and a column name only
            _checked_column(read.holds.column)
            if self.ris is None:
                raise ValueError("no RisPort client, so nobody could see it come back")
        except ValueError as exc:
            self._bug(item, exc)
            return
        if not self._first_write(item, f"device {phone.key}"):
            return
        prepared = await self._prepare_phone(phone, item, changes, work, read)
        if prepared is None:
            return
        await self.write_prepared(prepared, read.holds.column)

    async def write_prepared(self, prepared: PreparedPhone, column: str) -> None:
        """3.5 steps 6 to 10 for a phone that passed steps 1 to 5 under the write lock (a run's
        _prepare_phone, a restore's _prepare_restore): RisPort's read, outside the lock (a phone
        RisPort does not show registered is written only within unverified_max, and is not waited
        for); the pace; then under the lock again, the same reads, which must give the same
        answers, the one updatePhone and the reads after it (_write_phone); outside it again, the
        wait until RisPort shows it registered again (_wait_back); then its result is settled.
        `column`: telecastersubscribedparameter's column, for the phone's SQL."""
        seen = await self._ris_before(prepared)
        if seen is None:
            return
        prepared = replace(prepared, item=replace(prepared.item, seen=seen))
        if not seen.registered and not await self._unverified_ok(prepared):
            return
        if not await self._pace():
            return
        result = await self._write_phone(prepared, column)
        if result is None:
            return
        if seen.registered:
            result = await self._wait_back(prepared, result)
        await self._settle(result)

    async def _ris_before(self, prepared: PreparedPhone) -> RisSeen | None:
        """RisPort's read just before the write (3.5 step 6), outside the write lock, through the
        budget: the phone's status and TimeStamp. A read that fails, or an incomplete answer (a
        node did not answer: the phone may be registered there), stops the run with nothing sent
        for the phone: without it, nobody could tell whether the phone comes back (READ: the job's
        pass ends, with no brake; a refusal: REFUSED)."""
        item, name = prepared.item, prepared.read.name
        await self.budget.take()
        try:
            found = await self.ris.select([name])
        except Exception as exc:
            self._read_failed(item, "RisPort's read", exc)
            return None
        if not found.complete:
            reason = (f"{item.op} {item.subject}: RisPort's answer is incomplete (a node did not answer), so nobody "
                      "could tell whether it comes back: nothing sent")
            log.warning("line services: %s: %s", self.actor, reason)
            self.stop(READ, reason)
            return None
        return RisSeen.of(found.devices.get(name.upper()))

    async def _unverified_ok(self, prepared: PreparedPhone) -> bool:
        """Whether a phone RisPort did not show registered may be written (3.5 step 6). Not when
        the job's registration cache saw it registered lately: RisPort contradicts itself, and the
        run stops (CONTRADICTS: the job brakes). Not when the run wrote unverified_max such phones
        already: it is held for this run or pass, and the registered phones go on."""
        device = prepared.work.device
        if self.registered_lately is not None:
            try:
                lately = bool(await _called(self.registered_lately, prepared.read.name))
            except Exception as exc:
                self._bug(prepared.item, f"the registration cache could not be asked ({type(exc).__name__})")
                return False
            if lately:
                reason = (f"RisPort contradicts itself on {device}: not registered, while the registration cache saw "
                          f"it registered in the last {RECENT_REGISTRATION_SECONDS // 60} minutes: nothing sent")
                log.error("line services: %s: %s", self.actor, reason)
                self.stop(CONTRADICTS, reason)
                return False
        if self.unverified >= self.unverified_max:
            self._held(Hold(UNREGISTERED, f"not registered: waits for the next run or pass (at most "
                                          f"{self.unverified_max} phones that RisPort does not show registered are "
                                          "written in each: nobody can see them come back)", device=device))
            return False
        return True

    async def _pace(self) -> bool:
        """The pace (3.5 step 10): a phone's write waits until PACE_SECONDS after the
        previous phone's POST. Only a phone about to be written waits, so there is no wait after
        the last one. False when the pace ended early on a Stop: nothing is sent."""
        if self._last_phone_post is None:
            return True
        due = self._last_phone_post + PACE_SECONDS
        if due - self.clock() > 0:
            await _called(self.pace or self.pause, due - self.clock())
            if due - self.clock() > 0:
                if await self.stop_asked():
                    return False
                # Ended early with no Stop (a pace that waits on an event left set?): the rest is
                # waited in full with pause, never spun on, which would block the event loop.
                await self._until(due)
        return True

    async def _until(self, when: float) -> None:
        while (left := when - self.clock()) > 0:
            await _called(self.pause, left)

    async def _wait_back(self, prepared: PreparedPhone, result: ItemResult) -> ItemResult:
        """3.5 step 9: a phone RisPort showed registered before its write is polled, through the
        budget, every RIS_POLL_SECONDS, until it is registered with a TimeStamp newer than before,
        for at most RIS_WAIT_SECONDS after its POST. A poll that fails, is throttled or gives an
        incomplete answer is not "not back": the next one waits RIS_BACKOFF_SECONDS, within the
        same time. A refusal (HTTP 401, 403) ends the wait at once: no further query would pass.

        Gives the result: DONE with the seconds until it was back; else NOT_BACK (complete answers
        came, none with it back) or NOT_CONFIRMED (none came), and the run stops: check that phone
        before any other run (the job brakes). A Stop does not end the wait: the phone finishes."""
        item, device, name = prepared.item, prepared.work.device, prepared.read.name
        before = item.seen
        written = self._last_phone_post if self._last_phone_post is not None else self.clock()
        deadline = written + RIS_WAIT_SECONDS
        due = written + RIS_POLL_SECONDS
        answered, last, refused = False, None, None
        while due <= deadline:
            await self._until(due)
            if not await self.budget.take(deadline):
                break
            polled = self.clock()
            try:
                found = await self.ris.select([name])
            except (soap.CucmAuthError, soap.CucmForbidden) as exc:
                refused = exc
                break
            except Exception as exc:
                log.info("line services: %s: %s %s: RisPort's poll failed (%s): polled again in %d s", self.actor,
                         item.op, item.subject, _error(exc), RIS_BACKOFF_SECONDS)
                due = polled + RIS_BACKOFF_SECONDS
                continue
            registration = found.devices.get(name.upper())
            if (registration is not None and registration.registered and before is not None
                    and before.timestamp is not None and registration.timestamp > before.timestamp):
                return replace(result, back=polled - written)
            if not found.complete:
                due = polled + RIS_BACKOFF_SECONDS
                continue
            answered, last = True, registration
            due = polled + RIS_POLL_SECONDS
        minutes = RIS_WAIT_SECONDS // 60
        if refused is not None:
            outcome, why = NOT_CONFIRMED, f"RisPort refused Cisco PDM: {device} not confirmed back"
            self.stop(REFUSED, f"{item.op} {item.subject}: {_refusal(refused)}, on RisPort: nothing more is sent",
                      over_store=True)
        elif not answered:
            outcome, why = NOT_CONFIRMED, f"RisPort did not answer: {device} not confirmed back"
        elif last is not None and last.registered:
            outcome, why = NOT_BACK, (f"{device} registered, with no newer TimeStamp within {minutes} minutes (no "
                                      "restart seen): check it before any other run")
        else:
            outcome, why = NOT_BACK, (f"{device} not registered again within {minutes} minutes: check it before any "
                                      "other run")
        self.stop(outcome, why, over_store=True)  # never hidden by its record not stored once checked
        return replace(result, outcome=outcome, reason=f"{result.reason}; {why}")

    async def _phone_read(self, phone: PhoneWork, item: WriteItem, column: str) -> PhoneRead | None:
        """The phone's SQL read under the write lock (3.5 step 1). None: nothing more for it. A
        request that fails stops the run with nothing sent (_read_failed). Rows that do not add
        up, or none (the device gone), hold the phone."""
        try:
            rows, lines = await phone_rows(self.axl, phone.pkid, column, sleep=self.sleep)
        except Exception as exc:
            self._read_failed(item, "its SQL read", exc)
            return None
        try:
            found = parse_phone(phone.pkid, rows, lines)
        except soap.CucmError as exc:
            self._held(Hold(UNREADABLE, f"its SQL read does not add up ({_error(exc)}): skipped", device=phone.device))
            return None
        if found is None:
            self._held(device_hold(None, phone.device, ()))
        return found

    async def _phone_entries(self, phone: PhoneWork, item: WriteItem, name: str) -> tuple[PhoneEntry, ...] | None:
        """getPhone under the write lock (3.5 step 2), a resending read that never sleeps unless
        `sleep`. None: nothing more for the phone. A SOAP fault, or an answer without the phone's
        <services>, skips that phone; any other failure stops the run with nothing sent."""
        try:
            return await self.axl.get_phone_services(name, sleep=self.sleep)
        except (soap.CucmFault, PhoneReadError) as exc:
            self._held(Hold(UNREADABLE, f"getPhone failed ({_error(exc)}): skipped", device=phone.device))
        except Exception as exc:
            self._read_failed(item, "getPhone", exc)
        return None

    async def _prepare_phone(self, phone: PhoneWork, item: WriteItem, changes: tuple[EntryChange, ...],
                             work: ServiceWork, read: PlanRead) -> PreparedPhone | None:
        """3.5 steps 1 to 5, under the write lock. None: nothing is sent for this phone (held,
        skipped, a bug, or the run stopped); a hold names the device and 8-character uuids only.

        1. The SQL read by pkid: device_hold, as the hold read was checked, and the model and
           protocol the hold read gave (the first of a model goes alone).
        2. and 3. getPhone, and phone_holds: unusable or stale entries, and the cross-checks.
        4. The new list (build_list), which must keep its invariant (else a bug: the run stops);
           a list that would not change is not sent, and an empty one is held.
        5. body_problem, with the names measured on the entries Cisco PDM writes."""
        async with self.write_lock:
            if await self.stop_asked():
                return None
            found = await self._phone_read(phone, item, read.holds.column)
            if found is None:
                return None
            hold = device_hold(found, phone.device, read.device_prefixes, read.excluded)
            if hold is None and (found.model, found.protocol) != (phone.model, phone.protocol):
                hold = changed_hold(phone.device, "its model or protocol is not the one the hold read gave")
            if hold is not None:
                self._held(hold)
                return None
            entries = await self._phone_entries(phone, item, found.name)
            if entries is None:
                return None
            holds = phone_holds(phone, found, entries, changes, work, read)
            for hold in holds:
                self._held(hold)
            if holds:
                return None
            try:
                new = build_list(entries, changes)
            except ListError as exc:
                self._bug(item, exc)
                return None
            if not list_invariant_ok(entries, new, changes):
                self._bug(item, "its new list breaks the rule build_list keeps (a bug)")
                return None
            if new == entries:
                self._held(Hold(AS_WANTED, "its list is already as the plan wants it (the plan's read saw otherwise): "
                                           "nothing sent", device=phone.device))
                return None
            if not new:
                self._held(Hold(EMPTY_LIST, "its list would be left with no entry: an empty <services> is never sent",
                                device=phone.device))
                return None
            problem = body_problem(new, {c.uuid for c in changes if c.op != UNSUBSCRIBE})
            if problem is not None:
                self._held(Hold(BODY, f"its new list is not sent: {problem}", device=phone.device))
                return None
        return PreparedPhone(phone, item, found, entries, changes, new)

    async def _prepare_restore(self, target: RestoreTarget, phone: PhoneWork, item: WriteItem, column: str,
                               device_prefixes: Sequence[str], excluded: Collection[str] = ()) -> PreparedPhone | None:
        """A restore's 3.5 steps 1 to 5, under the write lock (Run.restore). None: nothing is sent
        (held, skipped, or the run stopped). Its list to send is the run file's before list, as it
        is: no change is computed, so build_list and its invariant have no part here.

        1. The SQL read by the run file's pkid: restore_device_hold.
        2. to 5. getPhone, and the services its list to send names, read now; then restore_holds:
           as before already, CUCM changed since that write, a copy CUCM may refuse, body_problem.
           A read that fails stops the run with nothing sent, as before a run's write."""
        async with self.write_lock:
            if await self.stop_asked():
                return None
            found = await self._phone_read(phone, item, column)
            if found is None:
                return None
            hold = restore_device_hold(target, found, device_prefixes, excluded)
            if hold is not None:
                self._held(hold)
                return None
            entries = await self._phone_entries(phone, item, found.name)
            if entries is None:
                return None
            try:
                services = await services_of(self.axl, target.before, sleep=self.sleep)
            except Exception as exc:
                self._read_failed(item, "the read of its services", exc)
                return None
            holds = restore_holds(target, found, entries, services)
            for hold in holds:
                self._held(hold)
            if holds:
                return None
        summary = f"restored from {target.run_file.name}: {list_counts(entries, target.before)}"
        return PreparedPhone(phone, item, found, entries, (), target.before, summary)

    async def _phone_after(
        self, prepared: PreparedPhone, column: str,
    ) -> tuple[PhoneRead | None, tuple[PhoneEntry, ...]]:
        """The reads after the POST, under the same lock (3.5 step 8): getPhone, then the SQL by
        pkid. Any error raises."""
        entries = await self.axl.get_phone_services(prepared.read.name, sleep=self.sleep)
        return await read_phone(self.axl, prepared.work.pkid, column, sleep=self.sleep), entries

    async def _write_phone(self, prepared: PreparedPhone, column: str) -> ItemResult | None:
        """3.5 steps 7 and 8, under the write lock again: should_stop(); the reads of steps 1 and
        2 again, which must equal the first ones exactly, row pkids included (else the phone is
        skipped: CUCM changed meanwhile); its record in the run file, with its before and sent
        lists, and on_write(item, BEFORE), which must both succeed; the one updatePhone (no
        applyPhone); then the after-check (after_problem), whose after list goes into the run file.

        Gives the result of a phone written and checked, for the caller to settle once the phone
        is back, or None: nothing was sent, or the write settled already. A SOAP fault is not done
        (the run goes on, up to MAX_FAULTS); a refusal stops the run. Anything else on the POST
        (a 404, a 503, a rate fault, a time-out) may have been done: it is never sent again, the
        phone is read back once, and the run stops. An after-check that fails to read leaves the
        phone written, not checked; one that differs is a surprise. Both stop the run."""
        phone, item = prepared.work, prepared.item
        lists = dict(phone_before=prepared.entries, phone_sent=prepared.new)
        async with self.write_lock:
            if await self.stop_asked():
                return None
            found = await self._phone_read(phone, item, column)
            if found is None:
                return None
            entries = await self._phone_entries(phone, item, found.name)
            if entries is None:
                return None
            if found != prepared.read or entries != prepared.entries:
                self._held(changed_hold(phone.device, "between its first reads and those just before its write"))
                return None
            if await self.stop_asked():  # a Stop that came during those reads: nothing is sent
                return None
            if not await self._before_post(item, _phone_record(prepared)):
                return None
            if item.seen is not None and not item.seen.registered:
                self.unverified += 1
            started = self._last_phone_post = self.clock()
            try:
                await self.axl.update_phone_services(prepared.read.name, prepared.new)
            except ValueError as exc:  # refused before anything was sent; body_problem lets no such list through
                # (an answer that cannot be read is a CucmError, never a ValueError: soap.post)
                await self._file_unsent(item, "refused before anything was sent (a bug)")
                self._bug(item, exc)
                # Its write-log row and the job's in-flight record are settled too: a record left in
                # flight would count as a POST and stop every later pass.
                await self._stored(item, NOT_SENT)
                return None
            except (soap.CucmFault, soap.CucmAuthError, soap.CucmForbidden) as exc:
                await self._not_done(item, exc, self.clock() - started, **lists)
                return None
            except Exception as exc:  # maybe done
                await self._maybe_phone(prepared, exc, self.clock() - started, column)
                return None
            seconds = self.clock() - started
            try:
                after, listed = await self._phone_after(prepared, column)
            except Exception as exc:
                reason = f"the read-back failed ({_error(exc)})"
                self.stop(UNCHECKED, f"{item.op} {item.subject} written, not checked: {reason}")
                await self._settle(ItemResult(item, UNCHECKED, reason, str(exc), seconds, **lists))
                return None
            problem = after_problem(prepared.new, after, listed)
            if problem is not None:
                reason = f"read back: {problem}"
                self.stop(DIFFERS, f"{item.op} {item.subject} {reason}")
                await self._settle(ItemResult(item, DIFFERS, reason, "", seconds, phone_after=listed, **lists))
                return None
        await self._file_update(item, {"outcome": WAITING, "after": _entries(listed)}, "once checked")
        return ItemResult(item, DONE, prepared.summary or prepared.counts, "", seconds, phone_after=listed, **lists)

    async def _maybe_phone(self, prepared: PreparedPhone, exc: Exception, seconds: float, column: str) -> None:
        """A phone's updatePhone that may have been done: one read-back, still under the lock,
        tells done (as sent), not done (as before, with the same row pkids: every updatePhone
        creates the rows again) or unknown; then the run stops (3.7; the job brakes)."""
        item = prepared.item
        listed = None
        try:
            after, listed = await self._phone_after(prepared, column)
        except Exception as error:
            verdict = f"unknown: the read-back failed ({_error(error)})"
        else:
            if after_problem(prepared.new, after, listed) is None:
                verdict = "done: read back as sent"
            elif after == prepared.read and listed == prepared.entries:
                verdict = "not done: read back as before"
            else:
                verdict = "unknown: read back neither as sent nor as before"
        self.stop(MAYBE_DONE, f"{item.op} {item.subject} maybe done ({verdict})")
        await self._settle(ItemResult(item, MAYBE_DONE, f"{_error(exc)}, never sent again; {verdict}", str(exc),
                                      seconds, phone_before=prepared.entries, phone_sent=prepared.new,
                                      phone_after=listed))

    # ----- The removals (3.4 step 5) -----

    async def apply_removals(self, selection: Selection) -> None:
        """The selection's service removals, last: after the phones, whose writes unsubscribed
        their rows (select takes a removal only when all its rows go in the same run).
        should_stop() is asked before each removal, and again under the write lock."""
        for removal in selection.removals:
            if await self.stop_asked():
                break
            await self._remove(removal)

    async def _remove(self, removal: Removal) -> None:
        """One removal (3.4 step 5): under the write lock, a fresh count of all the service's rows
        (any device, Service URL buttons and Autogenerated Profiles included). At zero rows,
        removeIpPhoneServices, one attempt, then a read by pkid, which must find it gone. Else it
        is not removed: "N subscriptions remain", for a later run or pass. The engine never relies
        on CUCM deleting the rows with the service (what it does then was never tried). A
        maybe-done removal is read back once, then the run stops."""
        service = removal.service
        item = WriteItem(REMOVE, number=service.number, service=service.uuid)
        try:
            count, query = service_rows_query(service.uuid), service_query(service.uuid)
        except ValueError as exc:
            self._bug(item, exc)
            return
        if not self._first_write(item, f"service {service.uuid}"):
            return
        async with self.write_lock:
            if await self.stop_asked():
                return
            try:
                rows = parse_service_rows(await self.axl.sql(count, sleep=self.sleep))
            except Exception as exc:
                self._read_failed(item, "the count of its subscription rows", exc)
                return
            if rows:
                remain = plural("1 subscription remains", "{n} subscriptions remain", rows).format(n=rows)
                self._held(Hold(REMAIN, f"{remain}: it is removed once it has none", service=service.uuid))
                return
            if await self.stop_asked():  # a Stop that came during the count: nothing is sent
                return
            if not await self._before_post(item, _service_record(item, {}, service)):
                return
            started = self.clock()
            try:
                await self.axl.remove_phone_service(service.uuid, resend=False)
            except (soap.CucmFault, soap.CucmAuthError, soap.CucmForbidden) as exc:
                await self._not_done(item, exc, self.clock() - started)
                return
            except Exception as exc:  # maybe done
                await self._maybe_removed(item, service, exc, self.clock() - started, query)
                return
            await self._removed(item, service, self.clock() - started, query)

    async def _removed(self, item: WriteItem, service: PhoneService, seconds: float, query: str) -> None:
        """A removal CUCM took, read back by pkid under the same lock: the service must be gone. A
        read-back that fails leaves it "written, not checked"; a service still there is a surprise.
        Either stops the run."""
        try:
            found = parse_services(await self.axl.sql(query, sleep=self.sleep))
        except Exception as exc:
            reason = f"the read-back failed ({_error(exc)})"
            self.stop(UNCHECKED, f"{item.op} {item.subject} written, not checked: {reason}")
            await self._settle(ItemResult(item, UNCHECKED, reason, str(exc), seconds, before=service))
            return
        if found:
            reason = "read back: the service is still there"
            self.stop(DIFFERS, f"{item.op} {item.subject} {reason}")
            await self._settle(ItemResult(item, DIFFERS, reason, "", seconds, before=service, after=found[0]))
            return
        await self._settle(ItemResult(item, DONE, "", "", seconds, before=service))

    async def _maybe_removed(self, item: WriteItem, service: PhoneService, exc: Exception, seconds: float,
                             query: str) -> None:
        """One read by pkid tells done (gone), not done (still there) or unknown; then the run
        stops (3.7; the job brakes)."""
        found: tuple[PhoneService, ...] = ()
        try:
            found = parse_services(await self.axl.sql(query, sleep=self.sleep))
        except Exception as error:
            verdict = f"unknown: the read-back failed ({_error(error)})"
        else:
            verdict = "not done: the service is still there" if found else "done: the service is gone"
        self.stop(MAYBE_DONE, f"{item.op} {item.subject} maybe done ({verdict})")
        await self._settle(ItemResult(item, MAYBE_DONE, f"{_error(exc)}, never sent again; {verdict}", str(exc),
                                      seconds, before=service, after=found[0] if found else None))


async def apply_selection(
    axl: AxlClient,
    ris: risport.RisClient,
    selection: Selection,
    read: PlanRead,
    *,
    write_lock: AbstractAsyncContextManager[Any],
    **kw: Any,
) -> Report:
    """The entry point of the command line's apply and of the job's pass: one Run of the
    selection (Run.apply), with everything it takes injected: the write lock, should_stop,
    on_write, report, actor, sleep, clock, pause, pace, budget, registered_lately,
    unverified_max and run_file (see Run)."""
    return await Run(axl, write_lock, ris=ris, **kw).apply(selection, read)
