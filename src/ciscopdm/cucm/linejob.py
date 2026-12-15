"""The line services job (the design notes, 3.17 to 3.19).

The job writes the line services' plan (cucm/lineservices.py) to CUCM by itself, pass after pass,
through the engine (cucm/lineapply.py), once an admin has clicked Start Processing on System >
Directory Sync Jobs (CUCM's Job Scheduler: web/linejob.py). Activate Selected there runs one pass now: while
the job is started, its next pass at once; while it is on hold, exactly one pass, which leaves it on
hold (Job.run_now, store.activate_line_job's run_once_at). Nobody reads its list before it writes,
so it holds more than a command-line run does, and stops itself (a brake) on a surprise. Each pass,
and each write a restart cut that the service's start settles, gets a row in the run history (a job
of System > Directory Sync Jobs, and its Job Results: run_result, run_counts; the command line adds its own
runs').

The first part decides those holds and builds every text the job stores, shows or logs about
them. Pure: nothing there reads CUCM, the database or the clock. The pass gives what it read (the
plan, the write log, line_hold's rows) and its times: wall times (time.time(), as the database
keeps them) for the write log and the holds, the job's monotonic clock for the 3-pass rule and the
pass schedule.

The last part is the job itself (Job): its loop, each pass on the engine, and the brake. A pass
takes the file lock, checks its gate, reads CUCM and the database afresh, counts the removals'
sightings, selects with the job's holds, writes with the engine, plans again from fresh reads to
check that its writes hold, and stores its summary (Job.turn).

- The per-phone limit (phone_limits): the job writes a phone at most N times
  (phones.line_writes_per_day, the running setting) since the later of the last Start and 24
  hours ago, counting the job's own writes; beyond, a line_hold row leaves the phone alone until
  the next Start. And never within WRITE_SPACING_SECONDS of the phone's last write by anyone
  (the job, `directory-sync apply` or `restore`): held for this pass. Every POST counts, one never
  checked included (a restart in between): its write-log row was committed before it.
- The holds until the next Start (start_holds): line_hold's rows, as lineapply.Hold for
  select(held=...): a SOAP fault (fault_hold), the per-phone limit, the rest of a model whose
  first phone waits for an admin's check (model_hold).
- The 3-pass rule (Sightings): a removal (an unsubscription, or a service removal) is
  written only once REMOVAL_PASSES successive passes plan it, each from its own fresh reads, the
  counted sightings at least SIGHTING_SECONDS apart on the job's monotonic clock, whatever the
  interval between passes (phones.line_sync_minutes). A pass that lacks a removal forgets it;
  Start, or a restart of Cisco PDM, forgets them all.
- The convergence check (convergence_problem): a change the pass wrote, checked and saw back
  that the plan made after the pass plans again is a bug (or a difference the after-check cannot
  see): the job brakes at its first occurrence.
- The hold and brake reasons. Each names devices, numbers, models and services, a service by the
  first 8 characters of its uuid only (lineapply.short), and is built from structured fields:
  never from LinePlan.held or LinePlan.reported, whose texts quote CUCM's service names (a
  directory's label, which can be a person's name), and never from a fault's whole text
  (lineapply.cut keeps its first words, before any quote).
- The Held Items of the Directory Sync Jobs page (3.19): one line that counts each kind (count_line),
  then at most HELD_ITEMS_MAX items: the holds that need a Start (line_hold's, read from the
  table itself), then the removals waiting, then this pass's holds, then CUCM's, then the devices
  left out on System > Phone Settings (group_of), each kind in its order, by device or number
  within it. A pass summary keeps its first items other than line_hold's (held_items) and the
  count of each of their kinds (kind_counts).
- When the next pass is due (chains, next_pass_at): the interval (phones.line_sync_minutes, the
  running setting: Job.interval) after the end of a pass,
  or at once after a pass that ended on its cap or on PASS_MAX_SECONDS and wrote, or held phones
  at write time (held_at_write: they took the first-of-model place or cap slots, and sent
  nothing). Passes chained at once count as one for the phones held at write time and the blind
  writes (carried_after, blind_count): those held stay held, so the chained pass selects
  others, and the chain writes UNVERIFIED_PER_PASS unregistered phones at most, until the next
  regular pass, which tries the held ones again. Whatever the interval, the blind writes stay
  UNVERIFIED_PER_PASS at most from the start of their count until BLIND_WINDOW_SECONDS after it,
  and a brake the database could not store is tried again BRAKE_RETRY_SECONDS at most after the
  turn before (Job._next_wait).
- A write a restart of Cisco PDM cut (cut_write, cut_verdict): settled from CUCM's fresh reads, a
  phone against the run file's before and sent lists, as the service starts, whatever the job's
  state (Job.run), or else by the next pass, before anything else.
- What the service keeps of the job (server.State): the installation a Start is made on and the
  check at service start (installation, install_problem; the heartbeat's part, heartbeat_problem,
  is also each turn's: clock_reason), the digest of the settings the planner and the selection
  read (line_settings), and the /health entry (health_entry).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ciscopdm import store
from ciscopdm.config import MAX_LINE_WRITES_PER_DAY, Config
from ciscopdm.cucm import lineapply, lineservices, risport, soap
from ciscopdm.cucm.axl import AxlClient, PhoneEntry
from ciscopdm.cucm.lineapply import (
    ADD,
    ASKED,
    BEFORE,
    DONE,
    FAULT,
    MAYBE_DONE,
    PARAMETER_COLUMNS_SQL,
    PHONE_WRITE,
    READ,
    REFUSED,
    REMOVE,
    RIS_BACKOFF_SECONDS,
    RIS_POLL_SECONDS,
    RIS_WAIT_SECONDS,
    UNREGISTERED,
    UNSUBSCRIBE,
    UPDATE,
    WRITTEN_OUTCOMES,
    Hold,
    HoldRead,
    ItemResult,
    PhoneRead,
    PlanRead,
    Report,
    RisBudget,
    Run,
    RunFile,
    Selection,
    Stop,
    WriteItem,
    after_problem,
    cut,
    description_query,
    entries_from,
    lock_path,
    parameter_column,
    parse_services,
    plan_pkids,
    read_holds,
    read_phone,
    read_run_file,
    runs_folder,
    select,
    short,
)
from ciscopdm.cucm.lineservices import Carriers, LinePlan, WantedService, plan_line_services, read_carriers, wanted_service
from ciscopdm.cucm.services import PhoneServices
from ciscopdm.cucm.services import load_services as read_services
from ciscopdm.filelock import FileLock, LockTaken
from ciscopdm.plural import plural
from ciscopdm.store import LineHold, LineInFlight, LineJob, LinePass, LineRun, LineWrite, Store, StoreError

JOB = "job"  # the write log's actor for the job's own writes: the per-phone limit counts those only

# The pass schedule (3.17), on the job's monotonic clock. The interval from the end of one pass to
# the start of the next is a setting (phones.line_sync_minutes: Job.interval); these are not, and
# stay the same whatever it is (as do WRITE_SPACING_SECONDS and HEARTBEAT_MAX_SECONDS below).
SIGHTING_SECONDS = 600  # between two counted sightings of a removal (the 3-pass rule: 20 minutes at least)
PASS_MAX_SECONDS = 900  # a pass ends, before a new item, this long after its reads began
# The blind writes (lineapply.UNVERIFIED_PER_PASS phones RisPort does not show registered): at most
# that many from the start of a count until this long after it (blind_count), so a short interval
# never writes 3 phones of a site down every minute: 3 every 10 minutes at most, as the default
# interval allowed.
BLIND_WINDOW_SECONDS = 600
# A brake the database could not store is tried again at each turn (_turn): the turn after one comes
# this long at most after it, whatever the interval, so a long interval never leaves it unstored longer.
BRAKE_RETRY_SECONDS = 600

# The per-phone limit (3.18), on the write log's wall times.
DAY_SECONDS = 86400  # N counts the job's writes of a phone in the last 24 hours (since the last Start at most)
WRITE_SPACING_SECONDS = 3600  # the job writes a phone this long at least after its last write by anyone
# So no setting of phones.line_writes_per_day can allow more writes than fit in a day.
assert DAY_SECONDS // WRITE_SPACING_SECONDS == MAX_LINE_WRITES_PER_DAY
# A write-log row whose POST was never sent (on_write told so) restarted nothing: it counts for neither rule.
UNSENT = (lineapply.NOT_SENT,)

REMOVAL_PASSES = 3  # a removal is written at its 3rd counted sighting
FAULTS_BRAKE = 3  # the 3rd SOAP fault since the last Start brakes (counted from line_hold's fault rows)
CRASH_WINDOW_SECONDS = DAY_SECONDS  # a 2nd in-flight record left by a crash within this time brakes
HELD_ITEMS_MAX = store.LINE_HELD_MAX  # the held items a page or a pass summary lists
# At service start, a Started job whose loop last turned longer ago than this comes up Stopped (3.18).
HEARTBEAT_MAX_SECONDS = DAY_SECONDS

# The write log's outcome of a write a restart of Cisco PDM cut (3.18), once the next pass settled it:
# DONE (found as sent; an add found by its description), or one of these. Each still counts for the
# per-phone limit and the spacing: only NOT_SENT does not.
NOT_DONE = "not done"  # a phone found as before its write
SETTLED = "settled after a restart"  # a service update or removal: the pass's fresh plan settles it
NOT_SETTLED = "not settled after a restart"  # it does not settle: the job brakes, and the record is cleared

# Hold.kind of the job's own holds (select's and the engine's are lineapply's).
# Until the next Start: one line_hold row each (store.LINE_HOLD_KINDS, line_hold_fields).
FAULTED = "SOAP fault"  # an item (a phone, or a service add, update or removal) CUCM answered with a fault
LIMIT = "per-phone limit"  # a phone the job wrote N times in 24 hours
MODEL_WAITS = "model waiting for its check"  # the rest of a model whose first phone was written
# For this pass.
SPACED = "written less than 60 minutes ago"
OTHER_HOST = "service on another host"  # a number whose own service points to another host: held with its phones
# Removals not yet planned by REMOVAL_PASSES passes.
REMOVAL_WAITING = "removal waiting"
# Shown only: they keep nothing out.
KEPT_EXTRA = "extra service kept for its Service URL buttons"

_STORED = {FAULTED: store.LINE_HOLD_FAULT, LIMIT: store.LINE_HOLD_LIMIT, MODEL_WAITS: store.LINE_HOLD_MODEL}
_FROM_STORED = {stored: kind for kind, stored in _STORED.items()}
assert set(_FROM_STORED) == set(store.LINE_HOLD_KINDS)

# The groups of Held Items (3.19), in the page's order, each with its kinds in their order. A kind
# not listed (one a later version adds) is CUCM's, after the listed ones.
UNTIL_START = "Until the next Start"  # line_hold's rows: only a Start releases them
REMOVALS = "removals waiting"  # the 3-pass rule
THIS_PASS = "this pass"  # what the next passes may write: they come back, or go, by themselves
CUCM = "CUCM's"  # what comes back at every pass until someone changes CUCM
# phones.line_services_excluded: what comes back at every pass until an admin changes that setting
# (and restarts Cisco PDM). Last: an admin's own choice, which needs no attention.
SETTING = lineapply.LEFT_OUT
_ORDER: dict[str, tuple[str, ...]] = {
    UNTIL_START: (LIMIT, FAULTED, MODEL_WAITS),
    REMOVALS: (REMOVAL_WAITING,),
    THIS_PASS: (SPACED, UNREGISTERED, OTHER_HOST, lineapply.CHANGED, lineapply.UNREADABLE, lineapply.AS_WANTED,
                lineapply.SERVICE_WAITS, lineapply.REMAIN, lineapply.NOT_READ, lineapply.RENAMED,
                lineapply.NEEDS_UPDATE),
    CUCM: (lineapply.PARAMETERS, lineapply.EM_LOGIN, lineapply.BUTTONS, lineapply.PROFILE, lineapply.NOT_DESK_PHONE,
           lineapply.STALE, lineapply.UPDATE_SUBSCRIBED, KEPT_EXTRA, lineapply.NOT_PHONE, lineapply.NO_MODEL,
           lineapply.ENTRY, lineapply.DUPLICATE, lineapply.DESCRIBED, lineapply.NO_PKID, lineapply.BODY,
           lineapply.EMPTY_LIST),
    SETTING: (lineapply.LEFT_OUT,),
}
GROUPS = tuple(_ORDER)
_GROUP = {kind: group for group, kinds in _ORDER.items() for kind in kinds}
assert len(_GROUP) == sum(map(len, _ORDER.values()))  # each kind in one group, once

# The brakes whose reason is a fixed text (3.18).
PAUSED = ("a CUCM job is paused or stopped (CUCM refused Cisco PDM's password?): fix it on CUCM Settings and "
          "restart Cisco PDM, then Start")
CRASHED_TWICE = "Cisco PDM restarted during a write twice in 24 hours"


def group_of(kind: str) -> str:
    """The Held Items group of a hold's kind (3.19): UNTIL_START, REMOVALS, THIS_PASS, CUCM or
    SETTING."""
    return _GROUP.get(kind, CUCM)


# ----- The holds until the next Start (line_hold) ----------------------------------------------


def hold_of(item: LineHold) -> Hold:
    """A held item as lineapply.Hold: a line_hold row's, its kind made the job's (FAULTED, LIMIT,
    MODEL_WAITS), or a pass summary's, as kept. As select(held=...) takes it: the device, else the
    model, else the number, else the service says what it keeps out."""
    return Hold(_FROM_STORED.get(item.kind, item.kind), item.reason, device=item.device, number=item.number,
                service=item.service, model=item.model, protocol=item.protocol)


def start_holds(rows: Iterable[LineHold]) -> tuple[Hold, ...]:
    """line_hold's rows (store.line_holds) as the holds a pass gives select(held=...): each keeps
    its item out until the next Start deletes it."""
    return tuple(hold_of(r) for r in rows)


def line_hold_fields(hold: Hold) -> dict[str, Any]:
    """What store.add_line_hold takes for one of the job's holds until the next Start (FAULTED,
    LIMIT, MODEL_WAITS); ValueError for any other kind, which is never stored."""
    if hold.kind not in _STORED:
        raise ValueError(f"not a hold until the next Start: {hold.kind!r}")
    return {"kind": _STORED[hold.kind], "reason": hold.reason, "device": hold.device, "number": hold.number,
            "service": hold.service, "model": hold.model, "protocol": hold.protocol}


def item_of(hold: Hold, at: float) -> LineHold:
    """A hold as a pass summary keeps it (LinePass.items), with since when (time.time())."""
    return LineHold(hold.kind, hold.reason, at, device=hold.device, number=hold.number, service=hold.service,
                    model=hold.model, protocol=hold.protocol)


def item_line(item: LineHold) -> str:
    """A held item in one line, as the page lists it: "SEP…: written 2 times in 24 hours (…)"."""
    return hold_of(item).line()


_WHAT = {PHONE_WRITE: "its write", ADD: "its service add", UPDATE: "its update", REMOVE: "its removal"}


def fault_hold(result: ItemResult) -> Hold:
    """The hold until the next Start of a write CUCM answered with a SOAP fault (3.18): the phone,
    the number of an add (with its phones), or the service of an update (select holds its number
    with it) or of a removal. After Start it is tried once more. The reason keeps the fault's first
    words only (cut: a fault can quote a value sent, such as a copy name)."""
    item = result.item
    if result.outcome != FAULT or item.op not in _WHAT:
        raise ValueError(f"not a SOAP fault on a write: {result.outcome!r}, {item.op!r}")
    words = cut(result.detail) or cut(result.reason) or "no text"
    what = _WHAT[item.op] + (f" for {item.number}" if item.op in (UPDATE, REMOVE) and item.number else "")
    reason = f"{what} got a SOAP fault ({words}): tried once more after the next Start"
    if item.op == PHONE_WRITE and item.device:
        return Hold(FAULTED, reason, device=item.device)
    if item.op == ADD and item.number:
        return Hold(FAULTED, reason, number=item.number)
    if item.op in (UPDATE, REMOVE) and item.service:
        return Hold(FAULTED, reason, service=item.service)
    raise ValueError(f"a fault on {item.op} names nothing to hold")


def model_hold(selection: Selection, results: Iterable[ItemResult]) -> Hold | None:
    """The hold until the next Start of the rest of a model (3.6): the pass wrote the first phone
    of a model and protocol not tried yet, done and checked, so a person checks its screen before
    the job writes another one. None when the selection had no first phone, or it was not done
    (held or faulted: the next pass tries a first phone again; not seen back: the job brakes)."""
    if selection.first is None:
        return None
    phone = next((p for p in selection.phones if p.key == selection.first.upper()), None)
    if phone is None:
        return None
    if not any(r.item.op == PHONE_WRITE and (r.item.device or "").upper() == phone.key and r.outcome == DONE
               for r in results):
        return None
    return first_phone_hold(phone.device, phone.model, phone.protocol)


def first_phone_hold(device: str, model: str, protocol: str) -> Hold:
    """The hold until the next Start of the rest of a model and protocol whose first phone, `device`,
    was written (model_hold, and a write a restart cut found done). Its reason names the first
    phone, since the hold names the model only (a device would keep out that phone alone)."""
    return Hold(MODEL_WAITS, f"first phone written: {device}; check its screen, then Start (the rest of the model "
                             "waits until then)", model=model, protocol=protocol)


def faults_since_start(rows: Iterable[LineHold]) -> int:
    """The SOAP faults since the last Start: line_hold's fault rows (Start deletes them all), so
    the count is not lost when the write log is pruned."""
    return sum(1 for r in rows if r.kind == store.LINE_HOLD_FAULT)


def fault_brake(rows: Iterable[LineHold]) -> str | None:
    """The brake's reason at the FAULTS_BRAKE-th SOAP fault since the last Start (3.18), else None."""
    faults = sorted((r for r in rows if r.kind == store.LINE_HOLD_FAULT), key=lambda r: r.at)
    if len(faults) < FAULTS_BRAKE:
        return None
    return (f"{len(faults)} SOAP faults since the last Start, the last on {hold_of(faults[-1]).subject}: see Held "
            "Items, then Start")


# ----- The per-phone limit ---------------------------------------------------------------------


def planned_devices(plan: LinePlan) -> tuple[str, ...]:
    """The devices the plan writes, as it spells them, one each, by name: those the per-phone
    limit is checked for ("the plan wants it again")."""
    found: dict[str, str] = {}
    for c in (*plan.subscribe, *plan.unsubscribe, *plan.rewrite, *(d for r in plan.remove for d in r.devices)):
        found.setdefault(c.key, c.device)
    return tuple(found[key] for key in sorted(found))


def _phone_writes(writes: Iterable[LineWrite]) -> dict[str, list[LineWrite]]:
    """The write log's phone writes that were sent (or may have been), by device in upper case."""
    found: dict[str, list[LineWrite]] = defaultdict(list)
    for w in writes:
        if w.op == PHONE_WRITE and w.device and w.outcome not in UNSENT:
            found[w.device.upper()].append(w)
    return found


def limit_reason(count: int) -> str:
    times = plural("1 time", "{n} times", count).format(n=count)
    return (f"written {times} in 24 hours (the limit on System > Phone Settings): something undoes Cisco PDM's "
            "writes (Self Care, a change in CUCM, a directory renamed again, or a bug)")


def spacing_reason(ago: float, actor: str) -> str:
    minutes = max(0, int(ago // 60))
    when = "less than a minute" if minutes == 0 else plural("1 minute", "{n} minutes", minutes).format(n=minutes)
    by = "" if actor == JOB else " from the command line"  # never the OS user's name: a reason is shown
    return (f"written {when} ago{by}: waits ({WRITE_SPACING_SECONDS // 60} minutes at least between two writes of "
            "a phone)")


@dataclass(frozen=True)
class PhoneLimits:
    """What the per-phone limit holds in a pass (phone_limits)."""

    limited: tuple[Hold, ...] = ()  # new holds until the next Start: one line_hold row each (line_hold_fields)
    spaced: tuple[Hold, ...] = ()  # held for this pass: written less than WRITE_SPACING_SECONDS ago


def phone_limits(
    devices: Iterable[str],
    writes: Iterable[LineWrite],
    *,
    n: int,
    now: float,
    started_at: float | None,
    held: Iterable[LineHold] = (),
) -> PhoneLimits:
    """The per-phone limit for the devices a plan writes (planned_devices), from the write log's
    rows of the last 24 hours (store.line_writes) and line_hold's rows (`held`). Pure.

    - A phone the job wrote `n` times or more (actor JOB) since the later of `started_at` (the
      last Start) and 24 hours ago, which the plan wants again, is left alone until the next
      Start: a new LIMIT hold, for line_hold. It stays after those writes are 24 hours old, and is
      never made twice (a LIMIT row of that device exists already: it holds the phone). A Start
      later than `now` (the clock stepped back since: the writes after it may have earlier times)
      tells nothing: every job write of the last 24 hours counts then, the safe side.
    - Else a phone written less than WRITE_SPACING_SECONDS ago, by anyone (the job, a command
      line run: they count for the spacing only), is held for this pass. A row written later
      than `now` (the clock stepped back) holds it too: the safe side.

    Every row counts whatever its outcome (in flight, done, fault, maybe done, settled after a
    restart), except one never sent (UNSENT). `now` is wall time, as the write log's."""
    if n < 1:
        raise ValueError("the per-phone limit allows 1 write a day at least")
    already = {r.device.upper() for r in held if r.kind == store.LINE_HOLD_LIMIT and r.device}
    by_device = _phone_writes(writes)
    since = now - DAY_SECONDS
    if started_at is not None and started_at <= now:
        since = max(started_at, since)
    limited: list[Hold] = []
    spaced: list[Hold] = []
    seen: set[str] = set()
    for device in devices:
        key = device.upper()
        if key in seen or key in already:
            continue
        seen.add(key)
        rows = by_device.get(key, [])
        count = sum(1 for w in rows if w.actor == JOB and w.at >= since)
        if count >= n:
            limited.append(Hold(LIMIT, limit_reason(count), device=device))
            continue
        recent = [w for w in rows if now - w.at < WRITE_SPACING_SECONDS]
        if recent:
            last = max(recent, key=lambda w: (w.at, w.id))
            spaced.append(Hold(SPACED, spacing_reason(now - last.at, last.actor), device=device))
    return PhoneLimits(tuple(limited), tuple(spaced))


@dataclass(frozen=True)
class WrittenPhone:
    """A phone the job wrote in the last 24 hours (the page's Phones Written in 24 Hours)."""

    device: str  # as its last write names it
    writes: int  # the job's writes of it in the last 24 hours
    last: float  # the time of the last one


def written_phones(writes: Iterable[LineWrite], *, now: float) -> tuple[WrittenPhone, ...]:
    """The phones the job wrote in the last 24 hours, newest first, counted as the per-phone
    limit counts them (a write never sent is not one)."""
    found: dict[str, WrittenPhone] = {}
    for key, rows in _phone_writes(writes).items():
        mine = [w for w in rows if w.actor == JOB and w.at >= now - DAY_SECONDS]
        if mine:
            last = max(mine, key=lambda w: (w.at, w.id))
            found[key] = WrittenPhone(last.device or key, len(mine), last.at)
    return tuple(sorted(found.values(), key=lambda p: (-p.last, p.device.upper())))


# ----- The 3-pass rule for removals --------------------------------------------------------------


@dataclass(frozen=True)
class RemovalKey:
    """A removal as the 3-pass rule knows it (3.18): an unsubscription by its device (in upper
    case) and its service's uuid; a service removal by its service's uuid alone."""

    service: str
    device: str | None = None


@dataclass(frozen=True)
class PlannedRemoval:
    """A removal a plan has: an unsubscription (a phone that lost the line, a row of a service to
    remove, a duplicate's row), or a service removal (an own service no line uses any more, or a
    second one of Cisco PDM's for its number)."""

    key: RemovalKey
    number: str | None
    device: str | None = None  # an unsubscription's device, as the plan spells it
    extra: bool = False  # a service removal of a second service of Cisco PDM's for its number

    @property
    def hold_subject(self) -> dict[str, str | None]:
        """What its hold names, as select(held=...) reads it: an unsubscription its device (the
        phone waits whole: all its changes later go in one write); a service removal its service,
        never its number (that would keep the number's kept service out too)."""
        if self.device:
            return {"device": self.device, "number": self.number, "service": self.key.service}
        return {"service": self.key.service}


def planned_removals(plan: LinePlan) -> tuple[PlannedRemoval, ...]:
    """Every removal of the plan, one per key, each of which waits for its passes: its
    unsubscriptions (LinePlan.unsubscribe, a duplicate's list rows among them, and the rows of
    each service removal), by device, then its service removals (an EXTRA duplicate's too)."""
    found: dict[RemovalKey, PlannedRemoval] = {}
    for c in (*plan.unsubscribe, *(d for r in plan.remove for d in r.devices)):
        key = RemovalKey(c.service or "", c.key)
        found.setdefault(key, PlannedRemoval(key, c.number, c.device))
    for r in plan.remove:
        key = RemovalKey(r.service.uuid)
        found.setdefault(key, PlannedRemoval(key, r.service.number, extra=r.reason == lineservices.EXTRA))
    return tuple(sorted(found.values(), key=lambda p: (p.device is None, (p.device or "").upper(), p.key.service)))


def removal_keys(plan: LinePlan) -> tuple[RemovalKey, ...]:
    """What Sightings.see takes from a pass's plan."""
    return tuple(r.key for r in planned_removals(plan))


@dataclass(frozen=True)
class Sighting:
    count: int  # the sightings counted, each at least SIGHTING_SECONDS after the one before
    last: float  # the job's monotonic time of the last counted one
    since: float | None = None  # the wall time of the first (Held Items' "since when")


class Sightings:
    """The 3-pass rule's memory (3.18): for each removal the passes plan, how many passes
    saw it, and when the last counted one did. Kept in memory only: a restart of Cisco PDM makes a
    new one, and a Start clears it, so a removal then waits for REMOVAL_PASSES new sightings (the
    safe side).

    A pass calls see() once, with its plan's removals (removal_keys), only once every read of the
    pass succeeded: a pass whose reads fail changes nothing. One with nothing to do calls it with
    none, and so forgets them all."""

    def __init__(self) -> None:
        self._seen: dict[RemovalKey, Sighting] = {}

    def see(self, keys: Iterable[RemovalKey], now: float, wall: float | None = None) -> None:
        """One pass's plan: each removal in it that has no sighting yet gets its first, and one
        whose last counted sighting is at least SIGHTING_SECONDS old (`now`: the job's monotonic
        clock) one more; the others keep their count, so passes chained at once, or coming at a
        shorter interval (phones.line_sync_minutes), never hurry a removal. Every removal the plan
        lacks is forgotten, chained pass or not: a line, a mask or a number back in between costs
        nothing. `wall`: the time.time() of the pass, kept with a first sighting."""
        seen: dict[RemovalKey, Sighting] = {}
        for key in dict.fromkeys(keys):
            old = self._seen.get(key)
            if old is None:
                seen[key] = Sighting(1, now, wall)
            elif now - old.last >= SIGHTING_SECONDS:
                seen[key] = Sighting(old.count + 1, now, old.since)
            else:
                seen[key] = old
        self._seen = seen

    def get(self, key: RemovalKey) -> Sighting | None:
        return self._seen.get(key)

    def count(self, key: RemovalKey) -> int:
        found = self._seen.get(key)
        return 0 if found is None else found.count

    def clear(self) -> None:
        """Start: every removal waits for REMOVAL_PASSES new sightings."""
        self._seen = {}

    def __len__(self) -> int:
        return len(self._seen)


@dataclass(frozen=True)
class WaitingRemoval:
    """A removal the plan has, seen in fewer than REMOVAL_PASSES passes: held, with its phone."""

    removal: PlannedRemoval
    seen: int  # its counted sightings (0: the pass did not count it: held all the same)
    since: float | None  # the wall time of its first sighting

    @property
    def hold(self) -> Hold:
        removal, passes = self.removal, f"seen in {self.seen} of {REMOVAL_PASSES} passes"
        if removal.device:
            reason = f"unsubscribe from {removal.number} (service {short(removal.key.service)}): {passes}"
        else:
            number = removal.number or "its number"
            why = (f"a second service of Cisco PDM's for {number}" if removal.extra
                   else f"no desk phone's line has {number} any more")
            reason = f"to remove ({why}): {passes}"
        return Hold(REMOVAL_WAITING, reason, **removal.hold_subject)


def waiting_removals(plan: LinePlan, sightings: Sightings) -> tuple[WaitingRemoval, ...]:
    """The plan's removals seen in fewer than REMOVAL_PASSES passes (after Sightings.see for this
    pass). Their holds keep out, for select: an unsubscription's phone whole, so a phone with a
    waiting removal and a rename gets both in one write at its 3rd pass; a service removal with
    every phone that has one of its rows (select's rule for a service hold). A removal never seen
    (see not called) waits too: the safe side."""
    found = []
    for removal in planned_removals(plan):
        sighting = sightings.get(removal.key)
        seen = 0 if sighting is None else sighting.count
        if seen < REMOVAL_PASSES:
            found.append(WaitingRemoval(removal, seen, None if sighting is None else sighting.since))
    return tuple(found)


# ----- The holds a pass makes, and those it only shows -------------------------------------------


def other_host_holds(plan: LinePlan) -> tuple[Hold, ...]:
    """A number whose own service points to another host than web.phone_base_url (another Cisco
    PDM, or a changed base URL) is held with its phones, for this pass (3.6)."""
    found = []
    for service in plan.other_host:
        reason = (f"its service {short(service.uuid)} points to another host than web.phone_base_url (another Cisco "
                  "PDM, or a changed base URL?): held with its phones")
        if service.number:
            found.append(Hold(OTHER_HOST, reason, number=service.number, service=service.uuid))
        else:
            found.append(Hold(OTHER_HOST, reason, service=service.uuid))
    return tuple(found)


def kept_extra_holds(plan: LinePlan) -> tuple[Hold, ...]:
    """CUCM's: a second own service kept for its Service URL buttons (LinePlan.kept_extras), named
    by uuid; the planner's note on it quotes its name. Shown only: it keeps nothing out (its list
    rows are unsubscriptions of their own), so it is never given to select."""
    found = []
    for extra in plan.kept_extras:
        buttons = plural("1 Service URL button uses it (bind it", "{n} Service URL buttons use it (bind them",
                         extra.buttons).format(n=extra.buttons)
        found.append(Hold(KEPT_EXTRA, f"a second service of Cisco PDM's for {extra.number}, kept: {buttons} to "
                                      f"service {short(extra.kept)} in CUCM first)", service=extra.service))
    return tuple(found)


@dataclass(frozen=True)
class JobHolds:
    """The job's own holds for one pass (job_holds)."""

    start: tuple[Hold, ...] = ()  # line_hold's rows, until the next Start
    limited: tuple[Hold, ...] = ()  # new per-phone limit holds: to store in line_hold (line_hold_fields)
    spaced: tuple[Hold, ...] = ()  # written less than WRITE_SPACING_SECONDS ago
    waiting: tuple[WaitingRemoval, ...] = ()
    other_host: tuple[Hold, ...] = ()
    carried: tuple[Hold, ...] = ()  # phones held at write time in the chained passes before (carried_after)

    @property
    def held(self) -> tuple[Hold, ...]:
        """What the pass gives select(held=...)."""
        return tuple(dict.fromkeys((*self.start, *self.limited, *self.spaced, *(w.hold for w in self.waiting),
                                    *self.other_host, *self.carried)))

    @property
    def since(self) -> dict[Hold, float]:
        """Since when each waiting removal waits (its first sighting): what held_items takes."""
        return {w.hold: w.since for w in self.waiting if w.since is not None}


def job_holds(
    plan: LinePlan,
    sightings: Sightings,
    *,
    line_holds: Iterable[LineHold],
    writes: Iterable[LineWrite],
    n: int,
    now: float,
    started_at: float | None,
    carried: Iterable[Hold] = (),
) -> JobHolds:
    """Every hold of the job for a pass, from its plan, its sightings (Sightings.see already
    called for this plan), line_hold's rows, the write log and the running N (3.6, 3.18). Pure."""
    rows = tuple(line_holds)
    limits = phone_limits(planned_devices(plan), writes, n=n, now=now, started_at=started_at, held=rows)
    return JobHolds(start_holds(rows), limits.limited, limits.spaced, waiting_removals(plan, sightings),
                    other_host_holds(plan), tuple(carried))


# ----- Held Items (3.19) ---------------------------------------------------------------------------


def _rank(hold: Hold) -> tuple[int, int, str, str, str]:
    group = group_of(hold.kind)
    kinds = _ORDER[group]
    place = kinds.index(hold.kind) if hold.kind in kinds else len(kinds)
    return GROUPS.index(group), place, hold.kind, hold.subject.upper(), hold.reason


def ordered(holds: Iterable[Hold]) -> list[Hold]:
    """Holds once each, in Held Items' order: by group, by kind within it, by device or number."""
    return sorted(dict.fromkeys(holds), key=_rank)


def held_items(holds: Iterable[Hold], *, at: float, since: Mapping[Hold, float] | None = None,
               limit: int = HELD_ITEMS_MAX) -> tuple[LineHold, ...]:
    """A pass summary's held items (LinePass.items): its first `limit` holds other than those
    until the next Start (the page reads those from line_hold itself), once each, in Held Items'
    order, each since `at` (the pass's time.time()) or, for a waiting removal, its first
    sighting (`since`, JobHolds.since)."""
    since = since or {}
    found = [h for h in ordered(holds) if group_of(h.kind) != UNTIL_START]
    return tuple(item_of(h, since.get(h, at)) for h in found[:limit])


def kind_counts(holds: Iterable[Hold]) -> dict[str, int]:
    """A pass summary's count of each kind of hold (LinePass.kinds), all of them, once each, but
    those until the next Start (read from line_hold itself), in Held Items' order."""
    counts = Counter(h.kind for h in dict.fromkeys(holds) if group_of(h.kind) != UNTIL_START)
    return {kind: counts[kind] for kind in sorted(counts, key=lambda k: _rank(Hold(k, ""))[:3])}


def kind_label(kind: str, n: int | None = None) -> str:
    """A kind as the count line names it; the per-phone limit with N, the running setting."""
    if kind == LIMIT:
        return "at the per-phone limit" if n is None else "written " + plural(
            "1 time", "{n} times", n).format(n=n) + " in 24 hours"
    return kind


def count_line(line_holds: Iterable[LineHold], kinds: Mapping[str, int], *, n: int | None = None) -> str:
    """Held Items' first line (3.19), each group with its count of each kind: "Until the next
    Start: 3 (2 written 2 times in 24 hours, 1 SOAP fault); removals waiting: 5; this pass: 4 (…);
    CUCM's: 37 (…); left out on Phone Settings: 2". The holds until the next Start come from
    line_hold's rows; the others from the last pass summary's `kinds` (kind_counts). A group of
    one kind (the removals waiting, the devices left out) says its count alone."""
    counts: dict[str, Counter[str]] = {group: Counter() for group in GROUPS}
    for row in line_holds:
        counts[UNTIL_START][hold_of(row).kind] += 1
    for kind, count in kinds.items():
        if group_of(kind) != UNTIL_START:
            counts[group_of(kind)][kind] += count
    parts = []
    for group in GROUPS:
        found = counts[group]
        text = f"{group}: {sum(found.values())}"
        if found and len(_ORDER[group]) > 1:
            text += " (" + ", ".join(f"{found[k]} {kind_label(k, n)}"
                                     for k in sorted(found, key=lambda k: _rank(Hold(k, ""))[:3])) + ")"
        parts.append(text)
    return "; ".join(parts)


def page_items(line_holds: Iterable[LineHold], summary: store.LinePass | None, *,
               limit: int = HELD_ITEMS_MAX) -> tuple[tuple[LineHold, ...], int]:
    """Held Items' list (3.19): line_hold's rows first (their kinds made the job's), then the last
    pass summary's items, in Held Items' order, `limit` at most; and how many more there are (for
    more_line). So the phones left alone after N writes, the faults and the models waiting for
    their check, which only a Start releases, come before the holds that come back at every pass,
    however many of those there are."""
    start = [replace(r, kind=hold_of(r).kind) for r in line_holds]
    items = sorted([*start, *(summary.items if summary is not None else ())],
                   key=lambda i: (*_rank(hold_of(i)), i.at))
    total = len(start) + (sum(summary.kinds.values()) if summary is not None else 0)
    shown = tuple(items[:limit])
    return shown, max(0, total - len(shown))


def more_line(more: int) -> str | None:
    """Held Items' last line, after its HELD_ITEMS_MAX items: how many more, which its first line
    counts by kind (count_line). Not `directory-sync plan`: it reads CUCM's holds afresh, and cannot
    show the holds of the job's last pass (written less than 60 minutes ago, not registered...)."""
    return f"and {more} more, counted by kind on the first line" if more > 0 else None


# ----- The convergence check (3.17 step 5) ---------------------------------------------------------


def _copy_key(device: str, number: str, wanted: WantedService) -> tuple[str, ...]:
    # A subscription and a rewrite alike: the phone's entry for the number, with these names. A
    # wanted name that changed since (a label renamed during the pass) is a new change, not this one.
    return ("copy", device.upper(), number, wanted.name, wanted.ascii_name, wanted.url)


def convergence_problem(
    selection: Selection,
    results: Iterable[ItemResult],
    plan: LinePlan,
    *,
    labels: Mapping[str, str | None],
    phone_base_url: str,
) -> str | None:
    """The brake's reason when the plan made after the pass (from its fresh reads: `plan`, with
    the `labels` read for it) plans again a change the pass wrote as done and checked (DONE), else
    None (3.17 step 5, 3.18). A bug, or a difference the after-check cannot see (the planner's SQL
    view against getPhone): it is caught at its first occurrence, not after the per-phone limit
    has spent N restarts per phone. A change is the same when it does the same: a phone's entry
    for a number with the same names (a subscription or a rewrite), an unsubscription of the same
    service, an add of the same number, an update of the same service to the same names, the
    removal of the same service. A removal that waits (written by no pass) is in both plans and
    counts for nothing; so is a write not done and checked (it brakes, or is held, by itself)."""
    phones = {p.key: p for p in selection.phones}
    written: dict[tuple[str, ...], str] = {}  # change -> its subject
    for result in results:
        item = result.item
        if result.outcome != DONE:
            continue
        if item.op == PHONE_WRITE:
            phone = phones.get((item.device or "").upper())
            if phone is None:
                continue
            for op, c in phone.changes():
                key = (("unsubscribe", phone.key, c.service or "") if op == UNSUBSCRIBE
                       else _copy_key(phone.key, c.number, selection.wanted[c.number]))
                written[key] = phone.device
        elif item.op == ADD and item.number:
            written[("add", item.number)] = item.number
        elif item.op == UPDATE and item.service and item.number in selection.wanted:
            written[("update", item.service, selection.wanted[item.number])] = f"service {short(item.service)}"
        elif item.op == REMOVE and item.service:
            written[("remove", item.service)] = f"service {short(item.service)}"
    if not written:
        return None

    def wanted(number: str) -> WantedService:
        return wanted_service(number, labels.get(number), phone_base_url)

    planned: set[tuple[str, ...]] = set()
    for c in (*plan.subscribe, *plan.rewrite):
        planned.add(_copy_key(c.key, c.number, wanted(c.number)))
    for c in (*plan.unsubscribe, *(d for r in plan.remove for d in r.devices)):
        planned.add(("unsubscribe", c.key, c.service or ""))
    planned |= {("add", c.wanted.number) for c in plan.add}
    planned |= {("update", c.current.uuid, c.wanted) for c in plan.update if c.current is not None}
    planned |= {("remove", r.service.uuid) for r in plan.remove}
    again = sorted({subject for key, subject in written.items() if key in planned}, key=str.upper)
    if not again:
        return None
    more = f" (and {len(again) - 1} more)" if len(again) > 1 else ""
    return (f"Cisco PDM's plan does not converge on {again[0]}{more} (a bug): a change written and checked in the "
            "pass is planned again")


# ----- The brakes (3.18) -----------------------------------------------------------------------------


def brake_reason(stop: Stop | None) -> str | None:
    """The brake's reason for a run of the engine that stopped (Report.stopped), or None: the
    engine's reasons name devices, numbers and 8-character uuids only (lineapply.Stop), so the
    job stores, shows and logs them as they are. A run that did not stop, or that stopped because
    it was asked to (a Stop, a brake, the pass's time limit, the cap) or because a read before a
    write failed (nothing was sent for that item: the next pass comes at the interval), brakes
    nothing; every other stop is a surprise."""
    if stop is None or stop.kind in (ASKED, READ):
        return None
    return stop.reason


def error_words(exc: BaseException) -> str:
    """An exception in a few words, as the log, the page's Last Error and the brake keep it: its
    type and its first words (cut: never str(exc) in full, a CUCM fault can quote a copy name)."""
    words = cut(exc)
    return f"{type(exc).__name__}: {words}" if words else type(exc).__name__


def exception_reason(exc: BaseException) -> str:
    """The brake's reason for an exception not foreseen once the pass sent anything, or in a
    writing step (3.18)."""
    return f"an error not foreseen ({error_words(exc)}): see the journal, then Start"


def crashed_twice(previous: float | None, at: float) -> bool:
    """Whether the crash store.note_line_crash noted at service start (`at`: its in-flight record's
    write time, or for a record already counted at an earlier start, the loop's last turn before
    this stop) is the second within CRASH_WINDOW_SECONDS of the one before (`previous`): the job
    brakes with CRASHED_TWICE (3.18). A clock stepped back counts as within: the safe side."""
    return previous is not None and at - previous < CRASH_WINDOW_SECONDS


_CUT_WRITE = {PHONE_WRITE: "write", ADD: "service add", UPDATE: "service update", REMOVE: "service removal"}

# When a write a restart cut is settled (3.18, "Clear it at startup"), as
# `cisco-pdm check`, `directory-sync apply` and `restore`, and the page say it: as the service starts,
# whatever the job's state (Job._settle_at_start); while a command-line run held the file lock then
# (or CUCM refused Cisco PDM's password), at the next start, or by the first pass once started.
SETTLED_AT_START = ("Cisco PDM settles it when it starts, whatever the job's state (if it could not then: at its next "
                    "start, or the job's first pass once started)")


def unsettled_reason(record: LineInFlight, why: str) -> str:
    """The brake's reason when the write a restart of Cisco PDM cut does not settle (3.18); `why`
    is the settling's own words, which name nothing but lists and counts."""
    subject = " ".join(part for part in (record.device, record.number,
                                         f"service {short(record.service)}" if record.service else None) if part)
    what = _CUT_WRITE.get(record.op, record.op)
    return f"{subject or 'a write'}: its {what} cut by a restart of Cisco PDM does not settle ({why})"


# ----- A write a restart of Cisco PDM cut (3.18) -----------------------------------------------------------


def cut_write(doc: object, record: LineInFlight) -> Mapping[str, Any] | None:
    """The run file's record (RunFile.doc["writes"]) of the phone write a restart cut: the one
    write of that device in the file, whatever outcome the file got to (in flight, written and
    waiting for RisPort, or settled there and not in the database). None when the file holds
    none, or more than one (a run writes a phone once): the lists cannot be compared."""
    writes = doc.get("writes") if isinstance(doc, Mapping) else None
    key = (record.device or "").upper()
    if not key or not isinstance(writes, list):
        return None
    found = [w for w in writes if isinstance(w, Mapping) and w.get("op") == PHONE_WRITE
             and str(w.get("device") or "").upper() == key]
    return found[0] if len(found) == 1 else None


def cut_verdict(before: Sequence[PhoneEntry], sent: Sequence[PhoneEntry], read: PhoneRead | None,
                entries: Sequence[PhoneEntry], device: str) -> str | None:
    """What became of a phone write a restart cut (3.18), from a fresh getPhone (`entries`) and the
    SQL of 3.5 step 1 (`read`, by the run file's pkid), against the run file's before and sent
    lists, compared as the after-check compares them (after_problem: multisets of entries and of
    rows, no service parameter row): DONE as sent, NOT_DONE as before. None for anything else:
    another list, another device, no row, or both lists alike (nothing tells them apart): the job
    brakes. Pure."""
    if read is not None and read.name.upper() != device.upper():
        return None
    as_sent = after_problem(sent, read, entries) is None
    as_before = after_problem(before, read, entries) is None
    if as_sent == as_before:
        return None
    return DONE if as_sent else NOT_DONE


@dataclass(frozen=True)
class Settled:
    """What the settling of a write a restart cut found (Job._settle_in_flight)."""

    outcome: str | None  # the write log's outcome (DONE, NOT_DONE, SETTLED); None: it does not settle
    why: str  # what was found, in words that name nothing but lists, counts and 8-character uuids
    service: str | None = None  # an add adopted: its uuid
    first: tuple[str, str] | None = None  # a phone found done, of a model and protocol not tried yet
    back: bool = False  # and seen back on RisPort


# ----- When the next pass is due (3.17) ----------------------------------------------------------------


def held_at_write(report: Report, selection: Selection) -> tuple[Hold, ...]:
    """The phones the engine held at write time, with nothing sent for them (3.5: their SQL read,
    getPhone's list and its cross-checks, the new list, RisPort's read beyond the 3 unregistered
    phones a pass, a service write their number waits for): the report's holds other than the
    selection's, one per device, by name. Each took a place in the selection that select gave
    it: the first phone of a model not tried yet (the pass was cut to it), or cap slots. Pure."""
    selected = set(selection.held)
    found: dict[str, Hold] = {}
    for hold in report.held:
        if hold.device and hold not in selected:
            found.setdefault(hold.device.upper(), hold)
    return tuple(found[key] for key in sorted(found))


def chains(report: Report, selection: Selection, *, timed_out: bool = False, held: Sequence[Hold] = ()) -> bool:
    """Whether the next pass starts at once (3.17): the pass sent something (every result is a
    POST) and ended on its cap (writes left, with no stop) or on PASS_MAX_SECONDS (`timed_out`: its
    should_stop said so for the time limit; the run then stopped as ASKED). A pass that wrote
    nothing, or ended any other way, waits the full interval: a Stop, a brake, a read that failed,
    or the first phone of a model not tried yet written alone (`selection.first`: what it left is
    not the cap's). So do unregistered phones held beyond the 3 a pass when nothing is left: they
    are held, not left.

    Except a pass whose engine held phones at write time (`held`, held_at_write) with writes left
    and no stop (or one for its time limit), written or not: those phones took the place of the
    first phone of a model or cap slots, and the next pass, which holds them (carried_after),
    selects others; else the same phones would be selected, and held, pass after pass, and
    nothing else written ("Held items are not counted", 3.6). Each such chained pass holds one
    more phone at least, so a chain of them ends."""
    ended = report.stopped is None or (timed_out and report.stopped.kind == ASKED)
    if held and ended and report.left > 0:
        return True
    if not report.results:
        return False
    if timed_out:
        return ended
    return report.stopped is None and report.left > 0 and selection.first is None


def interval_seconds(cfg: Config) -> int:
    """The job's interval, from the end of one pass to the start of the next: phones.line_sync_minutes
    of `cfg` (the running setting: a value saved and not applied yet is not used), in seconds."""
    return cfg.phones.line_sync_minutes * 60


def next_pass_at(ended: float, *, chained: bool, interval: float) -> float:
    """When the next pass is due, on the job's monotonic clock: at once after a pass that chains,
    else `interval` seconds (interval_seconds) after the end of this one (a pass with nothing to
    do, or whose reads failed, included: never sooner). Start wakes the job at once, whatever
    this says."""
    if interval <= 0:
        raise ValueError("the job's interval is a positive number of seconds")
    return ended if chained else ended + interval


def wall_time(at: float, *, now: float, wall_now: float) -> float:
    """A time of the job's monotonic clock as time.time() gives it, for the database (next_pass_at:
    the page and `cisco-pdm check` are other processes)."""
    return wall_now + (at - now)


def carried_after(carried: Iterable[Hold], held: Iterable[Hold], *, chained: bool) -> tuple[Hold, ...]:
    """The phones the next pass holds before its selection: in a chain, those this pass (`held`,
    held_at_write) and the chained ones before it held at write time, unregistered phones beyond
    the 3 a pass (UNREGISTERED) among them, so that they take no cap slot, no first-of-model place
    and no RisPort read until the next regular pass, which tries them again; after a pass that
    does not chain, none. One per device, by name, each with its hold as made (its reason names
    devices and 8-character uuids only)."""
    if not chained:
        return ()
    found: dict[str, Hold] = {}
    for hold in (*carried, *held):
        if hold.device:
            found.setdefault(hold.device.upper(), hold)
    return tuple(found[key] for key in sorted(found))


def blind_count(spent: int, since: float | None, *, now: float, chain: bool, asked: bool = False) -> tuple[int, float]:
    """The blind writes a pass that begins at `now` (the job's monotonic clock) begins its Run from
    (Run(unverified=...)), and since when that count runs. `spent`: the phones RisPort did not show
    registered written since `since`, when the count began (the passes before: Run.unverified).

    - A pass chained at once after another (`chain`) goes on with the chain's count: passes chained
      after a cap, seconds long when they are mostly service adds, never lift the cap on blind
      writes (with a site down, they would write 3 of its phones a minute).
    - A pass of the job by itself goes on with it too until BLIND_WINDOW_SECONDS after the count
      began, whatever the interval (phones.line_sync_minutes): passes a minute apart write
      UNVERIFIED_PER_PASS such phones every 10 minutes at most, as passes at the default interval do
      (each of those begins 10 minutes at least after the count began: a new count).
    - A pass asked by Activate Selected (`asked`), and the first pass (`since` None: none yet, or a
      Start since), begin a new count: (0, now).

    The engine's hold text stays "at most 3": the cap is not lowered, its count goes on. Pure."""
    if spent < 0:
        raise ValueError("a count of phones written is never negative")
    if since is not None and (chain or (not asked and now - since < BLIND_WINDOW_SECONDS)):
        return spent, since
    return 0, now


# ----- The pass summary (3.17 step 5) --------------------------------------------------------------


def pass_summary(*, at: float, seconds: float, report: Report | None, holds: Iterable[Hold], waiting: int,
                 since: Mapping[Hold, float] | None = None) -> LinePass:
    """What line_job.last_pass keeps of a pass (3.19): its counts from the engine's report (None:
    the pass wrote nothing), the count of each kind of hold and its first held items other than
    line_hold's (held_items, kind_counts), the removals waiting, and the run file's name. Names
    devices, numbers, models and 8-character uuids only. Pure."""
    found = tuple(dict.fromkeys(holds))
    report = report or Report((), (), None, 0, None, 0.0)
    not_done = sum(1 for r in report.results if r.outcome in (FAULT, REFUSED))
    maybe = sum(1 for r in report.results if r.outcome == MAYBE_DONE)
    return LinePass(at=at, seconds=seconds, added=report.count(ADD), updated=report.count(UPDATE),
                    removed=report.count(REMOVE), written=report.count(PHONE_WRITE, *WRITTEN_OUTCOMES),
                    held=len(found), waiting=waiting, not_done=not_done, maybe_done=maybe, left=report.left,
                    kinds=kind_counts(found), items=held_items(found, at=at, since=since),
                    run_file=None if report.run_file is None else report.run_file.name)


# ----- The run history (migrations 16 to 18: System > Directory Sync Jobs' jobs) --------------------
#
# One row per pass of the job, per `directory-sync apply` and `restore` run, and per write a restart cut,
# settled as Cisco PDM starts. Each keeps when it was submitted (queued: its Submit Date Time, as CUCM's),
# launched and ended:
# - a pass of the job by itself: when it was scheduled (queued_at: the end of the pass before, or the
#   last Start when no pass ended since);
# - a pass asked by Activate Selected: when it was asked;
# - a command-line `apply` or `restore`: when the command started;
# - a write a restart cut, settled as Cisco PDM starts: when Cisco PDM started.
# Its Job Result Status, in CUCM's words:
SUCCESS, INCOMPLETE, STOPPED, BRAKED, FAILED = store.LINE_RUN_RESULTS
assert (SUCCESS, INCOMPLETE, STOPPED, BRAKED, FAILED) == ("Success", "Incomplete", "Stopped", "Braked", "Failed")
PASS, APPLY, RESTORE, SETTLE = store.LINE_RUN_KINDS
NOT_TAKEN_OUTCOMES = (FAULT, REFUSED, MAYBE_DONE)  # the writes a run's Number Of Records Failed counts


def run_result(report: Report | None, *, braked: bool = False, failed: bool = False, stopped: bool = False,
               timed_out: bool = False) -> str:
    """A run's Job Result Status: BRAKED (the job stopped itself during it), FAILED (it ended on an
    error before any write: its reads, or the database, failed), STOPPED (it stopped before its end:
    a Stop, a command-line run's stop on a surprise, a read before a write that failed; not the
    pass's time limit), INCOMPLETE (it ended with writes left for the next run or pass, or a write
    not done: a SOAP fault), else SUCCESS. Held items alone never make it incomplete: CUCM's come
    back at every pass. Pure."""
    if braked:
        return BRAKED
    if failed:
        return FAILED
    if stopped:
        return STOPPED
    if report is None:
        return SUCCESS
    if report.stopped is not None and not (timed_out and report.stopped.kind == ASKED):
        return STOPPED
    if report.left > 0 or any(r.outcome != DONE for r in report.results):
        return INCOMPLETE
    return SUCCESS


def run_counts(report: Report | None, held: int) -> tuple[int, int, int]:
    """A run's Number Of Records Processed (the writes CUCM took: done, and those whose check after
    failed), Failed (not done: a SOAP fault, a refusal; or maybe done) and Total (the writes
    attempted, plus the items held, plus the writes left for the next run or pass). Pure."""
    results = report.results if report is not None else ()
    processed = sum(1 for r in results if r.outcome in WRITTEN_OUTCOMES)
    failed = sum(1 for r in results if r.outcome in NOT_TAKEN_OUTCOMES)
    left = report.left if report is not None else 0
    return processed, failed, len(results) + max(0, held) + left


def queued_at(started_at: float | None, runs: Iterable[LineRun]) -> float | None:
    """When the job's next pass by itself was scheduled (its Submit Date Time): the end of the job's
    last pass in the run history (`runs`, newest first, as store.line_runs gives them; its launch
    for a row stored before migration 17), or the last Start (`started_at`) when no pass ended since.
    None when there is neither. A pass asked by Activate Selected is submitted when asked
    instead: not this. Pure."""
    last = next((run for run in runs if run.kind == PASS), None)
    end = None if last is None else (last.ended if last.ended is not None else last.at)
    found = [at for at in (started_at, end) if at is not None]
    return max(found) if found else None


@dataclass
class PassNote:
    """What a pass's row in the run history says, gathered as it goes (Job._pass)."""

    at: float  # when it began (time.time())
    who: str | None = None  # the admin who asked it now (Activate Selected)
    submitted: float | None = None  # when it was scheduled, or asked (None: not known, its launch shows)
    report: Report | None = None
    held: int = 0
    failed: bool = False  # it ended on an error before any write
    stopped: bool = False  # a Stop came before its engine ran
    timed_out: bool = False


def refusal_reason(exc: BaseException) -> str:
    """The brake's reason for a refusal (HTTP 401 or 403) on one of the pass's reads (3.18)."""
    if isinstance(exc, soap.CucmForbidden):
        return "CUCM refused Cisco PDM (HTTP 403: the API user lacks a role) while the pass read it: fix it, then Start"
    return ("CUCM refused Cisco PDM's password (HTTP 401) while the pass read it: fix it on CUCM Settings and restart "
            "Cisco PDM, then Start")


# ----- What the service keeps of the job (3.18, 3.19) ------------------------------------------------

MACHINE_ID = Path("/etc/machine-id")

# Why the installation check at service start stops a Started job (store.LINE_BY_INSTALL).
MOVED = "database moved"

# Why Start (server.State.start_line_job) refuses (3.18, 3.19): the page shows the text.
START_SETUP = "Cisco PDM is not set up yet (setup mode): the job was not started"
START_NO_CUCM = "Cisco PDM has no AXL or RisPort access to CUCM: the job was not started"
START_NO_BASE_URL = "web.phone_base_url is not set: the phones would not reach Cisco PDM. The job was not started"
START_PAUSED = "CUCM refused Cisco PDM's password: fix it on CUCM Settings and restart Cisco PDM first"
START_CLI = "a command-line run is writing: the job was not started"
# Why Activate Selected (server.State.run_line_job_now: one pass now) refuses: nothing is run.
RUN_SETUP = "Cisco PDM is not set up yet (setup mode): no pass was run"
RUN_NO_CUCM = "Cisco PDM has no AXL or RisPort access to CUCM: no pass was run"
RUN_NO_BASE_URL = "web.phone_base_url is not set: the phones would not reach Cisco PDM. No pass was run"
RUN_PAUSED = "CUCM refused Cisco PDM's password: fix it on CUCM Settings and restart Cisco PDM first; no pass was run"
RUN_CLI = "a command-line run is writing: no pass was run"
RUN_BRAKED = "the job stopped itself (see why on this page): Start Processing once you know why; no pass was run"
RUN_REASON = ("the job was stopped by the installation check (see why on this page): Start Processing once you know "
              "why; no pass was run")
RUN_NOT_STORED = ("the job is stopped in this process only (its Stop could not be stored): Stop Processing again "
                  "first; no pass was run")
RUN_ASKED = "a pass asked by Activate Selected has not ended yet: no other pass was run"


def installation(database: str | Path, *, machine_id: str | None = None, host: str | None = None) -> str:
    """The installation a Start is made on (3.18): 16 hex characters of SHA-256 over /etc/machine-id,
    the host name and the database's absolute path. A copy of the database (all settings and the
    CUCM password are in it) restored on another host or in another container, a staging clone or
    a migration then has another one, and its Started job comes up Stopped (install_problem). A
    host without a readable machine-id (the tests on Windows) counts it as empty, the same at every
    start. A clone that keeps the same machine-id, host name and path is not told apart."""
    if machine_id is None:
        try:
            machine_id = MACHINE_ID.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            machine_id = ""
    if host is None:
        host = socket.gethostname()
    text = json.dumps([machine_id, host, str(Path(database).resolve())], ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def utc_text(at: float) -> str:
    """A wall time as the job's texts give it: "2026-11-30 10:00 UTC"."""
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def install_problem(state: LineJob, *, installation: str, now: float) -> str | None:
    """Why a Started job comes up Stopped at service start, by store.LINE_BY_INSTALL (3.18), else
    None: the installation is not the last Start's (MOVED), or the loop's heartbeat is older than
    HEARTBEAT_MAX_SECONDS (a backup restored days later, or a service down that long: "not run
    since <date>"). A Stopped job stays as it is. A heartbeat stepped into the future (the clock
    set back) counts as fresh; none at all, as older. Pure."""
    if not state.started:
        return None
    if state.installation != installation:
        return MOVED
    return heartbeat_problem(state.heartbeat, now=now)


def heartbeat_problem(heartbeat: float | None, *, now: float) -> str | None:
    """Why the job loop's heartbeat is too old at wall time `now` (3.18): none at all ("not run
    since its last Start"), or older than HEARTBEAT_MAX_SECONDS ("not run since <date>"), else
    None. One stepped into the future (the clock set back since) counts as fresh. The check at
    service start (install_problem) and at each turn of a Started job (Job._turn, clock_reason),
    so that both stay the same. Pure."""
    if heartbeat is None:
        return "not run since its last Start"
    if now - heartbeat > HEARTBEAT_MAX_SECONDS:
        return f"not run since {utc_text(heartbeat)}"
    return None


def clock_reason(heartbeat: float | None) -> str:
    """The brake's reason when a turn of a Started job finds the loop's heartbeat too old
    (heartbeat_problem) while Cisco PDM runs (section 7: "a step forward of more than 24 hours
    stops the job"). The loop stores one at every turn, so the wall clock stepped forward (or the
    loop did not turn that long): the write log's times would all look older than 24 hours, and
    the 60-minute spacing and the per-phone limit would forget every phone. Built from the
    heartbeat alone."""
    if heartbeat is None:
        return "the job's last turn is not recorded while it is started: check the time, then Start"
    return (f"the job's last turn was at {utc_text(heartbeat)}, more than 24 hours ago by the wall clock (it stepped "
            "forward, or the job did not turn that long): check the time, then Start")


def line_settings(cfg: Config) -> str:
    """12 hex characters of SHA-256 over every setting the planner and the selection read, as `cfg`
    has them: web.phone_base_url, phones.device_prefixes, general.default_region and
    phones.line_services_excluded, the devices never written (/health's `line_settings`:
    `directory-sync apply` refuses while the saved ones differ from the running service's, so a run
    never writes a device the job leaves out, nor the other way round). phones.line_writes_per_day
    and phones.line_sync_minutes are not in it: they limit or pace the job only, and change nothing
    of what a run writes, so a value saved and not applied yet never refuses `directory-sync apply`."""
    text = json.dumps([cfg.web.phone_base_url, list(cfg.phones.device_prefixes), cfg.general.default_region,
                       list(cfg.phones.line_services_excluded)], ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def health_entry(state: LineJob | None, job: Job | None, *, now: float) -> dict[str, Any]:
    """The "line services" entry of /health (3.19), from the state as last read from the database
    and the job in this process: Started or Stopped (stopped in this process counts, also when that
    could not be stored), seconds since it changed, whether a brake holds and its reason (or the
    installation check's), whether a pass runs, the last pass's age and counts, and seconds until
    the next pass. Never who changed it (an admin's user ID, an OS user) and never a label: the
    reasons name devices, numbers and 8-character uuids only. Pure."""
    brake = job.brake_reason if job is not None else None
    if state is None:
        return {"state": None, "braked": brake is not None, "reason": brake, "running": bool(job and job.running)}
    halted = job is not None and job.halted
    started = state.started and not halted
    reason = brake
    if reason is None and state.changed_by in (store.LINE_BY_PDM, store.LINE_BY_INSTALL) and not state.started:
        reason = state.reason
    last = state.last_pass
    counts = None if last is None else {
        "written": last.written, "added": last.added, "updated": last.updated, "removed": last.removed,
        "held": last.held, "removals waiting": last.waiting, "not done": last.not_done,
        "maybe done": last.maybe_done, "left": last.left}
    return {
        "state": store.LINE_STARTED if started else store.LINE_STOPPED,
        "changed (seconds ago)": round(now - state.changed_at),
        "braked": brake is not None or state.braked,
        "reason": reason,
        "running": bool(job and job.running),
        "runs in this service": bool(job and job.runnable),
        "last pass (seconds ago)": None if last is None else round(now - last.at),
        "last pass": counts,
        "next pass (in seconds)": None if not started or state.next_pass_at is None
        else max(0, round(state.next_pass_at - now)),
    }


# ----- The job: its loop and its pass (3.17, 3.18) ----------------------------------------------------

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FreshRead:
    """What one pass read, from CUCM and the database, before it selects (3.17 step 2)."""

    carriers: Carriers
    services: PhoneServices
    labels: Mapping[str, str | None]
    line_holds: tuple[LineHold, ...]
    writes: tuple[LineWrite, ...]  # the write log of the last 24 hours
    tried: frozenset[tuple[str, str]]  # line_tried's models and protocols
    plan: LinePlan
    holds: HoldRead | None  # the hold read (None: the plan has no write, so it was not made)


class Job:
    """The line services job (3.17, 3.18): its loop (run), one pass per turn (turn), and the brake.

    Everything it waits on is injected, so the tests run a day of passes on a fake clock in a
    moment: `clock` (monotonic: the schedule, the time limit, the sightings, RisPort's budget and
    waits), `wall` (time.time(): every time the database keeps), `sleep` (a full sleep: the
    engine's RisPort waits and the time between passes), `wake` (set by Start: the next pass
    begins at once) and `stop` (set by a Stop in this process or a brake: the pace between two
    phones ends at once on it, and nothing else does).

    What it is given: the AxlClient and the RisClient of the service, the Store, the running
    Config (N is cfg.phones.line_writes_per_day, and the interval between passes
    cfg.phones.line_sync_minutes, as the service started with them: a value saved and not applied
    yet is not used), State.cucm_write_lock (`write_lock`), State.load_services
    (`load_services`: a fresh read, which also refreshes the admin pages), the RegistrationCache
    (`registrations`: "RisPort contradicts itself"), `cucm_paused()`: whether a CUCM job of
    the service is paused or stopped (a refused password), which brakes the next pass, and when
    the service started (`started`, time.time(): the Submit Date Time of a write a restart cut,
    settled as it starts; the job's creation by default).

    What it keeps in memory only: whether it is stopped in this process (`halted`: an admin's
    Stop on the page, or a brake, until the next Start, even when the brake could not be
    stored), the brake's reason, the removals' sightings (the 3-pass rule), the RisPort budget of
    all its passes, what a chain of passes carries (the phones held at write time), the blind
    writes counted since their count began (blind_count), and, for the page, whether a pass runs
    and which write is in flight. Start Processing on the page stores Started, then calls
    resume(); Stop Processing calls halt(), then stores Stopped; Activate Selected stores who
    asked (and, while the job is on hold, the pass asked), then calls run_now()
    (server.State.start_line_job, stop_line_job, run_line_job_now)."""

    def __init__(
        self,
        *,
        axl: AxlClient | None,
        ris: risport.RisClient | None,
        store: Store,
        cfg: Config,
        write_lock: AbstractAsyncContextManager[Any] | None = None,
        load_services: Callable[[], Awaitable[PhoneServices]] | None = None,
        registrations: Any = None,
        cucm_paused: Callable[[], bool] | None = None,
        setup_mode: bool = False,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        wake: asyncio.Event | None = None,
        stop: asyncio.Event | None = None,
        started: float | None = None,
    ) -> None:
        self.axl, self.ris, self.store, self.cfg = axl, ris, store, cfg
        self.write_lock = write_lock if write_lock is not None else asyncio.Lock()
        self._load_services = load_services
        self.registrations = registrations  # anything with registered_within(name, seconds)
        self.cucm_paused = cucm_paused or (lambda: False)
        self.setup_mode = setup_mode
        self.clock, self.wall, self.sleep = clock, wall, sleep
        self.service_started = started if started is not None else wall()  # when Cisco PDM started
        self.wake = wake if wake is not None else asyncio.Event()
        self.stop = stop if stop is not None else asyncio.Event()
        self.halted = False  # stopped in this process: a Stop on the page, or a brake
        self.brake_reason: str | None = None
        self.brake_at: float | None = None  # when (wall time): the warning on every admin page
        self._brake_stored = False  # whether the database holds it: a restart of Cisco PDM reads it again
        self.sightings = Sightings()
        self.budget = RisBudget(clock=clock, pause=sleep)  # one for all the passes: they can follow at once
        self.spent = 0  # the blind writes counted since spent_since (blind_count)
        self.spent_since: float | None = None  # when that count began (the job's monotonic clock)
        self._chain = False  # the turn before chained: the next pass goes on with its chain (blind_count)
        self.carried: tuple[Hold, ...] = ()  # the phones the chain holds, held at write time (carried_after)
        self.running = False  # a pass runs (the page refuses Start until it ended)
        self.settling = False  # and it settles a write a restart cut, as the service starts (_settle_at_start)
        self.writing: str | None = None  # the write in flight: "the pass in progress ends after SEP…"
        # Activate Selected (run_now): the admin who asked the next pass now, for its row in the run
        # history; and the pass asked while the job was stopped that this process ran already
        # (run_once_at), in case it could not be cleared from the database (_turn).
        self.asked_by: str | None = None
        self._once_served: float | None = None
        self._note: PassNote | None = None  # the pass's row in the run history, as it goes
        # Whether this process stored a heartbeat yet (a turn's end, a pass's start): until then, the one
        # in the database is the last process's (_gated: a pass asked while the job is on hold).
        self._beat = False
        self._deadline = 0.0  # PASS_MAX_SECONDS after the pass's reads began
        self._timed_out = False
        self._unknown: Exception | None = None  # why _should_stop could not read the job's state in this pass
        self._row: int | None = None  # the write-log row of the write in flight (one at a time)
        # A write's record (_record, in a worker thread that a cancellation does not stop) and the
        # shutdown's mark (_shutdown) take turns: a record is stored before the mark, so marked, or
        # never once the shutdown began (_closing).
        self._record_lock = threading.Lock()
        self._closing = False
        self._run_file: RunFile | None = None
        self._run: Run | None = None  # the engine's run of the pass: why it stopped, when a write settles
        # The pass's first phone of a model not tried yet (its device in upper case) and its model's
        # hold, stored as soon as that phone's write is done (_on_write), before its record is cleared.
        self._first: tuple[str, Hold] | None = None
        self._first_held = False

    @property
    def runnable(self) -> bool:
        """Whether the job runs at all in this process: not in setup mode, and with AXL, RisPort
        and web.phone_base_url (3.17)."""
        return (not self.setup_mode and self.axl is not None and self.ris is not None
                and bool(self.cfg.web.phone_base_url))

    @property
    def interval(self) -> int:
        """The interval between passes, in seconds: from the end of one pass to the start of the
        next (phones.line_sync_minutes, the running setting: interval_seconds)."""
        return interval_seconds(self.cfg)

    def _next_wait(self) -> int:
        """From the end of a turn to the next one: the interval, or BRAKE_RETRY_SECONDS at most while
        a brake waits to be stored (each turn tries it again: _turn), whatever the interval."""
        if self.brake_reason is not None and not self._brake_stored:
            return min(self.interval, BRAKE_RETRY_SECONDS)
        return self.interval

    @property
    def asked(self) -> bool:
        """Whether the pass to come, or the one running, was asked by Activate Selected (run_now),
        the job started or not: System > Directory Sync Jobs shows it run once, as its row in the run
        history will (its `who`)."""
        note = self._note
        return self.asked_by is not None or (self.running and note is not None and note.who is not None)

    # ----- Start, Stop and the brake -----

    def resume(self) -> None:
        """Start, once store.start_line_job stored it (3.18): the brake and a Stop in this
        process are lifted, every removal waits for REMOVAL_PASSES new sightings, a chain carries
        nothing, and the next pass begins at once."""
        self.halted, self.brake_reason, self.brake_at, self._brake_stored = False, None, None, False
        self.sightings.clear()
        self.spent, self.spent_since, self.carried, self._chain = 0, None, (), False
        self.stop.clear()
        self.wake.set()

    def halt(self) -> None:
        """A Stop in this process (the page), the caller storing it (store.stop_line_job): the
        pass sees it before its next item and again right before each POST, its pace ends at once,
        and no pass reads anything until Start. A write already sent finishes (its after-check and
        RisPort wait)."""
        self.halted = True
        self.stop.set()

    def run_now(self, by: str) -> None:
        """Activate Selected (the page), once store.activate_line_job stored it: one pass at once,
        outside the job's interval, through the same pass code, limits, holds and brakes. While
        the job is started, its next pass is brought forward. While it is stopped, the database's
        run_once_at allows exactly one pass, which leaves it stopped (_turn): an admin's earlier
        Stop in this process is lifted for it. Never while a brake holds (only Start lifts one):
        the caller refuses then, and so does this (ValueError)."""
        if self.brake_reason is not None:
            raise ValueError("a brake holds: only Start lifts it")
        self.asked_by = by
        self.halted = False
        self.stop.clear()
        self.wake.set()

    async def brake(self, reason: str) -> bool:
        """The job stops itself (3.18): in memory first, so nothing more is sent whatever comes
        next, then in the database (Stopped by Cisco PDM with the reason, which the page and every
        admin page show). The first reason is kept. If it cannot be stored, the job stays stopped
        in this process, with an ERROR line, and the next call tries to store it again, with its
        first reason and time: each turn of the loop while the job is stopped makes one (_turn),
        so a database that works again soon holds it before a restart of Cisco PDM would read the
        job Started. `reason` names devices, numbers and 8-character uuids only.

        Gives whether the database holds it, so that a restart of Cisco PDM reads the job stopped
        again: a caller whose trace of the surprise is the in-flight record keeps that record
        while it does not (the next start settles it again, or brakes)."""
        self.halt()
        if self.brake_reason is None:
            self.brake_reason, self.brake_at = reason, self.wall()
            log.error("line services: stopped by Cisco PDM: %s", reason)
        elif self._brake_stored:
            return True
        try:
            await asyncio.to_thread(self.store.stop_line_job, store.LINE_BY_PDM, self.brake_reason, self.brake_at)
        except Exception as exc:
            log.error("line services: the brake could not be stored (%s): the job stays stopped in this process",
                      type(exc).__name__)
            return False
        self._brake_stored = True
        return True

    async def _error(self, what: str, exc: BaseException | None = None) -> None:
        """A pass that ends with nothing more written, and no brake: the page's Last Error, with
        the error's type and first words only (error_words), and a warning."""
        text = what if exc is None else f"{what} ({error_words(exc)})"
        log.warning("line services: %s: %s: the next pass comes at the interval", JOB, text)
        try:
            await asyncio.to_thread(self.store.set_line_error, text, self.wall())
        except Exception as error:
            log.warning("line services: %s: the last error could not be stored (%s)", JOB, type(error).__name__)

    # ----- What the engine asks -----

    async def _should_stop(self) -> bool:
        """The engine's should_stop (3.17 step 4): a Stop or a brake in this process, the pass's
        time limit (PASS_MAX_SECONDS since its reads began), or the job Stopped in the database (a
        Stop from `cisco-pdm directory-sync stop`, which also ends a pass asked while the job was
        stopped: one SQLite read, store.line_job_runs). A read that fails makes the engine stop (it
        fails closed), and the pass's end records it as the last error (`_unknown`): the engine's
        stop says only that it could not tell."""
        if self.halted:
            return True
        if self.clock() >= self._deadline:
            self._timed_out = True
            return True
        try:
            return not await asyncio.to_thread(self.store.line_job_runs)
        except Exception as exc:
            self._unknown = exc
            raise

    async def _pace(self, seconds: float) -> None:
        """The pace between two phones: the whole time, or less on a Stop or a brake."""
        await self._wait(self.stop, seconds)

    async def _wait(self, event: asyncio.Event, seconds: float) -> None:
        """Sleep `seconds` with the injected sleep, or until `event` is set."""
        if seconds <= 0 or event.is_set():
            return
        waiter = asyncio.ensure_future(event.wait())
        sleeper = asyncio.ensure_future(self.sleep(seconds))
        try:
            await asyncio.wait((waiter, sleeper), return_when=asyncio.FIRST_COMPLETED)
            if sleeper.done():
                sleeper.result()  # its error, if any
        finally:
            waiter.cancel()
            sleeper.cancel()

    def _registered_lately(self, name: str) -> bool:
        return bool(self.registrations.registered_within(name, lineapply.RECENT_REGISTRATION_SECONDS))

    async def _on_write(self, item: WriteItem, phase: str) -> None:
        """The engine's on_write (3.18): before each POST, its write-log row "in flight" and the
        job's in-flight record, in one transaction (_record: with what RisPort showed of a phone
        just before, and the run file, written by then); once the write is settled, its row's outcome
        and the record cleared, matched by the row's id (an add's uuid comes only then). One write
        is in flight at a time. Any failure raises: the engine sends nothing (before) or stops
        (after), and the job brakes.

        A write that stops the run with a brake (a maybe-done write, a phone not back, a refusal,
        a read-back that differs or failed...: the engine calls stop() before it settles the
        write) has the brake stored first, and only then its record cleared: a shutdown or a
        crash in between never leaves the job Started with no trace of the surprise. While the
        brake cannot be stored, the record stays (this raises), so the next start settles it
        again, or brakes. A SOAP fault's brake comes from line_hold's rows instead (_on_result).
        So the first phone of a model not tried yet, once done, has the rest of its model held
        until the next Start first (_hold_first): else the next pass would write a second one."""
        if phase == BEFORE:
            run_file = self._run_file
            path = run_file.path if run_file is not None and run_file.written else None
            self._row = await asyncio.to_thread(self._record, item, path, self.wall())
            self.writing = item.subject
            return
        row, self._row = self._row, None
        if row is None:
            raise StoreError(f"{item.subject}: its {item.op} was settled with no row in the write log")
        reason = brake_reason(self._run.stopped) if self._run is not None and phase != FAULT else None
        if reason is not None and not await self.brake(reason):
            raise StoreError(f"{item.subject}: its brake could not be stored, so its {item.op} stays in flight")
        if (phase == DONE and item.op == PHONE_WRITE and self._first is not None and not self._first_held
                and (item.device or "").upper() == self._first[0]):
            await self._hold_first(item.device or "", self._first[1])
        await asyncio.to_thread(self.store.settle_line_write, row, phase,
                                service=item.service if item.op == ADD else None)
        self.writing = None

    def _record(self, item: WriteItem, run_file: Path | None, now: float) -> int:
        """A write's write-log row and in-flight record (store.record_line_write), in the worker
        thread of _on_write: a cancellation of the pass does not stop that thread, so it takes
        turns with the shutdown's mark (_shutdown). A record stored first is marked then; once the
        shutdown began, none is stored (StoreError), since its POST will never be sent."""
        seen = item.seen
        with self._record_lock:
            if self._closing:
                raise StoreError(f"{item.subject}: Cisco PDM is shutting down: its {item.op} was neither recorded "
                                 "nor sent")
            return self.store.record_line_write(
                JOB, item.op, device=item.device, number=item.number, service=item.service, in_flight=True,
                registered=None if seen is None else seen.registered,
                timestamp=None if seen is None else seen.timestamp, run_file=run_file, now=now)

    async def _hold_first(self, device: str, hold: Hold) -> None:
        """The rest of the model of the first phone written (3.6), held until the next Start. One
        that cannot be stored brakes, and raises: the write then stays in flight, settled again
        after the next Start (which holds the model then)."""
        try:
            await asyncio.to_thread(self.store.add_line_hold, **line_hold_fields(hold), now=self.wall())
        except Exception as exc:
            await self.brake(f"{device}: the first {hold.model} {hold.protocol} written could not be stored "
                             f"({type(exc).__name__}): see the journal, then Start")
            raise
        self._first_held = True
        log.info("line services: %s: held until the next Start: %s", JOB, hold.line())

    async def _on_result(self, result: ItemResult) -> None:
        """The engine's report: a write CUCM answered with a SOAP fault is held until the next
        Start (a line_hold row, fault_hold), and the FAULTS_BRAKE-th since the last Start brakes
        (3.18). A fault that cannot be held brakes too: it would be tried again at every pass."""
        if result.outcome != FAULT:
            return
        try:
            hold = fault_hold(result)
            await asyncio.to_thread(self.store.add_line_hold, **line_hold_fields(hold), now=self.wall())
            rows = await asyncio.to_thread(self.store.line_holds)
        except Exception as exc:
            await self.brake(f"{result.item.subject}: its SOAP fault could not be held until the next Start "
                             f"({type(exc).__name__}): see the journal, then Start")
            return
        log.info("line services: %s: held until the next Start: %s", JOB, hold.line())
        reason = fault_brake(rows)
        if reason is not None:
            await self.brake(reason)

    # ----- The loop -----

    async def run(self) -> None:
        """The job's loop (3.17), until it is cancelled (the service's shutdown): a turn at once,
        then one Job.interval (phones.line_sync_minutes) after the end of each pass, at
        once after a pass that chains, and at once when Start sets `wake`. The interval sets nothing
        else: the 3-pass rule's sightings stay SIGHTING_SECONDS apart, two writes of a phone
        WRITE_SPACING_SECONDS, a pass ends after PASS_MAX_SECONDS, the heartbeat's check stays
        HEARTBEAT_MAX_SECONDS, the blind writes UNVERIFIED_PER_PASS from the start of their count
        until BLIND_WINDOW_SECONDS after it (blind_count), and a brake not stored yet is tried again
        BRAKE_RETRY_SECONDS at most after the turn before (_next_wait). A job that is not runnable
        (setup mode, no AXL, RisPort or web.phone_base_url) does nothing. First, the in-flight
        record a restart left: counted when a crash left it (note_restart), then settled whatever
        the job's state (_settle_at_start). A cancellation marks the in-flight record, if any, "shutdown during a
        write", then goes on at once: the shutdown is never swallowed.

        Nothing else ever comes out of it: an exception would end State.run's TaskGroup, and
        every refresh job of the service with it. turn() catches what a pass raises; an exception
        not foreseen in the loop itself brakes, and the loop then waits for the next Start (`wake`
        cleared before the brake, so a failure that comes back never spins the event loop, and a
        Start made while the brake is stored is not lost)."""
        if not self.runnable:
            return
        self._closing = False
        try:
            await self.note_restart()
            await self._settle_at_start()
            due = self.clock()
            while True:
                try:
                    if self.wake.is_set() or self.clock() >= due:
                        self.wake.clear()
                        chained = await self.turn()
                        due = next_pass_at(self.clock(), chained=chained, interval=self._next_wait())
                        await self._ended(due)
                    await self._wait(self.wake, due - self.clock())
                except Exception as exc:  # a bug in the loop itself, outside any pass
                    self.wake.clear()
                    await self.brake(exception_reason(exc))
                    await self.wake.wait()
        except asyncio.CancelledError:
            self._shutdown()
            raise

    async def note_restart(self) -> None:
        """At the start of the loop (3.18): an in-flight record left unmarked (a crash) becomes the
        last crash's, and the second within 24 hours brakes (CRASHED_TWICE; store.note_line_crash
        gives both times). A record marked at a clean shutdown never counts. One that cannot be
        checked brakes (fails closed). The record itself is settled right after
        (_settle_at_start), or by the next pass."""
        try:
            state = await asyncio.to_thread(self.store.line_job)
            if state.in_flight is None:
                return
            previous, at = await asyncio.to_thread(self.store.note_line_crash)
        except Exception as exc:
            await self.brake(f"whether a restart of Cisco PDM cut a write could not be checked ({type(exc).__name__}): "
                             "see the journal, then Start")
            return
        if at is not None and crashed_twice(previous, at):
            await self.brake(CRASHED_TWICE)

    async def _settle_at_start(self) -> None:
        """At the start of the loop, right after note_restart (3.18, "Clear it at
        startup"): the in-flight record a restart left, if any, is settled at once,
        whatever the job's state (Started; Stopped by an admin, the command line or the
        installation check; braked, CRASHED_TWICE included), so that `directory-sync apply` and
        `restore`, which refuse while one is there, never wait for a Start, and a Start never has
        to write the plan to settle it. Read only: getPhone, the SQL of 3.5 step 1 and RisPort
        for a phone, the read by its description for a service add (_settle_in_flight), and
        nothing else: a job that is not Started stays as it is once the record settles, done or not
        done, and a record that does not settle brakes and is cleared, as at the start of a pass.

        Under the file lock, as a pass: while a command-line run holds it (or it cannot be told
        free), or while a CUCM job is paused or stopped (a refused password), the record stays,
        and the first pass once the job is started settles it. Meanwhile `running` is set, so the
        page refuses a Start ("the pass in progress ends after SEP…"). A Stop does not end it (its
        RisPort wait: 3 minutes at most). A cancellation reaches run's handler, which marks the
        record. Anything not foreseen brakes."""
        try:
            state = await asyncio.to_thread(self.store.line_job)
            record = state.in_flight
            if record is None:
                return
            subject = WriteItem(record.op, number=record.number, device=record.device, service=record.service).subject
            if self.cucm_paused():
                log.warning("line services: %s: %s: the write cut by a restart is settled later: CUCM refuses Cisco "
                            "PDM's password", JOB, subject)
                return
            lock = FileLock(lock_path(self.store.path))
            try:
                lock.acquire()
            except LockTaken:
                log.info("line services: %s: %s: the write cut by a restart is settled later: a command-line run is "
                         "writing", JOB, subject)
                return
            except OSError as exc:
                log.warning("line services: %s: %s: the write cut by a restart is settled later: cannot tell whether "
                            "a command-line run is writing (%s)", JOB, subject, type(exc).__name__)
                return
            self.running = self.settling = True
            began = self.wall()
            try:
                settled = await self._settle_in_flight(record)
            finally:
                self.running, self.settling, self.writing = False, False, None
                lock.release()
            await self._add_settled_run(record, began, settled)
        except Exception as exc:
            await self.brake(exception_reason(exc))

    async def _add_settled_run(self, record: LineInFlight, began: float, settled: str | bool) -> None:
        """The run history's row of a write a restart cut, settled as Cisco PDM starts: one write,
        done (DONE, or SETTLED: the next pass's fresh plan settles an update or a removal) or not
        done (NOT_DONE: Incomplete), or one that does not settle (False: the job braked). Submitted
        when Cisco PDM started: the service's start queued it."""
        if not settled:
            result, processed, failed = BRAKED, 0, 0
        elif settled == NOT_DONE:
            result, processed, failed = INCOMPLETE, 0, 1
        else:
            result, processed, failed = SUCCESS, 1, 0
        await self._add_run(SETTLE, began, result, processed=processed, failed=failed, total=1,
                            run_file=Path(record.run_file).name if record.run_file else None,
                            submitted=self.service_started)

    async def _add_run(self, kind: str, at: float, result: str, *, processed: int, failed: int, total: int,
                       who: str | None = None, run_file: str | None = None, submitted: float | None = None) -> None:
        """A row of the run history (store.add_line_run), ended now, submitted at `submitted` (None:
        not known, its launch shows). One that cannot be stored is logged: System > Directory Sync
        Jobs then lacks it, and nothing else changes."""
        try:
            await asyncio.to_thread(self.store.add_line_run, kind, at, result, processed=processed, failed=failed,
                                    total=total, who=who, run_file=run_file, ended=self.wall(), submitted=submitted)
        except Exception as exc:
            log.warning("line services: %s: the %s's result could not be stored in the run history (%s)", JOB, kind,
                        type(exc).__name__)

    def _shutdown(self) -> None:
        """A cancellation: the in-flight record, if any, is marked "shutdown during a write" at
        once, in one database write made here (no await: a second cancellation cannot cut it),
        which also stops showing the pass it cut and the next pass's time (store.mark_line_shutdown:
        `cisco-pdm check` reads them while the service is down). One that cannot be stored leaves
        the record unmarked: it then counts as a crash's (the safe side).

        A record whose worker thread is still storing it (the cancellation came while it waited
        for the database) is waited for, one transaction at most, so that it is marked too: else
        it would be stored after the mark, unmarked, and a clean restart would count as a crash.
        From then on no record is stored (_record)."""
        try:
            with self._record_lock:
                self._closing = True
                marked = self.store.mark_line_shutdown()
            if marked:
                log.info("line services: %s: shutdown during a write: it is settled when Cisco PDM starts", JOB)
        except Exception as exc:
            log.error("line services: %s: the write in flight could not be marked as cut by a shutdown (%s): it "
                      "counts as a crash's", JOB, type(exc).__name__)

    async def _ended(self, due: float) -> None:
        """After a turn: no pass runs, the next one is due at `due` (stored as a wall time; none
        while the job is stopped), and a heartbeat (3.17, 3.18)."""
        try:
            started = not self.halted and await asyncio.to_thread(self.store.line_job_started)
            at = wall_time(due, now=self.clock(), wall_now=self.wall()) if started else None
            await asyncio.to_thread(self.store.line_pass_ended, at, self.wall())
            self._beat = True
        except Exception as exc:
            log.warning("line services: %s: the next pass's time could not be stored (%s)", JOB, type(exc).__name__)

    # ----- One turn: the gate, then the pass -----

    async def turn(self) -> bool:
        """One turn (3.17): nothing is read while the job is stopped (in this process or in the
        database; a brake not stored yet is tried again); a heartbeat older than 24 hours by the
        wall clock brakes (clock_reason); the pass is skipped while a command-line run holds the
        file lock (or when the lock cannot be told free); a CUCM job paused or stopped brakes.
        Else one pass, under the file lock. Gives whether the next pass starts at once (chains).
        Nothing but a cancellation escapes it: an error before any write is the page's Last
        Error, and the pass's own steps brake on one once a write may have been sent. A pass that
        ran gets its row in the run history (not one a cancellation cut: the shutdown goes on at
        once, and its write in flight, if any, gets one once settled at the next start)."""
        chained = False
        asked, self.asked_by = self.asked_by, None
        self._note = None
        try:
            chained = await self._turn(asked)
        except Exception as exc:
            await self._error("the pass failed before any write", exc)
            if self._note is not None:
                self._note.failed = True
        finally:
            self.running, self.writing, self._run_file, self._run, self._row = False, None, None, None, None
            self._first = None
            if not chained:
                self.carried = ()
            self._chain = chained  # the blind writes' count goes on, or not, at the next pass (blind_count)
        note, self._note = self._note, None
        if note is not None:
            await self._add_pass_run(note)
        return chained

    async def _add_pass_run(self, note: PassNote) -> None:
        """The run history's row of a pass (run_result, run_counts)."""
        result = run_result(note.report, braked=self.brake_reason is not None, failed=note.failed,
                            stopped=note.stopped, timed_out=note.timed_out)
        processed, failed, total = run_counts(note.report, note.held)
        run_file = note.report.run_file.name if note.report is not None and note.report.run_file is not None else None
        await self._add_run(PASS, note.at, result, processed=processed, failed=failed, total=total, who=note.who,
                            run_file=run_file, submitted=note.submitted)

    async def _submitted(self, state: LineJob, asked: str | None) -> float | None:
        """When the pass about to run was submitted (its Submit Date Time, as CUCM's: queued, not
        run): one asked by Activate Selected, when it was asked (run_once_at while the job is on
        hold, activated_at while it is started); else when it was scheduled (queued_at: the end of
        the job's pass before, or the last Start when none ended since). None when the run history
        cannot be read: its row then shows its launch."""
        if not state.started and state.run_once_at is not None:
            return state.run_once_at
        if asked is not None and state.activated_at is not None:
            return state.activated_at
        try:
            runs = await asyncio.to_thread(self.store.line_runs)
        except Exception as exc:
            log.warning("line services: %s: when the pass was scheduled could not be read (%s)", JOB,
                        type(exc).__name__)
            return None
        return queued_at(state.started_at, runs)

    async def _turn(self, asked: str | None = None) -> bool:
        if self.halted:
            # A brake not stored yet (the database failed then): tried again at every turn, with
            # its first reason and time, nothing read; else a restart of Cisco PDM would read the
            # job Started, though the database works again.
            if self.brake_reason is not None and not self._brake_stored:
                await self.brake(self.brake_reason)
            return False
        state = await asyncio.to_thread(self.store.line_job)
        # A pass asked while the job is stopped (Activate Selected): it runs once, and the job stays
        # stopped; one this process ran already, whose clearing failed, never runs twice.
        once = None if state.started else state.run_once_at
        if once is not None and once == self._once_served:
            await self._end_once(once)
            once = None
        if not state.started and once is None:
            return False
        try:
            chained = await self._gated(state, asked, once=once is not None)
        except Exception:
            if once is not None:
                await self._end_once(once)
            raise
        if once is not None:
            await self._end_once(once)
            return False  # one pass only: it never chains
        return chained

    async def _end_once(self, asked_at: float) -> None:
        """A pass asked while the job was stopped is over: cleared in the database, and in memory
        while that cannot be done (so it never runs twice)."""
        self._once_served = asked_at
        try:
            await asyncio.to_thread(self.store.end_line_once, asked_at)
        except Exception as exc:
            log.warning("line services: %s: the pass asked by Activate Selected could not be marked as run (%s)", JOB,
                        type(exc).__name__)
            return
        self._once_served = None

    async def _gated(self, state: LineJob, asked: str | None, *, once: bool) -> bool:
        """The turn's gate, then its pass: the heartbeat, the file lock, CUCM's jobs."""
        # The wall clock stepped forward more than 24 hours since the last turn (section 7): a
        # brake, before the write log is read or pruned (its rows would all look too old for the
        # spacing and the per-phone limit). A step back keeps the heartbeat fresh. A pass asked while
        # the job is on hold, before this process stored a heartbeat, is not braked for that: the
        # heartbeat is then the last process's (none on a new install; days old after a service down
        # that long, which service start does not check for a job on hold), not a clock that stepped.
        stale = heartbeat_problem(state.heartbeat, now=self.wall()) is not None
        if stale and (not once or self._beat):
            await self.brake(clock_reason(state.heartbeat))
            return False
        lock = FileLock(lock_path(self.store.path))
        try:
            lock.acquire()
        except LockTaken:
            log.info("line services: %s: pass skipped: a command-line run is writing", JOB)
            if once:
                await self._error("the pass asked by Activate Selected was not run: a command-line run is writing")
            return False
        except OSError as exc:
            log.warning("line services: %s: pass skipped: cannot tell whether a command-line run is writing (%s)", JOB,
                        type(exc).__name__)
            if once:
                await self._error("the pass asked by Activate Selected was not run: cannot tell whether a command-line "
                                  f"run is writing ({type(exc).__name__})")
            return False
        try:
            if self.cucm_paused():
                await self.brake(PAUSED)
                return False
            return await self._pass(state, asked)
        finally:
            lock.release()

    async def _pass(self, state: LineJob, asked: str | None = None) -> bool:
        """One pass (3.17): settle a write a restart cut (one the service's start could not: a
        command-line run held the file lock then, or CUCM refused the password), read afresh,
        count the removals' sightings, select with the job's holds, write with the engine, check on
        a fresh plan that the writes hold, store the summary. What its row in the run history says
        is gathered as it goes (PassNote)."""
        self.running = True
        began, started = self.wall(), self.clock()
        self.spent, self.spent_since = blind_count(self.spent, self.spent_since, now=started, chain=self._chain,
                                                   asked=asked is not None)
        note = self._note = PassNote(began, who=asked)
        note.submitted = await self._submitted(state, asked)
        await asyncio.to_thread(self.store.line_pass_began, began)
        self._beat = True
        if state.in_flight is not None:
            if not await self._settle_in_flight(state.in_flight):
                return False
            if await self._stopping():  # a Stop during its RisPort wait: the pass ends, with nothing more read
                note.stopped = True
                return False
        self._deadline, self._timed_out, self._unknown = self.clock() + PASS_MAX_SECONDS, False, None
        try:
            fresh = await self._fresh()
        except (soap.CucmAuthError, soap.CucmForbidden) as exc:
            await self.brake(refusal_reason(exc))
            return False
        except Exception as exc:  # a read error: nothing written, the sightings as they were
            await self._error("the pass's reads failed", exc)
            note.failed = True
            return False
        if fresh is None:  # a Stop came during the reads
            note.stopped = True
            return False
        # FAULTS_BRAKE faults held since the last Start while the job is started: their brake was
        # lost (it could not be stored, or Cisco PDM stopped before it was): it brakes again here.
        reason = fault_brake(fresh.line_holds)
        if reason is not None:
            await self.brake(reason)
            return False
        plan = fresh.plan
        self.sightings.see(removal_keys(plan), self.clock(), self.wall())
        extras = kept_extra_holds(plan)
        if fresh.holds is None:
            await self._summary(began, started, None, extras, waiting=0)
            log.debug("line services: %s: pass: nothing to do", JOB)
            return False
        holds = job_holds(plan, self.sightings, line_holds=fresh.line_holds, writes=fresh.writes,
                          n=self.cfg.phones.line_writes_per_day, now=self.wall(), started_at=state.started_at,
                          carried=self.carried)
        if not await self._store_limits(holds.limited):
            note.failed = True
            return False
        selection = select(plan, fresh.services, fresh.holds.devices, labels=fresh.labels,
                           phone_base_url=self.cfg.web.phone_base_url, device_prefixes=self.cfg.phones.device_prefixes,
                           tried=fresh.tried, held=holds.held, excluded=self.cfg.phones.line_services_excluded)
        if selection.empty:
            await self._summary(began, started, None, (*selection.held, *extras), waiting=len(holds.waiting),
                                since=holds.since)
            log.debug("line services: %s: pass: nothing to write, %d held", JOB, len(selection.held))
            return False
        report, unverified = await self._write(selection, fresh)
        note.report, note.held, note.timed_out = report, len(report.held), self._timed_out
        try:
            return await self._after(selection, report, unverified, holds, extras, began, started)
        except Exception as exc:  # not foreseen, once the pass may have sent something: a brake
            await self.brake(exception_reason(exc))
            return False

    async def _after(self, selection: Selection, report: Report, unverified: int, holds: JobHolds,
                     extras: tuple[Hold, ...], began: float, started: float) -> bool:
        """The end of a pass that ran the engine (3.17 step 5): its brakes, the first phone of a
        model, the convergence check, what a chain carries, the summary and its log line."""
        reason = brake_reason(report.stopped)
        if reason is not None:
            await self.brake(reason)
        elif report.stopped is not None and report.stopped.kind == READ:
            await self._error(report.stopped.reason)
        elif self._unknown is not None:
            await self._error("the job's state could not be read during the pass, so it ended", self._unknown)
        await self._first_written(selection, report)
        if self.brake_reason is None:
            await self._converges(selection, report)
        held = held_at_write(report, selection)
        chained = chains(report, selection, timed_out=self._timed_out, held=held) and not self.halted
        self.spent = unverified  # since spent_since: the next pass goes on from it, or begins anew (blind_count)
        self.carried = carried_after(self.carried, held, chained=chained)
        await self._summary(began, started, report, (*report.held, *extras), waiting=len(holds.waiting),
                            since=holds.since)
        waiting = plural("1 removal waiting", "{n} removals waiting", len(holds.waiting)).format(n=len(holds.waiting))
        log.info("line services: %s: pass: %s; %s", JOB, report.line(), waiting)
        return chained

    async def _settle_in_flight(self, record: LineInFlight) -> str | bool:
        """A write a restart of Cisco PDM cut (3.18), found as the service starts (_settle_at_start,
        whatever the job's state) or else at the start of a pass, settled before anything else is
        read: its write log's outcome once settled (the pass may go on), else False.

        - A phone: a fresh getPhone and the SQL of 3.5 step 1 against the run file's before and
          sent lists (cut_verdict). As before: not done. As sent: done; when RisPort showed it
          registered before the write, it must be registered again with a newer TimeStamp
          within RIS_WAIT_SECONDS of the write's time, one poll at least (_back_after_restart);
          when it was not, it is not waited for. A phone of a model and protocol not tried yet
          found done holds the rest of its model until the next Start, as its pass would have
          (first_phone_hold), and the model counts as tried once the phone was seen back.
        - A service add: the read by its description. One service: adopted.
        - A service update or removal: settled by the pass's fresh plan.

        Its write-log row gets the outcome and the record is cleared, in one transaction; the row
        still counts for the per-phone limit. Anything else brakes: another list, no run file
        that holds the write once, a phone not back, no service or several by the description, a
        read that fails, an outcome that cannot be stored. Then the record is cleared too (once the
        brake is stored), so that the next Start (once someone checked the phone or the service)
        plans from fresh reads instead of braking again. A Stop that came during the settling ends
        the pass then, with nothing more read. A cancellation leaves the record as it is (Job.run
        marks it)."""
        # What the page names while it settles (its RisPort wait can last 3 minutes): "the pass in
        # progress ends after SEP…".
        self.writing = WriteItem(record.op, number=record.number, device=record.device, service=record.service).subject
        try:
            found = await self._settled(record)
        except (soap.CucmAuthError, soap.CucmForbidden) as exc:
            return await self._unsettled(record, reason=refusal_reason(exc))
        except Exception as exc:  # a read that failed: CUCM's, or the database's
            found = Settled(None, f"a read failed ({error_words(exc)})")
        if found.outcome is None:
            return await self._unsettled(record, unsettled_reason(record, f"{found.why}: check it, then Start"))
        try:
            if found.first is not None:
                model, protocol = found.first
                hold = first_phone_hold(record.device or "", model, protocol)
                await asyncio.to_thread(self.store.add_line_hold, **line_hold_fields(hold), now=self.wall())
                log.info("line services: %s: held until the next Start: %s", JOB, hold.line())
                if found.back:
                    await asyncio.to_thread(self.store.add_line_tried, model, protocol, record.device or "",
                                            self.wall())
            await asyncio.to_thread(self.store.settle_line_write, record.write, found.outcome, service=found.service)
        except Exception as exc:
            return await self._unsettled(record, unsettled_reason(
                record, f"{found.why}, which could not be stored ({type(exc).__name__}): see the journal, then Start"))
        what = _CUT_WRITE.get(record.op, record.op)
        subject = WriteItem(record.op, number=record.number, device=record.device,
                            service=found.service or record.service).subject
        log.info("line services: %s: %s: its %s cut by a restart of Cisco PDM settled: %s", JOB, subject, what,
                 found.why)
        return found.outcome

    async def _unsettled(self, record: LineInFlight, reason: str) -> bool:
        """A write a restart cut that does not settle: the job brakes, and the record is cleared
        (its row NOT_SETTLED, still counted for the per-phone limit) once the brake is stored:
        while it cannot be, the record stays, so that the next start settles it again, or brakes.
        A brake held already (CRASHED_TWICE, when it is settled at start) keeps its first reason
        and logs nothing of this one: it is logged here. False: the pass ends."""
        stored = await self.brake(reason)
        if self.brake_reason != reason:
            log.error("line services: %s: %s", JOB, reason)
        if not stored:
            return False
        try:
            await asyncio.to_thread(self.store.settle_line_write, record.write, NOT_SETTLED)
        except Exception as exc:
            log.error("line services: %s: the write cut by a restart could not be cleared (%s)", JOB,
                      type(exc).__name__)
        return False

    async def _settled(self, record: LineInFlight) -> Settled:
        """What became of a write a restart cut, from CUCM's fresh reads (_settle_in_flight). Any
        error of a read raises."""
        if record.op == PHONE_WRITE:
            return await self._phone_settled(record)
        if record.op == ADD:
            found = parse_services(await self.axl.sql(description_query(record.number or "")))
            if len(found) == 1:
                return Settled(DONE, f"done: service {short(found[0].uuid)} has its description, adopted",
                               service=found[0].uuid)
            if not found:
                return Settled(None, "no service has its description")
            return Settled(None, f"{len(found)} services have Cisco PDM's description for it")
        if record.op in (UPDATE, REMOVE):
            return Settled(SETTLED, "the pass's fresh plan settles it")
        return Settled(None, "not a write the job makes")

    async def _phone_settled(self, record: LineInFlight) -> Settled:
        """A phone write a restart cut: the run file's lists against CUCM now (cut_verdict), then,
        found done, the wait until it is back (_back_after_restart)."""
        device = record.device or ""
        if not device or not record.run_file:
            return Settled(None, "no run file holds its lists")
        try:
            doc = await asyncio.to_thread(read_run_file, record.run_file)
        except (OSError, ValueError) as exc:
            return Settled(None, f"its run file cannot be read ({type(exc).__name__})")
        write = cut_write(doc, record)
        try:
            if write is None:
                raise KeyError("writes")
            before, sent = entries_from(write["before"]), entries_from(write["sent"])
            pkid = str(write["pkid"])
        except (KeyError, TypeError, AttributeError):
            return Settled(None, "its run file does not hold its lists once")
        column = parameter_column(await self.axl.sql(PARAMETER_COLUMNS_SQL))
        entries = await self.axl.get_phone_services(device)
        found = await read_phone(self.axl, pkid, column)
        verdict = cut_verdict(before, sent, found, entries, device)
        if verdict is None:
            return Settled(None, "CUCM has it neither as sent nor as before")
        if verdict == NOT_DONE:
            return Settled(NOT_DONE, "not done: CUCM has it as before")
        back = False
        if record.registered is not False:  # registered before the write (or not known: waited for too)
            why = await self._back_after_restart(record)
            if why is not None:
                return Settled(None, f"done, but {why}")
            back = True
        model, protocol = write.get("model"), write.get("protocol")
        if not (isinstance(model, str) and model and isinstance(protocol, str) and protocol):
            return Settled(None, "done, but its run file does not give its model and protocol")
        tried = {(t.model, t.protocol) for t in await asyncio.to_thread(self.store.line_tried)}
        first = None if (model, protocol) in tried else (model, protocol)
        why = "done: CUCM has it as sent" + ("; back on RisPort" if back
                                             else " (not registered before: not waited for)")
        return Settled(DONE, why, first=first, back=back)

    async def _back_after_restart(self, record: LineInFlight) -> str | None:
        """Whether a phone whose write a restart cut, found as sent, came back (3.18): RisPort is
        polled through the budget every RIS_POLL_SECONDS (RIS_BACKOFF_SECONDS after a poll that
        failed, was throttled or was incomplete) until it shows the phone registered with a
        TimeStamp newer than the one stored before its write, until RIS_WAIT_SECONDS after the
        write's time, with one poll at least (the restart of Cisco PDM may have lasted longer).
        A Stop does not end the wait, as in the engine. None once it is back, else why not."""
        if record.timestamp is None:
            return "what RisPort showed of it before its write was not kept"
        name = record.device or ""
        minutes = RIS_WAIT_SECONDS // 60
        # Never more than RIS_WAIT_SECONDS from now, whatever the wall clock did since the write:
        # record.at is a wall time, and a clock stepped back would stretch the wait by the step.
        deadline = self.clock() + min(float(RIS_WAIT_SECONDS), max(0.0, record.at + RIS_WAIT_SECONDS - self.wall()))
        due, polls, answered, last = self.clock(), 0, False, None
        while polls == 0 or due <= deadline:
            while (left := due - self.clock()) > 0:
                await self.sleep(left)
            if not await self.budget.take(deadline if polls else None):
                break
            polls += 1
            polled = self.clock()
            try:
                found = await self.ris.select([name])
            except (soap.CucmAuthError, soap.CucmForbidden):
                return "RisPort refused Cisco PDM: not confirmed back"
            except Exception as exc:
                log.info("line services: %s: %s: RisPort's poll failed (%s): polled again in %d s", JOB, name,
                         error_words(exc), RIS_BACKOFF_SECONDS)
                due = polled + RIS_BACKOFF_SECONDS
                continue
            registration = found.devices.get(name.upper())
            if registration is not None and registration.registered and registration.timestamp > record.timestamp:
                return None
            if not found.complete:
                due = polled + RIS_BACKOFF_SECONDS
                continue
            answered, last = True, registration
            due = polled + RIS_POLL_SECONDS
        if not answered:
            return "RisPort did not answer: not confirmed back"
        if last is not None and last.registered:
            return f"registered, with no newer TimeStamp within {minutes} minutes of the write (no restart seen)"
        return f"not registered again within {minutes} minutes of the write"

    async def _stopping(self) -> bool:
        """Between two reads of the pass: a Stop or a brake, in this process or in the database
        (a pass asked while the job is stopped goes on until a stop ends it: line_job_runs), ends
        it after the current read."""
        return self.halted or not await asyncio.to_thread(self.store.line_job_runs)

    async def _services(self) -> PhoneServices:
        """A fresh read of the services: State.load_services (it refreshes the admin pages too)."""
        return await (self._load_services() if self._load_services is not None else read_services(self.axl))

    async def _fresh(self) -> FreshRead | None:
        """The pass's reads (3.17 step 2), as `directory-sync apply` makes them: the lines, the
        services (a fresh read, never the inventory's), the labels, then the job's holds, the
        write log of the last 24 hours and the tried models from the database; then the hold
        read, only when the plan has a write. Any error raises: nothing is written. None: a Stop
        came."""
        carriers = await read_carriers(self.axl, self.cfg.general.default_region)
        if await self._stopping():
            return None
        services = await self._services()
        if await self._stopping():
            return None
        labels = await asyncio.to_thread(self.store.labels)
        line_holds = tuple(await asyncio.to_thread(self.store.line_holds))
        writes = tuple(await asyncio.to_thread(self.store.line_writes, self.wall() - DAY_SECONDS))
        tried = frozenset((t.model, t.protocol) for t in await asyncio.to_thread(self.store.line_tried))
        plan = plan_line_services(carriers, services, self.cfg.web.phone_base_url, labels,
                                  device_prefixes=self.cfg.phones.device_prefixes)
        holds = None
        if not plan.empty:
            if await self._stopping():
                return None
            holds = await read_holds(self.axl, plan_pkids(plan))
        return FreshRead(carriers, services, labels, line_holds, writes, tried, plan, holds)

    async def _store_limits(self, limited: Iterable[Hold]) -> bool:
        """The per-phone limit's new holds (line_hold rows), before the selection: if one cannot be
        stored, the pass writes nothing (the phone would be written again at the next pass)."""
        try:
            for hold in limited:
                await asyncio.to_thread(self.store.add_line_hold, **line_hold_fields(hold), now=self.wall())
                log.info("line services: %s: held until the next Start: %s", JOB, hold.line())
        except Exception as exc:
            await self._error("the per-phone limit's holds could not be stored", exc)
            return False
        return True

    async def _write(self, selection: Selection, fresh: FreshRead) -> tuple[Report, int]:
        """The engine's run of the selection (3.17 step 4), with the job's hooks: its report, and
        its blind writes (Run.unverified, from the chain's before it). An exception the engine lets
        through (one not foreseen) brakes: it came in a writing step. The Run is made here, so its
        results stay readable then."""
        assert fresh.holds is not None
        self._run_file = RunFile(runs_folder(self.store.path), actor=JOB,
                                 now=lambda: datetime.fromtimestamp(self.wall(), timezone.utc))
        run = Run(self.axl, self.write_lock, should_stop=self._should_stop, on_write=self._on_write,
                  report=self._on_result, actor=JOB, sleep=False, clock=self.clock, ris=self.ris, pause=self.sleep,
                  pace=self._pace, budget=self.budget,
                  registered_lately=self._registered_lately if self.registrations is not None else None,
                  unverified=self.spent, run_file=self._run_file)
        self._run = run  # _on_write reads why it stopped
        first = next((p for p in selection.phones if p.key == (selection.first or "").upper()), None)
        self._first = None if first is None else (first.key, first_phone_hold(first.device, first.model,
                                                                              first.protocol))
        self._first_held = False
        read = PlanRead(fresh.carriers, fresh.services, fresh.holds, self.cfg.web.phone_base_url,
                        self.cfg.general.default_region, self.cfg.phones.device_prefixes,
                        self.cfg.phones.line_services_excluded)
        started = self.clock()
        try:
            report = await run.apply(selection, read)
        except Exception as exc:
            await self.brake(exception_reason(exc))
            path = self._run_file.path if self._run_file.written else None
            report = Report(tuple(run.results), (*selection.held, *run.held), run.stopped, selection.left, path,
                            self.clock() - started)
        return report, run.unverified

    async def _first_written(self, selection: Selection, report: Report) -> None:
        """The first phone of a model not tried yet, written and checked (3.6): the rest of the
        model is held until the next Start (a line_hold row), then the model counts as tried
        (line_tried) once the phone was also seen back, in that order: a model tried with no hold
        would have all its phones written by the next pass. Either failing brakes. The hold is
        normally stored already, as the phone's write settled (_hold_first): it is stored here
        only when that failed (once more)."""
        hold = model_hold(selection, report.results)
        if hold is None or selection.first is None:
            return
        key = selection.first.upper()
        phone = next(p for p in selection.phones if p.key == key)
        back = any(r.item.op == PHONE_WRITE and (r.item.device or "").upper() == key and r.outcome == DONE
                   and r.back is not None for r in report.results)
        try:
            if not self._first_held:
                await asyncio.to_thread(self.store.add_line_hold, **line_hold_fields(hold), now=self.wall())
                log.info("line services: %s: held until the next Start: %s", JOB, hold.line())
            if back:
                await asyncio.to_thread(self.store.add_line_tried, phone.model, phone.protocol, phone.device,
                                        self.wall())
        except Exception as exc:
            await self.brake(f"{phone.device}: the first {phone.model} {phone.protocol} written could not be stored "
                             f"({type(exc).__name__}): see the journal, then Start")

    async def _converges(self, selection: Selection, report: Report) -> None:
        """The check at the end of a pass that wrote (3.17 step 5): fresh reads of the lines, the
        services and the labels, a plan from them, and a brake when it plans again a change the
        pass wrote and checked (convergence_problem). Reads that fail brake too (3.17: an exception
        once the pass has sent anything): the writes could not be checked."""
        if not any(r.outcome == DONE for r in report.results):
            return
        try:
            carriers = await read_carriers(self.axl, self.cfg.general.default_region)
            services = await self._services()
            labels = await asyncio.to_thread(self.store.labels)
        except Exception as exc:
            await self.brake(f"the reads after the pass's writes failed ({error_words(exc)}), so they could not be "
                             "checked on a fresh plan: see the journal, then Start")
            return
        plan = plan_line_services(carriers, services, self.cfg.web.phone_base_url, labels,
                                  device_prefixes=self.cfg.phones.device_prefixes)
        problem = convergence_problem(selection, report.results, plan, labels=labels,
                                      phone_base_url=self.cfg.web.phone_base_url)
        if problem is not None:
            await self.brake(problem)

    async def _summary(self, began: float, started: float, report: Report | None, holds: Iterable[Hold], *,
                       waiting: int, since: Mapping[Hold, float] | None = None) -> None:
        """The pass summary in line_job (pass_summary). One that cannot be stored is logged: the
        page then shows the one before."""
        summary = pass_summary(at=began, seconds=self.clock() - started, report=report, holds=holds, waiting=waiting,
                               since=since)
        if self._note is not None:  # the run history counts the items held as the summary does
            self._note.held = summary.held
        try:
            await asyncio.to_thread(self.store.set_line_last_pass, summary)
        except Exception as exc:
            log.warning("line services: %s: the pass summary could not be stored (%s)", JOB, type(exc).__name__)
