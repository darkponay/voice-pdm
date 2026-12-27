"""The line services job (cucm/linejob.py). Its pure part: the per-phone limit and the holds until
the next Start, the 3-pass rule for removals, the convergence check, the hold and brake reasons,
Held Items' order and counts, and when the next pass is due. Then the job itself, its pass and its
loop, on PhoneAxl, FakeRis and a fake clock. Nothing is sent anywhere, and no clock is real: every
time is given (wall times for the write log and the holds, the job's monotonic clock for the
sightings and the schedule)."""

import asyncio
import inspect
import json
import logging
import random
import sqlite3
import threading
from dataclasses import dataclass, replace

import pytest

from voicepdm import cli, config, store
from voicepdm.cucm import lineapply, linejob, lineservices, soap
from voicepdm.cucm.axl import AxlClient, PhoneEntry
from voicepdm.cucm.lineapply import (
    ADD,
    AS_WANTED,
    ASKED,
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
    PARAMETERS,
    PHONE_WRITE,
    PROFILE,
    READ,
    REFUSED,
    REMAIN,
    REMOVE,
    RENAMED,
    REWRITE,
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
    Hold,
    ItemResult,
    Report,
    Selection,
    Stop,
    WriteItem,
)
from voicepdm.cucm.linejob import (
    BLIND_WINDOW_SECONDS,
    BRAKE_RETRY_SECONDS,
    CRASHED_TWICE,
    CUCM,
    FAULTED,
    GROUPS,
    HEARTBEAT_MAX_SECONDS,
    HELD_ITEMS_MAX,
    JOB,
    KEPT_EXTRA,
    LIMIT,
    MODEL_WAITS,
    OTHER_HOST,
    PASS_MAX_SECONDS,
    REMOVAL_PASSES,
    REMOVAL_WAITING,
    REMOVALS,
    SETTING,
    SIGHTING_SECONDS,
    SPACED,
    THIS_PASS,
    UNTIL_START,
    WRITE_SPACING_SECONDS,
    PhoneLimits,
    RemovalKey,
    Sightings,
    WrittenPhone,
    blind_count,
    brake_reason,
    carried_after,
    chains,
    clock_reason,
    convergence_problem,
    count_line,
    crashed_twice,
    error_words,
    exception_reason,
    fault_brake,
    fault_hold,
    faults_since_start,
    group_of,
    heartbeat_problem,
    interval_seconds,
    held_at_write,
    held_items,
    hold_of,
    item_line,
    item_of,
    job_holds,
    kept_extra_holds,
    kind_counts,
    limit_reason,
    line_hold_fields,
    model_hold,
    more_line,
    next_pass_at,
    other_host_holds,
    page_items,
    phone_limits,
    planned_devices,
    planned_removals,
    queued_at,
    removal_keys,
    start_holds,
    unsettled_reason,
    utc_text,
    waiting_removals,
    wall_time,
    written_phones,
)
from voicepdm.cucm.linejob import Job, pass_summary, refusal_reason
from voicepdm.cucm.lineservices import KeptExtra, wanted_service
from voicepdm.cucm.services import build_services, line_service_url
from voicepdm.filelock import FileLock
from voicepdm.store import LineHold, LineInFlight, LinePass, LineWrite, Store, StoreError
from tests.test_lineapply import (
    MENU,
    TRIED,
    FakeClock,
    FakeRis,
    PhoneAxl,
    X,
    Y,
    Z,
    choose,
    holds_of,
    number,
    on,
    phones_run,
    plan_of,
    read_run_file,
    unregistered,
    what,
)
from tests.test_lineservices import U5, U6, U7, U8, line, own_row, own_sub
from tests.test_services import U1, URL, service_row

T = 1_795_000_000.0  # a wall time (time.time())
WALL = T  # the wall time of the job's monotonic 0
MINUTE, HOUR, DAY = 60, 3600, 86400
INTERVAL = config.LINE_SYNC_MINUTES_DEFAULT * MINUTE  # the job's interval by default (phones.line_sync_minutes)
SEP1, SEP2, SEP3, SEP4, SEP99 = (f"SEP0000000000{i:02d}" for i in (1, 2, 3, 4, 99))
CLI = "command line (admin)"
LIMITED = ("written 2 times in 24 hours (the limit on System > Phone Settings): something undoes PDM's "
           "writes (Self Care, a change in CUCM, a directory renamed again, or a bug)")
NAME = "Élodie Cœur"  # a directory's label: a person's name, in service names and copy names


_ids = iter(range(1, 1_000_000))


def written(device, at, actor=JOB, outcome=DONE, op=PHONE_WRITE, **kw):
    """One row of the write log (store.line_writes)."""
    return LineWrite(next(_ids), actor, op, at, outcome, device=device if op == PHONE_WRITE else None, **kw)


def limits(log, at, *, n=2, started_at=None, held=(), devices=(SEP1,)):
    return phone_limits(devices, log, n=n, now=at, started_at=started_at, held=held)


def row_of(hold, at=T):
    """A hold until the next Start as line_hold keeps it."""
    return LineHold(**line_hold_fields(hold), at=at)


def phone_done(device, outcome=DONE):
    return ItemResult(WriteItem(PHONE_WRITE, device=device), outcome)


def report(results=(), *, stopped=None, left=0, held=()):
    return Report(tuple(results), tuple(held), stopped, left, None, 1.0)


# ----- The per-phone limit -------------------------------------------------------------------------


def test_the_spacing_lets_exactly_the_largest_setting_fit_in_a_day():
    assert WRITE_SPACING_SECONDS == 60 * MINUTE
    assert 24 * 3600 // WRITE_SPACING_SECONDS == config.MAX_LINE_WRITES_PER_DAY
    assert (SIGHTING_SECONDS, PASS_MAX_SECONDS, REMOVAL_PASSES, HELD_ITEMS_MAX) == (600, 900, 3, 20)


def test_the_per_phone_limit_with_n_2_holds_a_third_write_until_the_next_start():
    log = [written(SEP1, T)]
    held = limits(log, T + 59 * MINUTE)
    assert held.limited == () and [h.line() for h in held.spaced] == [
        f"{SEP1}: written 59 minutes ago: waits (60 minutes at least between two writes of a phone)"]
    assert held.spaced[0].kind == SPACED and group_of(SPACED) == THIS_PASS
    assert limits(log, T + 61 * MINUTE) == PhoneLimits()  # written
    log.append(written(SEP1, T + 61 * MINUTE))
    third = limits(log, T + 3 * HOUR)  # planned a third time within 24 hours
    assert third.spaced == () and [h.line() for h in third.limited] == [f"{SEP1}: {LIMITED}"]
    assert limits(log, T + 62 * MINUTE) == third  # the limit, not the spacing: only a Start releases it
    assert third.limited[0].kind == LIMIT and group_of(LIMIT) == UNTIL_START
    # Its line_hold row holds it however old the writes are: at t + 25 h the write log has none
    # left, and no second row is made.
    row = row_of(third.limited[0], T + 3 * HOUR)
    assert row.kind == store.LINE_HOLD_LIMIT and row.device == SEP1
    assert limits([], T + 25 * HOUR, held=[row]) == PhoneLimits() and start_holds([row]) == third.limited
    assert limits(log, T + 4 * HOUR, held=[row]) == PhoneLimits()
    # After a Start (which deletes the row): N more writes, never within 60 minutes of the last one.
    start = T + 91 * MINUTE
    assert limits(log, T + 101 * MINUTE, started_at=start).spaced  # 40 minutes after the last write
    assert limits(log, T + 122 * MINUTE, started_at=start) == PhoneLimits()
    log.append(written(SEP1, T + 122 * MINUTE))
    assert limits(log, T + 183 * MINUTE, started_at=start) == PhoneLimits()  # 1 since the Start
    log.append(written(SEP1, T + 183 * MINUTE))
    assert [h.reason for h in limits(log, T + 250 * MINUTE, started_at=start).limited] == [LIMITED]


def test_a_command_line_write_spaces_the_jobs_and_never_counts_toward_n():
    log = [written(SEP1, T, actor=CLI)]
    assert [h.reason for h in limits(log, T + 12 * MINUTE).spaced] == [
        "written 12 minutes ago from the command line: waits (60 minutes at least between two writes of a phone)"]
    assert limits(log, T + 60 * MINUTE) == PhoneLimits()  # 60 minutes on: free
    log += [written(SEP1, T + 2 * HOUR, actor=CLI), written(SEP1, T + 4 * HOUR, actor=CLI)]
    assert limits(log, T + 5 * HOUR, n=1) == PhoneLimits()  # 3 writes, none of them the job's
    log.append(written(SEP1, T + 5 * HOUR))
    assert [h.kind for h in limits(log, T + 6 * HOUR, n=1).limited] == [LIMIT]


@pytest.mark.parametrize("outcome", [IN_FLIGHT, DONE, FAULT, MAYBE_DONE, UNCHECKED, DIFFERS, NOT_BACK,
                                     "settled after a restart"])
def test_every_post_counts_one_never_checked_included(outcome):
    log = [written(SEP1, T, outcome=outcome)]
    assert [h.kind for h in limits(log, T + 2 * HOUR, n=1).limited] == [LIMIT]
    assert [h.kind for h in limits(log, T + 10 * MINUTE).spaced] == [SPACED]


def test_a_write_never_sent_counts_for_neither_rule():
    assert limits([written(SEP1, T, outcome=NOT_SENT)], T + MINUTE, n=1) == PhoneLimits()
    assert written_phones([written(SEP1, T, outcome=NOT_SENT)], now=T + MINUTE) == ()


@pytest.mark.parametrize("n", [1, 2, 3, config.MAX_LINE_WRITES_PER_DAY])
def test_the_job_writes_a_phone_n_times_then_holds_it(n):
    log = []
    for k in range(n):
        assert limits(log, T + k * HOUR, n=n) == PhoneLimits()  # exactly 60 minutes after the last: free
        log.append(written(SEP1, T + k * HOUR))
    assert [h.reason for h in limits(log, T + n * HOUR, n=n).limited] == [limit_reason(n)]
    assert limit_reason(1).startswith("written 1 time in 24 hours")
    with pytest.raises(ValueError):
        limits(log, T, n=0)


def test_n_counts_the_jobs_writes_since_the_later_of_the_last_start_and_24_hours_ago():
    log = [written(SEP1, T), written(SEP1, T + 2 * HOUR)]
    assert limits(log, T + DAY - 1).limited  # both within 24 hours
    assert limits(log, T + DAY + 1) == PhoneLimits()  # the first is more than 24 hours old
    assert limits(log, T + 4 * HOUR, started_at=T + HOUR) == PhoneLimits()  # one since the Start
    assert limits(log, T + 4 * HOUR, started_at=T - HOUR).limited


def test_a_start_later_than_now_counts_every_job_write_of_the_last_24_hours():
    """The wall clock stepped back 3 hours after a Start at T: the job's writes since then have
    times before the Start. They still count toward N (the safe side), not only the spacing."""
    log = [written(SEP1, T - 3 * HOUR), written(SEP1, T - 2 * HOUR)]  # both after the Start, by the real clock
    assert [h.reason for h in limits(log, T - HOUR, started_at=T).limited] == [LIMITED]
    assert limits(log, T - HOUR, started_at=T - 150 * MINUTE) == PhoneLimits()  # one since a Start not in the future


def test_only_that_phones_writes_count_by_any_spelling_and_a_clock_stepped_back_holds_it():
    log = [written("sep000000000001", T), written(SEP2, T),
           LineWrite(next(_ids), JOB, ADD, T, DONE, number=X), LineWrite(next(_ids), JOB, UPDATE, T, DONE, service=U5)]
    held = limits(log, T + 2 * HOUR, n=1, devices=(SEP1, "Sep000000000001", SEP3))
    assert [h.device for h in held.limited] == [SEP1] and held.spaced == ()  # once, as the plan spells it
    # A write recorded later than now (the clock stepped back): held, the safe side.
    assert [h.reason for h in limits([written(SEP1, T + 10 * MINUTE)], T).spaced] == [
        "written less than a minute ago: waits (60 minutes at least between two writes of a phone)"]


def test_the_phones_a_plan_writes_are_every_device_with_a_change_once_each():
    plan, _ = gone_number()
    assert planned_devices(plan) == (SEP1, SEP2)
    renames, _ = lost_line([SEP3, SEP1])
    assert planned_devices(renames) == (SEP1, SEP3)


def test_the_phones_written_in_24_hours_are_the_jobs_newest_first():
    log = [written(SEP1, T), written(SEP2, T + HOUR), written(SEP1, T + 2 * HOUR),
           written(SEP1, T + 3 * HOUR, actor=CLI),
           written(SEP3, T - 2 * DAY), written(SEP4, T, outcome=NOT_SENT)]
    assert written_phones(log, now=T + 4 * HOUR) == (WrittenPhone(SEP1, 2, T + 2 * HOUR),
                                                     WrittenPhone(SEP2, 1, T + HOUR))


# ----- The holds until the next Start (line_hold) -------------------------------------------------

QUOTED = f"SOAP fault soapenv:Server: Could not insert new row - duplicate value '{NAME}' in a UNIQUE INDEX column"
FAULT_WORDS = "Could not insert new row - duplicate value"


def faulted(op, **item):
    return ItemResult(WriteItem(op, **item), FAULT, f"refused by CUCM: {lineapply.cut(QUOTED)}", QUOTED)


def test_a_soap_fault_holds_its_item_until_the_next_start_with_its_first_words_only():
    then = ": tried once more after the next Start"
    assert fault_hold(faulted(PHONE_WRITE, device=SEP1)) == Hold(
        FAULTED, f"its write got a SOAP fault ({FAULT_WORDS}){then}", device=SEP1)
    assert fault_hold(faulted(ADD, number=X)) == Hold(
        FAULTED, f"its service add got a SOAP fault ({FAULT_WORDS}){then}", number=X)
    update = fault_hold(faulted(UPDATE, number=Z, service=U8))
    assert update == Hold(FAULTED, f"its update for {Z} got a SOAP fault ({FAULT_WORDS}){then}", service=U8)
    assert update.line() == f"service {U8[:8]}: its update for {Z} got a SOAP fault ({FAULT_WORDS}){then}"
    assert fault_hold(faulted(REMOVE, number=Z, service=U8)).reason.startswith(f"its removal for {Z} got a SOAP fault")
    for bad in (phone_done(SEP1), faulted(PHONE_WRITE), faulted(UPDATE, number=Z)):
        with pytest.raises(ValueError):
            fault_hold(bad)


def test_holds_until_the_next_start_keep_out_a_phone_or_a_number_with_its_phones():
    plan = plan_of([*on(SEP1, X), *on(SEP2, X), *on(SEP3, Y)])
    rows = [row_of(fault_hold(faulted(PHONE_WRITE, device=SEP1))), row_of(fault_hold(faulted(ADD, number=Y)), T + 1)]
    assert what(choose(plan, held=start_holds(rows))) == {"adds": [X], "updates": [], "removals": [],
                                                          "phones": {SEP2: [(SUBSCRIBE, X)]}}
    assert faults_since_start(rows) == 2 and fault_brake(rows) is None


def test_the_third_soap_fault_since_the_last_start_brakes():
    rows = [row_of(fault_hold(faulted(PHONE_WRITE, device=SEP1)), T),
            row_of(Hold(LIMIT, LIMITED, device=SEP2), T + 1),
            row_of(fault_hold(faulted(ADD, number=X)), T + 2),
            row_of(fault_hold(faulted(UPDATE, number=Z, service=U8)), T + 3)]
    assert faults_since_start(rows) == 3
    assert fault_brake(rows) == (f"3 SOAP faults since the last Start, the last on service {U8[:8]}: see Held Items, "
                                 "then Start")
    assert fault_brake(rows[:3]) is None


def test_the_first_phone_of_a_model_done_holds_the_rest_of_it_until_the_next_start():
    rows = [*on(SEP1, X), *on(SEP2, X), *on(SEP3, X), *on(SEP4, Y)]
    plan = plan_of(rows)
    sccp = {"model": "Cisco 7925", "protocol": "SCCP"}
    holds = holds_of(plan, changed={SEP2: sccp, SEP3: sccp})
    selection = choose(plan, holds=holds, tried={("Cisco 8845", "SIP")})
    assert selection.first == SEP2
    hold = model_hold(selection, [phone_done(SEP2)])
    assert hold.line() == ("Cisco 7925 SCCP: first phone written: SEP000000000002; check its screen, then click "
                           "Start Processing (Stop Processing first, if the job is started): the rest of the model "
                           "waits until then")
    assert (hold.model, hold.protocol, hold.device) == ("Cisco 7925", "SCCP", None)
    for outcome in (FAULT, MAYBE_DONE, UNCHECKED, NOT_BACK, NOT_CONFIRMED):  # no hold: it brakes, or tries again
        assert model_hold(selection, [phone_done(SEP2, outcome)]) is None
    assert model_hold(selection, []) is None
    assert model_hold(choose(plan, holds=holds, tried=TRIED), [phone_done(SEP1)]) is None  # no first phone
    # The next pass: the model is tried now, and the rest of it still waits for a Start.
    after = choose(plan, holds=holds, tried=TRIED, held=start_holds([row_of(hold)]))
    assert set(what(after)["phones"]) == {SEP1, SEP4}


def test_the_holds_until_the_next_start_fit_line_hold_and_read_back_the_same(tmp_path):
    holds = [Hold(LIMIT, LIMITED, device=SEP1), fault_hold(faulted(PHONE_WRITE, device=SEP2)),
             fault_hold(faulted(ADD, number=X)), fault_hold(faulted(UPDATE, number=Z, service=U8)),
             fault_hold(faulted(REMOVE, number=Z, service=U8)),
             Hold(MODEL_WAITS, "first phone written: SEP000000000003; check its screen, then Start", model="Cisco 7925",
                  protocol="SCCP")]
    db = store.Store(tmp_path / "voice-pdm.db")
    try:
        for i, hold in enumerate(holds):
            db.add_line_hold(**line_hold_fields(hold), now=T + i)
        assert start_holds(db.line_holds()) == tuple(holds)
        assert faults_since_start(db.line_holds()) == 4
        # A pass summary's items and kinds read back as stored.
        items = (Hold(SPACED, "written 5 minutes ago: waits", device=SEP4),
                 Hold(PROFILE, "a device profile", device="UDP1"))
        summary = LinePass(at=T, seconds=2.5, held=2, kinds=kind_counts(items), items=held_items(items, at=T))
        db.set_line_last_pass(summary)
        assert db.line_job().last_pass == summary
    finally:
        db.close()
    with pytest.raises(ValueError):
        line_hold_fields(Hold(SPACED, "written 5 minutes ago: waits", device=SEP1))


# ----- The 3-pass rule -------------------------------------------------------------------------------


def lost_line(devices=(SEP1,), *, back=False, rename=False):
    """Each of `devices` lost +33140000900 (Y), and keeps +33140000101 (X): its list row of Y's
    service is unsubscribed (SEP…99 keeps Y). `back`: the line is back on them. `rename`: their
    copies of X have a Self Care name, rewritten to the directory's ("Bureau")."""
    rows = [*on(SEP99, Y), *(r for d in devices for r in (on(d, X, Y) if back else on(d, X)))]
    copy = "Mon nom" if rename else "Bureau"
    services = build_services([own_row(U5, X, "Bureau"), own_row(U6, Y)],
                              [own_sub(U6, SEP99, Y), *(own_sub(U5, d, X, copy) for d in devices),
                               *(own_sub(U6, d, Y) for d in devices)], now=0)
    return plan_of(rows, services, {X: "Bureau"}), services


def gone_number(devices=(SEP1, SEP2)):
    """+33140000555 (Z) is on no line any more: its service U8 is removed once its rows on
    `devices` are unsubscribed; each of them keeps +33140000101 (X)."""
    rows = [r for d in devices for r in on(d, X)]
    services = build_services([own_row(U5, X), own_row(U8, Z)],
                              [*(own_sub(U5, d, X) for d in devices), *(own_sub(U8, d, Z) for d in devices)], now=0)
    return plan_of(rows, services), services


def a_pass(seen, plan, services, at, *, writes=(), labels=None, **kw):
    """One pass at `at` on the job's monotonic clock, from its plan: the sightings, the job's
    holds, then the selection."""
    seen.see(removal_keys(plan), at, WALL + at)
    holds = job_holds(plan, seen, line_holds=(), writes=writes, n=2, now=WALL + at, started_at=None)
    labels = {X: "Bureau"} if labels is None else labels
    return choose(plan, services, labels=labels, held=holds.held, **kw), holds


def test_an_unsubscription_is_written_at_its_third_pass_ten_minutes_apart():
    plan, services = lost_line()
    seen = Sightings()
    for at, k in ((0, 1), (600, 2)):
        selection, holds = a_pass(seen, plan, services, at)
        assert selection.empty
        assert [w.hold.line() for w in holds.waiting] == [
            f"{SEP1}: unsubscribe from {Y} (service {U6[:8]}): seen in {k} of 3 passes"]
        assert holds.waiting[0].since == WALL and holds.since == {holds.waiting[0].hold: WALL}
        assert group_of(holds.waiting[0].hold.kind) == REMOVALS
    selection, holds = a_pass(seen, plan, services, 1200)
    assert holds.waiting == () and what(selection)["phones"] == {SEP1: [(UNSUBSCRIBE, Y)]}


def test_a_pass_that_lacks_a_removal_forgets_it_and_its_sightings_start_again_at_1():
    plan, services = lost_line()
    back, _ = lost_line(back=True)
    assert removal_keys(back) == ()
    seen = Sightings()
    a_pass(seen, plan, services, 0)
    a_pass(seen, plan, services, 600)
    selection, holds = a_pass(seen, back, services, 1200)  # the line is back: nothing written
    assert selection.empty and holds.waiting == () and len(seen) == 0
    _, holds = a_pass(seen, plan, services, 1800)
    assert [(w.seen, w.since) for w in holds.waiting] == [(1, WALL + 1800)]


def test_a_pass_whose_reads_fail_changes_nothing_and_a_start_or_a_restart_starts_again_at_1():
    plan, services = lost_line()
    seen = Sightings()
    a_pass(seen, plan, services, 0)
    a_pass(seen, plan, services, 600)
    # The pass at 1200 failed its reads: it never calls see(), so the counts stay.
    selection, _ = a_pass(seen, plan, services, 1800)
    assert what(selection)["phones"] == {SEP1: [(UNSUBSCRIBE, Y)]}
    for start in (seen.clear, None):  # a Start; a restart of PDM (a new memory)
        fresh = seen if start else Sightings()
        if start:
            start()
        _, holds = a_pass(fresh, plan, services, 2400)
        assert [w.seen for w in holds.waiting] == [1]
    # A removal never seen (see() not called for this plan) waits too.
    assert [w.seen for w in waiting_removals(plan, Sightings())] == [0]


def test_a_number_gone_for_two_passes_keeps_its_service_and_rows_and_both_go_at_the_third():
    plan, services = gone_number()
    seen = Sightings()
    for at, k in ((0, 1), (600, 2)):
        selection, holds = a_pass(seen, plan, services, at, labels={})
        assert selection.empty
        assert [w.hold.line() for w in holds.waiting] == [
            f"{SEP1}: unsubscribe from {Z} (service {U8[:8]}): seen in {k} of 3 passes",
            f"{SEP2}: unsubscribe from {Z} (service {U8[:8]}): seen in {k} of 3 passes",
            f"service {U8[:8]}: to remove (no desk phone's line has {Z} any more): seen in {k} of 3 passes"]
        assert holds.waiting[2].hold.number is None  # it keeps out the removal and its phones, not the number
    selection, _ = a_pass(seen, plan, services, 1200, labels={})
    assert what(selection) == {"adds": [], "updates": [], "removals": [U8],
                               "phones": {SEP1: [(UNSUBSCRIBE, Z)], SEP2: [(UNSUBSCRIBE, Z)]}}
    # One of its rows held by the 60-minute spacing at the third pass: "1 subscription remains".
    seen = Sightings()
    a_pass(seen, plan, services, 0, labels={})
    a_pass(seen, plan, services, 600, labels={})
    selection, holds = a_pass(seen, plan, services, 1200, labels={}, writes=[written(SEP2, WALL + 1200 - 10 * MINUTE)])
    assert what(selection) == {"adds": [], "updates": [], "removals": [], "phones": {SEP1: [(UNSUBSCRIBE, Z)]}}
    assert [h.line() for h in selection.held] == [
        f"{SEP2}: written 10 minutes ago: waits (60 minutes at least between two writes of a phone)",
        f"service {U8[:8]}: 1 subscription remains: it is removed once it has none"]
    assert [h.kind for h in holds.spaced] == [SPACED] and group_of(REMAIN) == THIS_PASS


def test_forty_phones_losing_their_line_at_once_are_all_unsubscribed_at_the_third_pass():
    devices = [f"SEP{i:012d}" for i in range(1, 41)]
    plan, services = lost_line(devices)
    seen = Sightings()
    for at in (0, 600):
        selection, holds = a_pass(seen, plan, services, at)
        assert selection.empty and len(holds.waiting) == 40
    selection, holds = a_pass(seen, plan, services, 1200)
    assert holds.waiting == () and len(selection.phones) == 40 and selection.left == 0
    assert {op for p in selection.phones for op, _ in p.changes()} == {UNSUBSCRIBE}


def test_a_duplicate_service_and_its_rows_wait_for_their_passes_too():
    services = build_services([own_row(U5, X), own_row(U6, X)],
                              [own_sub(U5, SEP1, X), own_sub(U5, SEP2, X), own_sub(U6, SEP1, X)], now=0)
    plan = plan_of([*on(SEP1, X), *on(SEP2, X)], services)
    (removal,) = plan.remove
    assert removal.service.uuid == U6 and [c.device for c in removal.devices] == [SEP1]
    assert [(r.key, r.extra) for r in planned_removals(plan)] == [(RemovalKey(U6, SEP1), False), (RemovalKey(U6), True)]
    seen = Sightings()
    for at, k in ((0, 1), (600, 2)):
        selection, holds = a_pass(seen, plan, services, at, labels={})
        assert selection.empty
        assert [w.hold.line() for w in holds.waiting] == [
            f"{SEP1}: unsubscribe from {X} (service {U6[:8]}): seen in {k} of 3 passes",
            f"service {U6[:8]}: to remove (a second service of PDM's for {X}): seen in {k} of 3 passes"]
    selection, _ = a_pass(seen, plan, services, 1200, labels={})
    assert what(selection) == {"adds": [], "updates": [], "removals": [U6], "phones": {SEP1: [(UNSUBSCRIBE, X)]}}


def test_a_phone_with_a_waiting_removal_and_a_rename_waits_whole_then_gets_one_write():
    plan, services = lost_line(rename=True)
    assert [(c.device, c.number) for c in plan.rewrite] == [(SEP1, X)]
    seen = Sightings()
    for at in (0, 600):
        selection, _ = a_pass(seen, plan, services, at)
        assert selection.empty  # its rename waits with its removal
    selection, _ = a_pass(seen, plan, services, 1200)
    assert what(selection)["phones"] == {SEP1: [(REWRITE, X), (UNSUBSCRIBE, Y)]}  # one write, one restart


def test_passes_chained_at_once_count_one_sighting_and_never_hurry_a_removal():
    plan, services = lost_line()
    seen = Sightings()
    # Three passes of service adds, each ended on its cap within a minute (a first Start).
    for at in (0, 20, 40):
        selection, holds = a_pass(seen, plan, services, at)
        assert selection.empty and [w.seen for w in holds.waiting] == [1]
    # Counted again at 600, then not before 1200: 1150 is only 550 s after the counted one.
    for at, k in ((600, 2), (700, 2), (1150, 2)):
        selection, holds = a_pass(seen, plan, services, at)
        assert selection.empty and [w.seen for w in holds.waiting] == [k]
    selection, holds = a_pass(seen, plan, services, 1200)  # 1200 s after its first sighting
    assert holds.waiting == () and what(selection)["phones"] == {SEP1: [(UNSUBSCRIBE, Y)]}
    # A chained pass whose plan lacks the removal forgets it.
    seen = Sightings()
    a_pass(seen, plan, services, 0)
    a_pass(seen, plan, services, 600)
    back, _ = lost_line(back=True)
    a_pass(seen, back, services, 610)
    _, holds = a_pass(seen, plan, services, 1200)
    assert [w.seen for w in holds.waiting] == [1]


def test_the_sightings_count_on_the_jobs_monotonic_clock_never_the_wall_clock():
    key = RemovalKey(U6, SEP1)
    seen = Sightings()
    seen.see([key], 0, wall=WALL)
    seen.see([key], 600, wall=WALL - DAY)  # the wall clock stepped back a day
    assert seen.count(key) == 2 and seen.get(key).since == WALL
    seen.see([key], 900, wall=WALL + 10 * DAY)  # 10 days on the wall clock, 300 s on the job's
    assert seen.count(key) == 2 and seen.get(key).last == 600
    seen.see([key, key], 1200)
    assert seen.count(key) == 3 and seen.count(RemovalKey(U6)) == 0


def test_seeded_random_a_removal_counts_only_sightings_ten_minutes_apart_in_an_unbroken_run():
    rng = random.Random(20261129)
    key = RemovalKey(U6, SEP1)
    for _ in range(300):
        seen, now, counted = Sightings(), 0.0, []  # counted: the counted sightings of the current run
        for _ in range(40):
            now += rng.choice((0, 1, 20, 300, 599, 600, 601, 900, 1200))
            draw = rng.random()
            if draw < 0.75:  # a pass that plans the removal
                seen.see([key], now)
                if not counted or now - counted[-1] >= SIGHTING_SECONDS:
                    counted.append(now)
            elif draw < 0.9:  # a pass that lacks it: forgotten
                seen.see([RemovalKey(U8)], now)
                counted = []
            # else: a pass whose reads failed: see() is not called, nothing changes
            assert seen.count(key) == len(counted)
            if seen.count(key) >= REMOVAL_PASSES:
                assert now - counted[0] >= 2 * SIGHTING_SECONDS  # 20 minutes at the earliest


# ----- The convergence check ------------------------------------------------------------------------


def converges(selection, results, plan, labels=None):
    return convergence_problem(selection, results, plan, labels=labels or {}, phone_base_url=URL)


NOT_CONVERGING = "(a bug): a change written and checked in the pass is planned again"


def test_a_phones_change_written_and_checked_then_planned_again_brakes():
    rows = on(SEP1, X)
    labels = {X: "Bureau"}
    services = build_services([own_row(U5, X, "Bureau")], [own_sub(U5, SEP1, X, "Mon nom")], now=0)
    plan = plan_of(rows, services, labels)
    selection = choose(plan, services, labels=labels)
    assert what(selection)["phones"] == {SEP1: [(REWRITE, X)]}
    done = [phone_done(SEP1)]
    assert converges(selection, done, plan, labels) == f"PDM's plan does not converge on {SEP1} {NOT_CONVERGING}"
    fixed = build_services([own_row(U5, X, "Bureau")], [own_sub(U5, SEP1, X, "Bureau")], now=0)
    assert converges(selection, done, plan_of(rows, fixed, labels), labels) is None
    # The label renamed during the pass: a new change, not the same one planned again.
    assert converges(selection, done, plan_of(rows, fixed, {X: "Accueil"}), {X: "Accueil"}) is None
    # A write not done and checked counts for nothing: it brakes, or is held, by itself.
    for outcome in (FAULT, REFUSED, MAYBE_DONE, UNCHECKED, DIFFERS, NOT_BACK, NOT_CONFIRMED):
        assert converges(selection, [phone_done(SEP1, outcome)], plan, labels) is None


def test_a_subscription_then_a_rewrite_to_the_same_names_is_the_same_change_planned_again():
    rows = on(SEP1, X)
    plan = plan_of(rows)
    selection = choose(plan)
    assert what(selection) == {"adds": [X], "updates": [], "phones": {SEP1: [(SUBSCRIBE, X)]}, "removals": []}
    done = [ItemResult(WriteItem(ADD, number=X, service=U7), DONE), phone_done(SEP1)]
    seen_other = build_services([own_row(U7, X)], [own_sub(U7, SEP1, X, "Autre")], now=0)  # SQL's view differs
    assert converges(selection, done, plan_of(rows, seen_other)) == (
        f"PDM's plan does not converge on {SEP1} {NOT_CONVERGING}")
    assert converges(selection, done, plan_of(rows, build_services([own_row(U7, X)], [own_sub(U7, SEP1, X)], now=0))) \
        is None
    # The add planned again (its service not read): the number and its phone.
    assert converges(selection, done, plan) == (
        f"PDM's plan does not converge on {X} (and 1 more) {NOT_CONVERGING}")


def test_a_service_update_or_removal_written_and_planned_again_brakes():
    rows = on(SEP1, Z)
    services = build_services([own_row(U8, Z, "Ancien")], [], now=0)
    plan = plan_of(rows, services, {Z: "Nouveau"})
    selection = choose(plan, services, labels={Z: "Nouveau"})
    assert what(selection)["updates"] == [Z]
    updated = [ItemResult(WriteItem(UPDATE, number=Z, service=U8), DONE)]
    assert converges(selection, updated, plan, {Z: "Nouveau"}) == (
        f"PDM's plan does not converge on service {U8[:8]} {NOT_CONVERGING}")
    assert converges(selection, updated, plan_of(rows, services, {Z: "Encore"}), {Z: "Encore"}) is None
    gone = plan_of(on(SEP1, X), build_services([own_row(U8, Z)], [], now=0))
    removed = [ItemResult(WriteItem(REMOVE, number=Z, service=U8), DONE)]
    assert [r.service.uuid for r in gone.remove] == [U8]
    assert converges(choose(gone), removed, gone) == (
        f"PDM's plan does not converge on service {U8[:8]} {NOT_CONVERGING}")
    assert converges(choose(gone), removed, plan_of(on(SEP1, X))) is None


def test_a_rename_of_a_subscribed_service_converges_once_its_phones_copies_are_rewritten():
    """The rename goes with its phones' rewrites in one pass; the pass's fresh plan is then
    empty for the number. Copies still stale on the phones written mean the pass did not converge."""
    rows = [*on(SEP1, X), *on(SEP3, X)]
    labels = {X: "Accueil"}
    before = build_services([own_row(U5, X, "Bureau")], [own_sub(U5, SEP1, X, "Bureau"), own_sub(U5, SEP3, X, "Bureau")],
                            now=0)
    plan = plan_of(rows, before, labels)
    selection = choose(plan, before, labels=labels)
    assert what(selection) == {"adds": [], "updates": [X], "phones": {SEP1: [(REWRITE, X)], SEP3: [(REWRITE, X)]},
                               "removals": []}
    done = [ItemResult(WriteItem(UPDATE, number=X, service=U5), DONE), phone_done(SEP1), phone_done(SEP3)]
    after = build_services([own_row(U5, X, "Accueil")],
                           [own_sub(U5, SEP1, X, "Accueil"), own_sub(U5, SEP3, X, "Accueil")], now=0)
    assert converges(selection, done, plan_of(rows, after, labels), labels) is None
    stale = build_services([own_row(U5, X, "Accueil")],
                           [own_sub(U5, SEP1, X, "Bureau"), own_sub(U5, SEP3, X, "Bureau")], now=0)
    assert converges(selection, done, plan_of(rows, stale, labels), labels) is not None


def test_the_convergence_check_ignores_the_removals_that_wait():
    rows = [*on(SEP99, Y), *on(SEP1, X), *on(SEP3, X)]
    services = build_services([own_row(U5, X, "Bureau"), own_row(U6, Y)],
                              [own_sub(U6, SEP99, Y), own_sub(U5, SEP1, X, "Bureau"), own_sub(U6, SEP1, Y)], now=0)
    plan = plan_of(rows, services, {X: "Bureau"})
    seen = Sightings()
    selection, holds = a_pass(seen, plan, services, 0)
    assert what(selection)["phones"] == {SEP3: [(SUBSCRIBE, X)]} and len(holds.waiting) == 1
    after = build_services([own_row(U5, X, "Bureau"), own_row(U6, Y)],
                           [own_sub(U6, SEP99, Y), own_sub(U5, SEP1, X, "Bureau"), own_sub(U6, SEP1, Y),
                            own_sub(U5, SEP3, X, "Bureau")], now=0)
    assert converges(selection, [phone_done(SEP3)], plan_of(rows, after, {X: "Bureau"}), {X: "Bureau"}) is None


# ----- Reasons: services by uuid only ---------------------------------------------------------------


def test_no_reason_of_the_job_names_a_service_a_label_or_a_copy_name():
    """A stale copy, an extra service kept for its Service URL buttons, a number on another host
    and waiting removals, on services named after a label: the job's reasons name uuids."""
    other = line_service_url("http://other.example.net/pdm", X)
    services = build_services(
        [own_row(U5, Y, NAME), own_row(U6, Y, NAME), own_row(U7, X, NAME) | {"url": other}],
        [own_sub(U5, SEP1, Y, NAME), own_sub(U5, SEP2, Y, NAME), own_sub(U5, SEP2, Y, NAME, button="2"),
         own_sub(U6, SEP1, Y, NAME, button="3"), own_sub(U6, SEP3, Y, NAME), own_sub(U7, SEP4, X, NAME)], now=0)
    plan = plan_of([*on(SEP1, Y), *on(SEP2, Y), *on(SEP4, X)], services, {Y: NAME, X: NAME})
    assert plan.kept_extras == (KeptExtra(Y, U6, U5, 1),) and [s.uuid for s in plan.other_host] == [U7]
    assert any(NAME in text for text in plan.held)  # the planner's note quotes it: the job never copies it
    kept = kept_extra_holds(plan)
    assert [h.line() for h in kept] == [f"service {U6[:8]}: a second service of PDM's for {Y}, kept: 1 Service "
                                        f"URL button uses it (bind it to service {U5[:8]} in CUCM first)"]
    assert [h.line() for h in other_host_holds(plan)] == [
        f"{X}: its service {U7[:8]} points to another host than web.phone_base_url (another PDM, or a changed "
        "base URL?): held with its phones"]
    stale = lineapply.stale_hold(SEP1, lineapply.PhoneEntry(U8, NAME, NAME, "http://old.example/x", 0), {U8: None})
    holds = [*kept, *other_host_holds(plan), *(w.hold for w in waiting_removals(plan, Sightings())), stale,
             fault_hold(faulted(PHONE_WRITE, device=SEP1)),
             *job_holds(plan, Sightings(), line_holds=(), writes=[written(SEP1, T)], n=2, now=T + MINUTE,
                        started_at=None).held]
    texts = [h.line() for h in holds] + [item_line(i) for i in held_items(holds, at=T)]
    texts.append(count_line([], kind_counts(holds), n=2))
    assert len(texts) > 10 and not [t for t in texts if NAME in t or "Élodie" in t or "Cœur" in t]
    # The extra kept is shown with CUCM's holds; it is never given to select: it keeps nothing out.
    assert group_of(KEPT_EXTRA) == CUCM and not set(kept) & set(job_holds(
        plan, Sightings(), line_holds=(), writes=(), n=2, now=T, started_at=None).held)


def test_a_number_whose_own_service_points_to_another_host_is_held_with_its_phones():
    other = line_service_url("http://other.example.net/pdm", X)
    services = build_services([own_row(U7, X) | {"url": other}], [], now=0)
    plan = plan_of([*on(SEP1, X), *on(SEP2, Y)], services)
    assert what(choose(plan, services)) == {"adds": [Y], "updates": [X], "removals": [],
                                            "phones": {SEP1: [(SUBSCRIBE, X)], SEP2: [(SUBSCRIBE, Y)]}}
    (hold,) = other_host_holds(plan)
    assert (hold.kind, hold.number, hold.service) == (OTHER_HOST, X, U7) and group_of(OTHER_HOST) == THIS_PASS
    selection = choose(plan, services, held=job_holds(plan, Sightings(), line_holds=(), writes=(), n=2, now=T,
                                                      started_at=None).held)
    assert what(selection) == {"adds": [Y], "updates": [], "removals": [], "phones": {SEP2: [(SUBSCRIBE, Y)]}}
    assert selection.held == (hold,)


def test_kept_extras_say_how_many_buttons_use_them():
    plan = replace(plan_of(on(SEP1, Y)), kept_extras=(KeptExtra(Y, U6, U5, 3),))
    assert [h.reason for h in kept_extra_holds(plan)] == [
        f"a second service of PDM's for {Y}, kept: 3 Service URL buttons use it (bind them to service "
        f"{U5[:8]} in CUCM first)"]


# ----- Held Items (3.19) -------------------------------------------------------------------------------

# Each kind of select's and the engine's holds, in the group the page lists it in: CUCM's come back at
# every pass until someone changes CUCM; this pass's go, or come back, by themselves.
ENGINE_KINDS = {
    NOT_READ: THIS_PASS, RENAMED: THIS_PASS, PROFILE: CUCM, NOT_PHONE: CUCM, NOT_DESK_PHONE: CUCM, NO_MODEL: CUCM,
    EM_LOGIN: CUCM, PARAMETERS: CUCM, BUTTONS: CUCM, ENTRY: CUCM, DUPLICATE: CUCM, STALE: CUCM,
    UPDATE_SUBSCRIBED: CUCM, NEEDS_UPDATE: THIS_PASS, REMAIN: THIS_PASS, NO_PKID: CUCM, DESCRIBED: CUCM, BODY: CUCM,
    SERVICE_WAITS: THIS_PASS, UNREADABLE: THIS_PASS, CHANGED: THIS_PASS, AS_WANTED: THIS_PASS, EMPTY_LIST: CUCM,
    UNREGISTERED: THIS_PASS, LEFT_OUT: SETTING,
}
JOB_KINDS = {LIMIT: UNTIL_START, FAULTED: UNTIL_START, MODEL_WAITS: UNTIL_START, REMOVAL_WAITING: REMOVALS,
             SPACED: THIS_PASS, OTHER_HOST: THIS_PASS, KEPT_EXTRA: CUCM}


def test_every_kind_of_hold_has_its_group_in_the_pages_order():
    assert GROUPS == (UNTIL_START, REMOVALS, THIS_PASS, CUCM, SETTING)
    assert {kind: group_of(kind) for kind in (*ENGINE_KINDS, *JOB_KINDS)} == ENGINE_KINDS | JOB_KINDS
    assert group_of("a kind a later version adds") == CUCM
    # Those until the next Start are line_hold's kinds, and only those.
    assert {hold_of(LineHold(kind, "a reason", T, device=SEP1)).kind for kind in store.LINE_HOLD_KINDS} == {
        kind for kind, group in JOB_KINDS.items() if group == UNTIL_START}
    for kind, group in JOB_KINDS.items():
        if kind == MODEL_WAITS:
            hold = Hold(kind, "a reason", model="Cisco 8845", protocol="SIP")
        else:
            hold = Hold(kind, "a reason", device=SEP1)
        if group == UNTIL_START:
            assert hold_of(row_of(hold)) == hold
        else:
            with pytest.raises(ValueError):
                line_hold_fields(hold)


def test_held_items_list_the_holds_that_need_a_start_first_however_many_cucm_holds_there_are():
    # 30 device profiles with a masked line (CUCM's holds), and a phone held after N writes.
    rows = [*on(SEP1, X), *(line(f"UDP{i:03d}", "2101", X, tkclass="254", profiletype="1") for i in range(30))]
    plan = plan_of(rows)
    limit = row_of(Hold(LIMIT, LIMITED, device=SEP2), T - HOUR)
    selection = choose(plan, held=start_holds([limit]))
    assert [h.kind for h in selection.held] == [PROFILE] * 30
    summary = LinePass(at=T, seconds=1.0, held=30, kinds=kind_counts(selection.held),
                       items=held_items(selection.held, at=T))
    assert len(summary.items) == 20 and summary.kinds == {PROFILE: 30}
    shown, more = page_items([limit], summary)
    assert item_line(shown[0]) == f"{SEP2}: {LIMITED}" and shown[0].kind == LIMIT and shown[0].at == T - HOUR
    assert len(shown) == 20 and {i.kind for i in shown[1:]} == {PROFILE} and more == 11
    assert more_line(more) == "and 11 more, counted by kind on the first line" and more_line(0) is None
    assert count_line([limit], summary.kinds, n=2) == (
        "Until the next Start: 1 (1 written 2 times in 24 hours); removals waiting: 0; this pass: 0; CUCM's: 30 "
        "(30 device profile); left out on Phone Settings: 0")
    # Then a SOAP fault and a model waiting for its check, before any removal waiting; the removals
    # waiting before this pass's holds, and those before CUCM's.
    fault = row_of(fault_hold(faulted(PHONE_WRITE, device=SEP3)), T - 2 * HOUR)
    model = row_of(Hold(MODEL_WAITS, "first phone written: SEP000000000005; check its screen, then Start",
                        model="Cisco 7925", protocol="SCCP"), T - 3 * HOUR)
    others = [*selection.held, Hold(REMOVAL_WAITING, f"unsubscribe from {Y}: seen in 1 of 3 passes", device=SEP4),
              Hold(SPACED, "written 5 minutes ago: waits", device="SEP000000000006"),
              Hold(UNREGISTERED, "not registered: waits for the next run or pass", device="SEP000000000007")]
    summary = LinePass(at=T, seconds=1.0, kinds=kind_counts(others), items=held_items(others, at=T))
    shown, more = page_items([model, fault, limit], summary)  # line_hold's rows come oldest first
    assert [i.kind for i in shown[:7]] == [LIMIT, FAULTED, MODEL_WAITS, REMOVAL_WAITING, SPACED, UNREGISTERED, PROFILE]
    assert len(shown) == 20 and more == 3 + 33 - 20
    assert count_line([model, fault, limit], summary.kinds, n=2) == (
        "Until the next Start: 3 (1 written 2 times in 24 hours, 1 SOAP fault, 1 model waiting for its check); "
        "removals waiting: 1; this pass: 2 (1 written less than 60 minutes ago, 1 not registered); CUCM's: 30 "
        "(30 device profile); left out on Phone Settings: 0")
    assert count_line([limit], {}) == ("Until the next Start: 1 (1 at the per-phone limit); removals waiting: 0; this "
                                       "pass: 0; CUCM's: 0; left out on Phone Settings: 0")


def test_a_pass_summarys_items_leave_out_the_holds_until_the_next_start_and_count_each_hold_once():
    limit = Hold(LIMIT, LIMITED, device=SEP1)
    stale = Hold(STALE, f"stale copy of service {U8[:8]}: Update Subscriptions on it in CUCM first", device=SEP2,
                 service=U8)
    waiting = Hold(REMOVAL_WAITING, f"unsubscribe from {Y}: seen in 2 of 3 passes", device=SEP3)
    items = held_items([stale, limit, waiting, stale], at=T, since={waiting: T - 600})
    assert items == (item_of(waiting, T - 600), item_of(stale, T))
    assert kind_counts([stale, limit, waiting, stale]) == {REMOVAL_WAITING: 1, STALE: 1}
    assert len(held_items([Hold(PROFILE, "a device profile", device=f"UDP{i}") for i in range(30)], at=T)) == 20
    assert page_items([], None) == ((), 0)


def test_seeded_random_held_items_keep_their_order_and_their_counts():
    rng = random.Random(1129)
    kinds = [kind for kind, group in (ENGINE_KINDS | JOB_KINDS).items() if group != UNTIL_START]
    kinds.append("a kind a later version adds")
    for _ in range(200):
        holds = [Hold(rng.choice(kinds), f"reason {i}", device=f"SEP{rng.randrange(10 ** 6):012d}")
                 for i in range(rng.randrange(60))]
        holds += holds[: rng.randrange(5)]  # some found twice (select's, then the engine's)
        rows = [LineHold(rng.choice(store.LINE_HOLD_KINDS), f"start {i}", T - rng.randrange(DAY),
                         device=f"SEP{rng.randrange(10 ** 6):012d}") for i in range(rng.randrange(25))]
        summary = LinePass(at=T, seconds=1.0, kinds=kind_counts(holds), items=held_items(holds, at=T))
        shown, more = page_items(rows, summary)
        total = len(rows) + len(set(holds))
        assert len(shown) == min(HELD_ITEMS_MAX, total) and more == total - len(shown)
        groups = [GROUPS.index(group_of(i.kind)) for i in shown]
        assert groups == sorted(groups)
        assert all(group_of(i.kind) == UNTIL_START for i in shown[: min(len(rows), HELD_ITEMS_MAX)])
        counted = {group: sum(1 for h in set(holds) if group_of(h.kind) == group) for group in GROUPS}
        counted[UNTIL_START] = len(rows)
        parts = count_line(rows, summary.kinds, n=2).split("; ")
        assert len(parts) == len(GROUPS)
        for part, group in zip(parts, GROUPS):
            assert part == f"{group}: {counted[group]}" or part.startswith(f"{group}: {counted[group]} (")


# ----- The brakes ---------------------------------------------------------------------------------------

STOPPED = "SEP000000000001 not registered again within 3 minutes: check it before any other run"


@pytest.mark.parametrize("kind, brakes", [
    (ASKED, False), (READ, False), (FAULTS, True), (STORE, True), (BUG, True), (CONTRADICTS, True), (REFUSED, True),
    (MAYBE_DONE, True), (UNCHECKED, True), (DIFFERS, True), (NOT_BACK, True), (NOT_CONFIRMED, True)])
def test_every_stop_of_the_engine_brakes_but_a_stop_asked_and_a_read_that_failed(kind, brakes):
    assert brake_reason(Stop(kind, STOPPED)) == (STOPPED if brakes else None)
    assert brake_reason(None) is None


def test_an_exception_not_foreseen_is_named_by_its_type_and_its_first_words_only():
    assert exception_reason(KeyError(NAME)) == "an error not foreseen (KeyError): see the journal, then Start"
    assert error_words(RuntimeError(f"could not use '{NAME}' here")) == "RuntimeError: could not use"
    assert error_words(soap.CucmFault(QUOTED)) == f"CucmFault: {FAULT_WORDS}"
    assert error_words(ValueError("x" * 200)) == "ValueError: " + "x" * 60


def test_a_second_record_left_by_a_crash_within_24_hours_brakes():
    assert not crashed_twice(None, T)
    assert crashed_twice(T - DAY + 1, T) and not crashed_twice(T - DAY, T)
    assert crashed_twice(T + 10, T)  # the clock stepped back: the safe side
    assert CRASHED_TWICE == "PDM restarted during a write twice in 24 hours"


def test_a_heartbeat_older_than_24_hours_is_the_same_problem_at_service_start_and_at_a_turn():
    assert heartbeat_problem(T, now=T + DAY) is None and heartbeat_problem(T + 3 * HOUR, now=T) is None  # set back
    assert heartbeat_problem(T, now=T + DAY + 1) == f"not run since {utc_text(T)}"
    assert heartbeat_problem(None, now=T) == "not run since its last Start"
    assert clock_reason(T) == (f"the job's last turn was at {utc_text(T)}, more than 24 hours ago by the wall clock "
                               "(it stepped forward, or the job did not turn that long): check the time, then Start")
    assert clock_reason(None) == "the job's last turn is not recorded while it is started: check the time, then Start"


def test_a_write_cut_by_a_restart_that_does_not_settle_is_named_by_its_device_number_and_uuid():
    why = "getPhone gives neither its before list nor the sent one"
    assert unsettled_reason(LineInFlight(1, PHONE_WRITE, T, device=SEP1), why) == (
        f"{SEP1}: its write cut by a restart of PDM does not settle ({why})")
    assert unsettled_reason(LineInFlight(2, ADD, T, number=X), "2 services have its description") == (
        f"{X}: its service add cut by a restart of PDM does not settle (2 services have its description)")
    assert unsettled_reason(LineInFlight(3, UPDATE, T, number=Z, service=U8), "the plan").startswith(
        f"{Z} service {U8[:8]}: its service update cut")


# ----- When the next pass is due ------------------------------------------------------------------------


def test_the_next_pass_is_at_once_only_after_a_pass_that_wrote_and_ended_on_its_cap_or_its_time_limit():
    wrote = [phone_done(SEP1)]
    asked = Stop(ASKED, "stop asked: nothing more is sent")
    capped = Selection()
    assert chains(report(wrote, left=3), capped)  # its cap
    assert not chains(report(wrote), capped)  # done
    assert not chains(report((), left=3), capped)  # wrote nothing
    assert chains(report(wrote, stopped=asked, left=10), capped, timed_out=True)  # PASS_MAX_SECONDS
    assert not chains(report(wrote, stopped=asked, left=10), capped)  # a Stop
    assert not chains(report(wrote, stopped=Stop(NOT_BACK, STOPPED), left=10), capped, timed_out=True)  # a brake
    assert not chains(report(wrote, stopped=Stop(READ, "RisPort's read failed"), left=10), capped)
    unregistered = Hold(UNREGISTERED, "not registered: waits for the next run or pass", device=SEP2)
    assert not chains(report(wrote, held=[unregistered]), capped)  # held, not left: they never end a pass
    assert not chains(report(wrote, held=[unregistered]), capped, held=(unregistered,))
    # Phones held at write time, with writes left: they took places in the selection, so the next
    # pass, which holds them, goes on at once with others, whether this one wrote or not; never
    # after a stop but the time limit's.
    stale = Hold(STALE, "stale copy of service 803576ce: Update Subscriptions on it in CUCM first", device=SEP1)
    assert chains(report((), held=[stale], left=2), capped, held=(stale,))
    assert chains(report(wrote, held=[stale], left=2), capped, held=(stale,))
    assert chains(report((), held=[stale], stopped=asked, left=2), capped, timed_out=True, held=(stale,))
    assert not chains(report((), held=[stale]), capped, held=(stale,))  # nothing left
    assert not chains(report((), held=[stale], stopped=asked, left=2), capped, held=(stale,))  # a Stop
    assert not chains(report((), held=[stale], stopped=Stop(READ, "RisPort's read failed"), left=2), capped,
                      held=(stale,))
    # The first phone of a model not tried yet, written alone: the pass ended for that, not on its
    # cap, so the next one comes at the interval (3.17: "ended for any other reason").
    rows = [*on(SEP1, X), *on(SEP2, X)]
    plan = plan_of(rows)
    first = choose(plan, holds=holds_of(plan, changed={SEP1: {"model": "Cisco 7975", "protocol": "SCCP"}}))
    assert first.first == SEP1 and first.left == 1
    assert not chains(report([phone_done(SEP1)], left=first.left), first)
    # Held at write time, it takes its model's first place no more: the next pass goes on at once.
    held = replace(stale, device=SEP1)
    assert chains(report((), held=[held], left=first.left), first, held=(held,))
    assert next_pass_at(100.0, chained=True, interval=INTERVAL) == 100.0
    assert next_pass_at(100.0, chained=False, interval=INTERVAL) == 100.0 + INTERVAL
    assert next_pass_at(100.0, chained=False, interval=60) == 160.0  # the interval set (phones.line_sync_minutes)
    for bad in (0, -60):
        with pytest.raises(ValueError):
            next_pass_at(100.0, chained=False, interval=bad)
    assert wall_time(700.0, now=100.0, wall_now=T) == T + 600


def test_phones_held_at_write_time_in_a_chain_stay_held_until_the_next_regular_pass():
    a = Hold(UNREGISTERED, "not registered: waits for the next run or pass", device=SEP3)
    b = Hold(UNREGISTERED, "not registered: waits for the next run or pass", device=SEP2)
    other = Hold(CHANGED, "CUCM changed since the read", device=SEP4)
    twice = Hold(STALE, "stale copy of service 803576ce", device=SEP4)
    spaced = Hold(SPACED, "written 5 minutes ago: waits", device=SEP99)  # select's: the next pass makes it again
    # The engine's holds are the report's other than the selection's: one per device, by name.
    held = held_at_write(report([phone_done(SEP1)], held=[spaced, other, a, twice], left=5), Selection(held=(spaced,)))
    assert held == (a, other)
    first = carried_after((), held, chained=True)
    assert first == (a, other)
    # The chained pass holds them in its selection: its own write-time holds come on top.
    held = held_at_write(report([phone_done(SEP1)], held=[a, other, b], left=5), Selection(held=(a, other)))
    second = carried_after(first, held, chained=True)
    assert second == (b, a, other)
    assert carried_after(second, (a,), chained=False) == ()
    # In the chained pass, they take no cap slot and are not tried: select holds them.
    plan = plan_of([*on(SEP1, X), *on(SEP2, X), *on(SEP3, X)])
    holds = job_holds(plan, Sightings(), line_holds=(), writes=(), n=2, now=T, started_at=None, carried=second)
    assert holds.carried == second and what(choose(plan, held=holds.held))["phones"] == {SEP1: [(SUBSCRIBE, X)]}


def test_a_chain_writes_three_unregistered_phones_at_most_as_one_pass_does():
    """Passes chained at once count as one for blind writes: a chained pass begins its Run from the
    chain's count, so it writes only what is left of the 3 (a site down never gets 3 of its phones
    written at each chained pass), and the registered phones go on. The next regular pass, at the
    default interval, begins from 0."""
    assert blind_count(2, 0.0, now=30.0, chain=True) == (2, 0.0)
    assert blind_count(2, 0.0, now=2 * BLIND_WINDOW_SECONDS, chain=True) == (2, 0.0)  # a long chain too
    assert blind_count(3, 0.0, now=INTERVAL + 1, chain=False) == (0, INTERVAL + 1)
    with pytest.raises(ValueError):
        blind_count(-1, 0.0, now=1.0, chain=True)
    # The pass before wrote 2: the chained one writes 1 more, holds the other two, and writes the
    # registered phone after them.
    fake, ris = unregistered(3, then=("back",))
    ran = phones_run(fake, labels={}, ris=ris, unverified=blind_count(2, 0.0, now=30.0, chain=True)[0])
    assert [(r.item.device, r.outcome) for r in ran.run.results] == [("SEP000000000000", DONE),
                                                                      ("SEP000000000003", DONE)]
    assert [(h.device, h.kind) for h in ran.run.held] == [("SEP000000000001", UNREGISTERED),
                                                           ("SEP000000000002", UNREGISTERED)]
    assert ran.run.held[0].reason.startswith(f"not registered: waits for the next run or pass (at most "
                                             f"{lineapply.UNVERIFIED_PER_PASS} phones")
    spent, since = blind_count(ran.run.unverified, 0.0, now=60.0, chain=True)
    assert (spent, since) == (lineapply.UNVERIFIED_PER_PASS, 0.0)
    # The chain goes on: no blind write is left in it.
    fake, ris = unregistered(2, then=("back",))
    ran = phones_run(fake, labels={}, ris=ris, unverified=spent)
    assert [r.item.device for r in ran.run.results] == ["SEP000000000002"]
    assert [h.kind for h in ran.run.held] == [UNREGISTERED] * 2
    # The next regular pass: 3 again.
    fake, ris = unregistered(4)
    ran = phones_run(fake, labels={}, ris=ris,
                     unverified=blind_count(ran.run.unverified, since, now=60.0 + INTERVAL, chain=False)[0])
    assert len(ran.run.results) == 3 and [h.device for h in ran.run.held] == ["SEP000000000003"]


def test_blind_writes_stay_three_per_ten_minutes_whatever_the_interval():
    """A pass of the job by itself goes on with the count until BLIND_WINDOW_SECONDS after it began
    (a short interval: its passes write no more than the default interval's); at the default
    interval or a longer one, each regular pass begins anew (nothing changes); a pass asked by
    Activate Selected, and the first after a Start (since None), begin anew at once."""
    assert BLIND_WINDOW_SECONDS == INTERVAL == 10 * MINUTE
    assert blind_count(3, 100.0, now=100.0 + MINUTE, chain=False) == (3, 100.0)  # a 1-minute interval
    assert blind_count(3, 100.0, now=100.0 + BLIND_WINDOW_SECONDS - 1, chain=False) == (3, 100.0)
    assert blind_count(3, 100.0, now=100.0 + BLIND_WINDOW_SECONDS, chain=False) == (0, 100.0 + BLIND_WINDOW_SECONDS)
    assert blind_count(3, 100.0, now=100.0 + 5 + INTERVAL, chain=False) == (0, 105.0 + INTERVAL)  # the default
    assert blind_count(3, 100.0, now=100.0 + HOUR, chain=False) == (0, 100.0 + HOUR)
    assert blind_count(3, 100.0, now=100.0 + MINUTE, chain=False, asked=True) == (0, 100.0 + MINUTE)
    assert blind_count(0, None, now=7.0, chain=False) == (0, 7.0)


def test_the_jobs_holds_for_a_pass_hold_each_kind_of_item_once():
    plan, services = lost_line([SEP1, SEP2], rename=True)
    fault = row_of(fault_hold(faulted(PHONE_WRITE, device=SEP1)))
    seen = Sightings()
    seen.see(removal_keys(plan), 0, WALL)
    holds = job_holds(plan, seen, line_holds=[fault], writes=[written(SEP2, WALL - 5 * MINUTE)], n=2, now=WALL,
                      started_at=None)
    assert holds.start == (hold_of(fault),) and holds.limited == () and [h.device for h in holds.spaced] == [SEP2]
    assert [w.hold.device for w in holds.waiting] == [SEP1, SEP2]
    assert [h.kind for h in holds.held] == [FAULTED, SPACED, REMOVAL_WAITING, REMOVAL_WAITING]
    assert choose(plan, services, labels={X: "Bureau"}, held=holds.held).empty


# ----- The job: its pass and its loop (3.16), on PhoneAxl, FakeRis and a fake clock --------------------
#
# Job runs on PhoneAxl (a fake CUCM behind a real AxlClient), FakeRis on a FakeClock (whose sleep moves
# the time on at once), and a real Store in tmp_path. Its wall clock is WALL + the fake clock, so the
# write log, the holds and the summary have fake times too. Nothing is sent anywhere, nothing really sleeps.

ADMIN = "admin"


def phone_name(i):
    return f"SEP{i:012d}"


def subscribers(count, *, unregistered=(), first=0, how=None):
    """`count` desk phones from SEP…<first> (Cisco 8845 SIP), each with the line +33140000101 (X),
    whose own service U5 exists and none of them lists: one subscription each. RisPort shows those
    whose index is in `unregistered` not registered, and `how` (index -> FakeRis.phone's how) for
    others; the rest are registered and back 10 s after their write."""
    fake = PhoneAxl().service(own_row(U5, X))
    ris = FakeRis(FakeClock())
    for i in range(first, first + count):
        fake.phone(phone_name(i), X)
        if i in unregistered:
            ris.phone(phone_name(i), "unregistered")
        elif how and i in how:
            ris.phone(phone_name(i), how[i])
    return fake, ris


def job_config(tmp_path, **phones):
    """The running config the job is given: the planner's settings, and phones.* as given."""
    path = tmp_path / "c.toml"
    path.write_text(f'[database]\npath = "{(tmp_path / "voice-pdm.db").as_posix()}"\n', encoding="utf-8")
    cfg = config.load(path, {"web.phone_base_url": URL, "general.default_region": "FR"})
    return replace(cfg, phones=replace(cfg.phones, **phones)) if phones else cfg


@dataclass
class Scene:
    fake: PhoneAxl
    ris: FakeRis
    store: Store
    job: Job

    @property
    def clock(self):
        return self.ris.clock

    def wall(self):
        return WALL + self.ris.clock()

    def start(self):
        """An admin's confirmed Start on the page: stored, then the job resumes."""
        self.store.start_line_job(ADMIN, "test install", now=self.wall())
        self.job.resume()

    def at(self, t):
        """A step: the fake clock moves on to `t` (never back)."""
        def move():
            self.clock.now = max(self.clock.now, t)
        return move

    def kinds(self, kind):
        return self.fake.kinds().count(kind)


@pytest.fixture
def make_scene(tmp_path):
    stores = []

    def make(fake, ris=None, *, started=True, tried=TRIED, labels=None, phones=None, **kw):
        ris = ris or FakeRis(FakeClock())
        fake.on_restart = ris.restart
        db = Store(tmp_path / "voice-pdm.db")
        stores.append(db)
        for number_, label in (labels or {}).items():
            db.set_label(number_, label)
        for model, protocol in sorted(tried):
            db.add_line_tried(model, protocol, "SEP000000000999", now=WALL)
        job = Job(axl=fake.client, ris=ris, store=db, cfg=job_config(tmp_path, **(phones or {})), clock=ris.clock,
                  wall=lambda: WALL + ris.clock(), sleep=ris.clock.sleep, **kw)
        scene = Scene(fake, ris, db, job)
        if started:
            scene.start()
        return scene

    yield make
    for db in stores:
        db.close()


def new_loop(scene):
    """What a new event loop needs: a new client on the same fake CUCM, and new events in the
    same state (an event is bound to the loop that first waited on it)."""
    scene.fake.reconnect()
    scene.job.axl = scene.fake.client
    for name in ("wake", "stop"):
        event = asyncio.Event()
        if getattr(scene.job, name).is_set():
            event.set()
        setattr(scene.job, name, event)


def drive(scene, *steps):
    """The steps in one event loop, the fake CUCM's client open: each a function, whose result is
    awaited when it is awaitable (scene.job.turn: one turn). Gives their results."""
    new_loop(scene)

    async def go():
        async with scene.fake.client:
            found = []
            for step in steps:
                result = step()
                found.append(await result if inspect.isawaitable(result) else result)
            return found

    found = asyncio.run(go())
    scene.fake.check()
    return found


class Enough(BaseException):
    """Ends a loop test once it saw the turns it needs: not an Exception, which the loop catches
    (an exception not foreseen in the loop brakes, and the loop goes on after the next Start)."""


def loop(scene, turns, *, after=None):
    """The job's own loop (Job.run), until `turns` turns ended. Gives, for each turn, the fake
    clock's time at its start and at its end, whether it chained, the updatePhone and
    addIpPhoneServices sent in it, and the job's state in the database just before it (what the
    loop stored after the turn before). `after(i)`: called after the i-th turn (from 1)."""
    seen, real = [], scene.job.turn

    async def counted():
        began, phones, adds = scene.clock(), scene.kinds("updatePhone"), scene.kinds("addIpPhoneServices")
        state = scene.store.line_job()
        chained = await real()
        seen.append((began, scene.clock(), chained, scene.kinds("updatePhone") - phones,
                     scene.kinds("addIpPhoneServices") - adds, state))
        if after is not None:
            after(len(seen))
        if len(seen) == turns:
            raise Enough
        return chained

    scene.job.turn = counted
    new_loop(scene)

    async def go():
        async with scene.fake.client:
            with pytest.raises(Enough):
                await scene.job.run()

    asyncio.run(go())
    scene.fake.check()
    return seen


def on_query(ris, n, fn):
    """fn() once RisPort answered its n-th query (1-based): what happens while the job waits."""
    real = ris.select

    async def select(names):
        found = await real(names)
        if len(ris.queries) == n:
            fn()
        return found

    ris.select = select
    return ris


def writes_of(scene):
    return [(w.actor, w.op, w.device or w.number or w.service, w.outcome) for w in scene.store.line_writes(0)]


PLAN_READS = ["carriers", "products", "services", "subscriptions", "subscriptions"]  # read_carriers, load_services


def test_a_pass_reads_afresh_writes_each_phone_and_stores_its_rows_and_its_summary(make_scene, caplog):
    caplog.set_level(logging.INFO, logger="voicepdm")
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    (chained,) = drive(scene, scene.job.turn)
    assert chained is False
    # Its own reads (never the inventory's), the hold read, the engine's writes, then the plan again.
    kinds = fake.kinds()
    assert kinds[:7] == PLAN_READS + ["columns", "holds"] and kinds[-5:] == PLAN_READS
    assert kinds.count("updatePhone") == 2
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE), (JOB, PHONE_WRITE, phone_name(1), DONE)]
    state = scene.store.line_job()
    assert state.started and state.in_flight is None and state.running_since == WALL + 1000  # the loop clears it
    summary = state.last_pass
    assert (summary.written, summary.added, summary.held, summary.left, summary.waiting) == (2, 0, 0, 0, 0)
    assert summary.at == WALL + 1000 and summary.seconds > 0 and summary.run_file.endswith("-job.json")
    run_file = read_run_file(lineapply.runs_folder(scene.store.path) / summary.run_file)
    assert run_file["actor"] == JOB and [w["outcome"] for w in run_file["writes"]] == [DONE, DONE]
    assert f"line services: job: phone {phone_name(0)}: done" in caplog.text
    assert "line services: job: pass: services +0 ~0 -0; 2 phones written; 0 held" in caplog.text
    # The next pass finds nothing to do: its plan's reads only, no hold read, and nothing at INFO.
    caplog.clear()
    fake.posts.clear()
    assert drive(scene, scene.job.turn) == [False]
    assert fake.kinds() == PLAN_READS and "line services: job: pass" not in caplog.text
    assert scene.store.line_job().last_pass.written == 0


def test_nothing_is_read_while_the_job_is_stopped_here_or_in_the_database_or_a_command_line_run_writes(make_scene,
                                                                                                         caplog):
    caplog.set_level(logging.INFO, logger="voicepdm")
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, started=False)  # as installed: Stopped by "install"
    lock = FileLock(lineapply.lock_path(scene.store.path))
    found = drive(
        scene, scene.job.turn, fake.kinds,
        scene.start, lock.acquire, scene.job.turn, fake.kinds,  # a command-line run holds the file lock
        lock.release, lambda: scene.store.stop_line_job("command line (admin)"), scene.job.turn, fake.kinds,
        scene.start, scene.job.halt, scene.job.turn, fake.kinds,  # a Stop on the page, in this process
        scene.start, scene.job.turn, lambda: scene.kinds("updatePhone"))
    assert found[1] == found[5] == found[9] == found[13] == [] and found[-1] == 1
    assert "line services: job: pass skipped: a command-line run is writing" in caplog.text


def test_a_lock_that_cannot_be_told_free_skips_the_pass_too(make_scene, monkeypatch, caplog):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)

    def broken(self):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(linejob.FileLock, "acquire", broken)
    assert drive(scene, scene.job.turn) == [False] and fake.posts == []
    assert "pass skipped: cannot tell whether a command-line run is writing (PermissionError)" in caplog.text


@pytest.mark.parametrize("change", [{"axl": None}, {"ris": None}, {"phone_base_url": ""}])
def test_a_job_without_cucm_or_a_base_url_never_runs(make_scene, change):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    job = scene.job
    if "phone_base_url" in change:
        job.cfg = replace(job.cfg, web=replace(job.cfg.web, phone_base_url=""))
    else:
        for name, value in change.items():
            setattr(job, name, value)
    assert not job.runnable
    asyncio.run(job.run())  # returns at once
    assert fake.posts == [] and ris.queries == []


# ----- When the passes come (3.17) -----


def test_the_next_pass_comes_600_s_after_one_ends_and_at_once_after_one_that_ended_on_its_cap(make_scene, monkeypatch):
    """No limit: 5 phone writes with a cap of 2 go 2, 2, then 1, the passes chained at once
    with nothing asked; then the loop waits the full interval. next_pass_at (a wall time) and
    running_since are stored for the page and `voice-pdm check`."""
    monkeypatch.setattr(lineservices, "MAX_WRITES_PER_PASS", 2)
    fake, ris = subscribers(5)
    scene = make_scene(fake, ris)
    states = []
    seen = loop(scene, 5, after=lambda i: states.append(scene.store.line_job()))
    assert [(s[2], s[3]) for s in seen] == [(True, 2), (True, 2), (False, 1), (False, 0), (False, 0)]
    assert seen[1][0] == seen[0][1] and seen[2][0] == seen[1][1]  # chained: at once
    assert seen[3][0] == seen[2][1] + INTERVAL and seen[4][0] == seen[3][1] + INTERVAL
    assert seen[0][1] - seen[0][0] >= lineapply.PACE_SECONDS  # the pace and the RisPort wait, on the fake clock
    assert [w[2] for w in writes_of(scene)] == [phone_name(i) for i in range(5)]
    # Each pass stores running_since when it begins; the loop clears it and stores the next pass's time.
    assert [s.running_since for s in states] == [WALL + s[0] for s in seen]
    assert [(s[5].running_since, s[5].next_pass_at) for s in seen[1:]] == [
        (None, WALL + seen[0][1]), (None, WALL + seen[1][1]), (None, WALL + seen[2][1] + INTERVAL),
        (None, WALL + seen[3][1] + INTERVAL)]
    assert all(s[5].heartbeat == WALL + seen[i][1] for i, s in enumerate(seen[1:]))


def test_a_pass_whose_reads_fail_is_recorded_and_the_next_comes_at_the_full_interval_never_sooner(make_scene, caplog):
    fake, ris = subscribers(1)
    fake.inject("carriers", "fault", text=f"Item not valid: '{NAME}' was not found")
    scene = make_scene(fake, ris)
    errors = []
    seen = loop(scene, 2, after=lambda i: errors.append(scene.store.line_job().error))
    assert [(s[2], s[3]) for s in seen] == [(False, 0), (False, 1)]
    assert seen[1][0] == seen[0][1] + INTERVAL
    assert errors[0] == "the pass's reads failed (CucmFault: Item not valid)"
    assert not scene.store.line_job().braked and NAME not in caplog.text


def test_start_wakes_the_loop_and_the_pass_begins_at_once(make_scene):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, started=False)
    sleep, started = scene.job.sleep, []

    async def idle(seconds):
        if seconds >= INTERVAL and not started:  # the loop waits for its next pass: Start comes
            started.append(scene.clock())
            scene.start()
            await asyncio.Event().wait()  # never ends by itself
        await sleep(seconds)

    scene.job.sleep = idle
    seen = loop(scene, 2)
    assert [(s[2], s[3]) for s in seen] == [(False, 0), (False, 1)]
    assert seen[1][0] == seen[0][1] == started[0]


# ----- Stop (3.17) -----


def stop_from_the_page(scene):
    def stop():
        scene.store.stop_line_job(ADMIN, now=scene.wall())
        scene.job.halt()
    return stop


def test_a_stop_during_a_phones_risport_wait_lets_it_finish_and_nothing_more_is_sent(make_scene):
    fake, ris = subscribers(3)
    scene = make_scene(fake, ris)
    stop, during = stop_from_the_page(scene), []

    def stop_while_waiting():  # what the page reads then: Start is refused, "the pass in progress ends after SEP…"
        stop()
        during.append((scene.job.running, scene.job.writing))

    on_query(ris, 2, stop_while_waiting)  # the poll after SEP…00's write
    assert drive(scene, scene.job.turn) == [False]
    assert during == [(True, phone_name(0))] and (scene.job.running, scene.job.writing) == (False, None)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)] and scene.kinds("updatePhone") == 1
    state = scene.store.line_job()
    assert (state.changed_by, state.braked, scene.job.brake_reason) == (ADMIN, False, None)
    assert (state.last_pass.written, state.last_pass.left) == (1, 2)
    fake.posts.clear()
    assert drive(scene, scene.job.turn) == [False] and fake.posts == []  # no pass reads anything until Start
    scene.start()
    drive(scene, scene.job.turn)
    assert [w[2] for w in writes_of(scene)] == [phone_name(i) for i in range(3)]  # from fresh reads


def test_a_stop_from_the_command_line_while_a_phone_is_read_sends_nothing_for_it(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    on_query(ris, 3, lambda: scene.store.stop_line_job("command line (admin)", now=scene.wall()))  # SEP…01's read
    drive(scene, scene.job.turn)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)] and scene.kinds("updatePhone") == 1
    assert scene.store.line_job().changed_by == "command line (admin)" and not scene.job.halted


def test_a_stop_before_the_pace_ends_the_pass_at_once(make_scene):
    """SEP…00 is not registered, so it is not waited for: SEP…01's write would wait the 15 s pace.
    A Stop that comes while SEP…01 is read ends the pass at once: no pace is slept, nothing sent."""
    fake, ris = subscribers(2, unregistered={0})
    scene = make_scene(fake, ris)
    on_query(ris, 2, stop_from_the_page(scene))
    drive(scene, scene.job.turn)
    assert scene.kinds("updatePhone") == 1 and ris.clock.sleeps == []


def test_a_stop_during_the_reads_ends_the_pass_after_the_current_read(make_scene):
    fake, ris = subscribers(1)
    fake.hook("services", lambda f: scene.job.halt())
    scene = make_scene(fake, ris)
    drive(scene, scene.job.turn)
    assert fake.kinds() == PLAN_READS  # no hold read, nothing written


# ----- A cancellation (the service's shutdown, 3.17) -----


def cancelled(scene, arrange):
    """The job's loop, cancelled as `arrange(cancel)` sets it up: the service's lifespan cancels the
    task. The cancellation must come out of it."""
    new_loop(scene)

    async def go():
        async with scene.fake.client:
            task = asyncio.ensure_future(scene.job.run())
            arrange(task.cancel)
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(go())


@pytest.mark.parametrize("during", ["POST", "RisPort wait"])
def test_a_cancellation_during_a_write_marks_its_in_flight_record_and_goes_on_at_once(make_scene, during):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)

    def arrange(cancel):
        if during == "POST":
            fake.hook("updatePhone", lambda f: cancel())
        else:
            on_query(ris, 2, cancel)

    cancelled(scene, arrange)
    record = scene.store.line_job().in_flight
    assert (record.op, record.device, record.shutdown, record.registered, record.timestamp) == (
        PHONE_WRITE, phone_name(0), True, True, 1_764_000_000)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), IN_FLIGHT)]
    run_file = read_run_file(record.run_file)
    assert run_file["writes"][0]["before"] == [] and len(run_file["writes"][0]["sent"]) == 1
    assert scene.kinds("updatePhone") == 1  # SEP…01 never begun


def test_a_mark_that_cannot_be_stored_leaves_the_record_as_a_crashs_and_the_cancellation_still_goes_on(
        make_scene, monkeypatch, caplog):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(scene.store, "mark_line_shutdown", broken)
    cancelled(scene, lambda cancel: fake.hook("updatePhone", lambda f: cancel()))
    assert scene.store.line_job().in_flight.shutdown is False
    assert "could not be marked as cut by a shutdown (OperationalError): it counts as a crash's" in caplog.text


@pytest.mark.parametrize("first, second, brakes", [(True, True, False), (False, False, True), (True, False, False),
                                                    (False, True, False)])
def test_two_records_marked_at_a_shutdown_never_brake_and_two_left_by_a_crash_within_24_hours_do(
        make_scene, monkeypatch, first, second, brakes):
    """Each write is cut by a cancellation, marked "shutdown during a write" (a clean restart) or
    not (the mark fails: a crash's). At each start, the job's loop counts the record found; the
    second record left by a crash within 24 hours brakes. (Settling the first record is tested apart:
    here it is settled by hand before the second write.)"""
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    real = scene.store.mark_line_shutdown

    def mark(marks):
        def marked():
            if not marks:
                raise sqlite3.OperationalError("disk I/O error")
            return real()
        return marked

    for i, marks in enumerate((first, second)):
        if i:  # a restart of PDM: a new job on the same database, which counts the record left
            scene.job = Job(axl=fake.client, ris=ris, store=scene.store, cfg=scene.job.cfg, clock=ris.clock,
                            wall=scene.wall, sleep=ris.clock.sleep)
            asyncio.run(scene.job.note_restart())
            assert not scene.job.halted
            scene.store.settle_line_write(scene.store.line_job().in_flight.write, DONE)
        monkeypatch.setattr(scene.store, "mark_line_shutdown", mark(marks))
        cancelled(scene, lambda cancel: fake.hook("updatePhone", lambda f: cancel(), target=phone_name(i)))
        assert scene.store.line_job().in_flight.shutdown is marks
        ris.clock.now += HOUR
    scene.job = Job(axl=fake.client, ris=ris, store=scene.store, cfg=scene.job.cfg, clock=ris.clock, wall=scene.wall,
                    sleep=ris.clock.sleep)
    asyncio.run(scene.job.note_restart())
    assert scene.job.halted is brakes
    state = scene.store.line_job()
    assert state.braked is brakes and (state.reason == CRASHED_TWICE) is brakes


def test_a_cancellation_while_the_loop_waits_marks_a_record_left_in_flight_so_a_clean_restart_never_counts(
        make_scene):
    """A record left by a crash, while the job is stopped, that the loop could not settle when it
    started (a command-line run held the file lock): it stays. The loop counts it when it starts;
    a clean shutdown while it only waits marks it (any cancellation does, not only one during a
    POST), so the next start does not count the same record a second time, which would brake
    with "twice in 24 hours"."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, started=False)
    at = scene.wall()
    scene.store.record_line_write(JOB, PHONE_WRITE, device=phone_name(0), in_flight=True, now=at)
    lock = FileLock(lineapply.lock_path(scene.store.path))
    lock.acquire()

    def arrange(cancel):
        async def idle(seconds):  # the loop waits for its next pass: the service shuts down
            cancel()
            await asyncio.Event().wait()
        scene.job.sleep = idle

    try:
        cancelled(scene, arrange)
    finally:
        lock.release()
    state = scene.store.line_job()
    assert (state.in_flight.shutdown, state.crash_at, scene.job.halted) == (True, at, False)  # counted once, marked
    scene.job = Job(axl=fake.client, ris=ris, store=scene.store, cfg=scene.job.cfg, clock=ris.clock, wall=scene.wall,
                    sleep=ris.clock.sleep)
    asyncio.run(scene.job.note_restart())
    assert not scene.job.halted and scene.store.line_job().reason is None and fake.posts == []


def test_a_shutdown_while_a_writes_record_waits_for_the_database_marks_it_once_it_is_stored(make_scene,
                                                                                          monkeypatch):
    """The record is stored in a worker thread, which a cancellation does not stop. Here it waits
    for the database (another thread holds it) until the shutdown is about to mark: the mark waits
    for the record, so the record is stored first, then marked, and the next start never counts a
    clean restart as a crash. Its POST is never sent."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    real_record, real_mark, go = scene.store.record_line_write, scene.store.mark_line_shutdown, threading.Event()

    class Watched:
        """The job's lock between a record and the mark: it says when the mark has to wait."""

        def __init__(self):
            self.lock = threading.Lock()

        def __enter__(self):
            if not self.lock.acquire(blocking=False):
                go.set()
                self.lock.acquire()

        def __exit__(self, *exc):
            self.lock.release()

    def mark():
        marked = real_mark()
        go.set()  # with nothing between the two, the mark comes first: nothing to mark yet
        return marked

    def arrange(cancel):
        loop_ = asyncio.get_running_loop()

        def record(*args, **kw):  # in the worker thread
            loop_.call_soon_threadsafe(cancel)  # the service shuts down while the record waits
            assert go.wait(timeout=30)
            return real_record(*args, **kw)

        monkeypatch.setattr(scene.store, "record_line_write", record)
        monkeypatch.setattr(scene.store, "mark_line_shutdown", mark)
        scene.job._record_lock = Watched()

    cancelled(scene, arrange)
    record = scene.store.line_job().in_flight
    assert record is not None and record.shutdown is True and scene.kinds("updatePhone") == 0
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), IN_FLIGHT)]


def test_no_record_is_stored_once_the_shutdown_began(make_scene):
    """The other order: the shutdown marked first (nothing to mark), and a record that comes after
    is never stored, since its POST will never be sent."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    scene.job._shutdown()
    with pytest.raises(StoreError, match="PDM is shutting down"):
        scene.job._record(WriteItem(PHONE_WRITE, device=phone_name(0)), None, scene.wall())
    assert writes_of(scene) == [] and scene.store.line_job().in_flight is None


@pytest.mark.parametrize("what", ["line_job", "note_line_crash"])
def test_a_write_cut_by_a_restart_that_cannot_be_checked_at_start_brakes(make_scene, monkeypatch, what):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    scene.store.record_line_write(JOB, PHONE_WRITE, device=phone_name(0), in_flight=True, now=scene.wall())
    monkeypatch.setattr(scene.store, what, failing)
    asyncio.run(scene.job.note_restart())
    monkeypatch.undo()
    braked(scene, "whether a restart of PDM cut a write could not be checked (OperationalError): see the "
                  "journal, then Start")


def test_a_write_found_in_flight_when_a_pass_begins_brakes_and_is_cleared_so_the_next_start_goes_on(make_scene):
    """A record no pass settled (here one with no run file, whose lists cannot be compared): the
    pass brakes before it reads anything, and clears the record, so that the next Start plans from
    fresh reads instead of braking again at every pass. Its write-log row still counts: the phone
    waits for the 60-minute spacing."""
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    drive(scene, lambda: scene.store.record_line_write(JOB, PHONE_WRITE, device=phone_name(0), in_flight=True,
                                                      now=scene.wall()),
          scene.job.turn)
    assert fake.posts == [] and scene.store.line_job().in_flight is None
    state = scene.store.line_job()
    assert state.braked and state.reason.startswith(f"{phone_name(0)}: its write cut by a restart of PDM does "
                                                    "not settle (")
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), "not settled after a restart")]
    scene.start()
    drive(scene, scene.job.turn)
    assert writes_of(scene)[1:] == [(JOB, PHONE_WRITE, phone_name(1), DONE)] and scene.store.line_job().started
    assert [(h.device, h.kind) for h in scene.store.line_job().last_pass.items] == [(phone_name(0), SPACED)]


# ----- The brakes (3.18) -----


def braked(scene, reason):
    state = scene.store.line_job()
    assert (state.state, state.changed_by, state.reason) == (store.LINE_STOPPED, store.LINE_BY_PDM, reason)
    assert state.braked and scene.job.halted and scene.job.brake_reason == reason


NOT_BACK_REASON = f"{phone_name(0)} not registered again within 3 minutes: check it before any other run"


@pytest.mark.parametrize("arrange, reason", [
    pytest.param(lambda fake, ris: fake.inject("updatePhone", "stored-timeout"),
                 f"phone {phone_name(0)} maybe done (done: read back as sent)", id="maybe done"),
    pytest.param(lambda fake, ris: ris.phone(phone_name(0), "never"), NOT_BACK_REASON, id="not back"),
    pytest.param(lambda fake, ris: ris.phone(phone_name(0), "same"),
                 f"{phone_name(0)} registered, with no newer TimeStamp within 3 minutes (no restart seen): check it "
                 "before any other run", id="no restart seen"),
    pytest.param(lambda fake, ris: fake.inject("updatePhone", "401"),
                 f"phone {phone_name(0)}: CUCM refused PDM's password (HTTP 401): nothing more is sent",
                 id="refused"),
    pytest.param(lambda fake, ris: fake.inject("getPhone", "fault", call=3),
                 f"phone {phone_name(0)} written, not checked: the read-back failed (Item not valid: The specified IP "
                 "Phone Service was not found)", id="written, not checked"),
])
def test_a_surprise_brakes_the_job_nothing_more_is_sent_and_no_pass_reads_until_start(make_scene, arrange, reason,
                                                                                       caplog):
    fake, ris = subscribers(3)
    arrange(fake, ris)
    scene = make_scene(fake, ris)
    drive(scene, scene.job.turn)
    braked(scene, reason)
    assert scene.kinds("updatePhone") == 1
    assert f"line services: stopped by PDM: {reason}" in caplog.text
    assert scene.store.line_job().in_flight is None  # the write settled, whatever its outcome
    fake.posts.clear()
    drive(scene, scene.job.turn)
    assert fake.posts == []


def test_risport_contradicting_the_registration_cache_brakes_with_nothing_sent(make_scene):
    class Cache:
        def registered_within(self, name, seconds):
            assert seconds == lineapply.RECENT_REGISTRATION_SECONDS
            return name == phone_name(0)

    fake, ris = subscribers(2, unregistered={0})
    scene = make_scene(fake, ris, registrations=Cache())
    drive(scene, scene.job.turn)
    braked(scene, f"RisPort contradicts itself on {phone_name(0)}: not registered, while the registration cache saw it "
                  "registered in the last 5 minutes: nothing sent")
    assert scene.kinds("updatePhone") == 0 and writes_of(scene) == []


def test_a_cucm_job_paused_by_a_refused_password_brakes_before_anything_is_read(make_scene):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, cucm_paused=lambda: True)
    drive(scene, scene.job.turn)
    braked(scene, linejob.PAUSED)
    assert fake.posts == []


def test_a_refusal_on_the_passs_reads_brakes(make_scene):
    fake, ris = subscribers(1)
    fake.inject("carriers", "403")
    scene = make_scene(fake, ris)
    drive(scene, scene.job.turn)
    braked(scene, refusal_reason(soap.CucmForbidden("HTTP 403")))
    assert scene.kinds("updatePhone") == 0


def test_the_third_soap_fault_since_the_last_start_brakes_and_a_faulted_phone_waits_for_start(make_scene):
    fake, ris = subscribers(3)
    for i in (0, 1):
        fake.inject("updatePhone", "fault", target=phone_name(i))
    scene = make_scene(fake, ris)

    def new_phone():
        fake.phone(phone_name(3), X)
        fake.inject("updatePhone", "fault", target=phone_name(3))

    drive(scene, scene.job.turn, scene.at(2000), scene.job.turn, new_phone, scene.at(3000), scene.job.turn)
    faults = [h for h in scene.store.line_holds() if h.kind == store.LINE_HOLD_FAULT]
    assert [h.device for h in faults] == [phone_name(0), phone_name(1), phone_name(3)]
    assert faults[0].reason == ("its write got a SOAP fault (Item not valid: The specified IP Phone Service was not "
                                "found): tried once more after the next Start")
    # SEP…02 written in the first pass; SEP…00 and 01 held at the second (no POST), SEP…03 faulted at the third.
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), FAULT), (JOB, PHONE_WRITE, phone_name(1), FAULT),
                                (JOB, PHONE_WRITE, phone_name(2), DONE), (JOB, PHONE_WRITE, phone_name(3), FAULT)]
    braked(scene, f"3 SOAP faults since the last Start, the last on {phone_name(3)}: see Held Items, then Start")
    # After Start, each is tried once more, once the 60-minute spacing allows: a POST CUCM refused
    # counts too (every POST does), so SEP…03, faulted at 3000, waits until 6600.
    scene.start()
    drive(scene, scene.at(4700), scene.job.turn)
    assert scene.store.line_holds() == [] and [w[2:] for w in writes_of(scene)][4:] == [(phone_name(0), DONE),
                                                                                        (phone_name(1), DONE)]
    assert [h.device for h in scene.store.line_job().last_pass.items] == [phone_name(3)]
    assert scene.store.line_job().last_pass.items[0].reason.startswith("written 28 minutes ago: waits")


def test_a_change_written_and_checked_then_planned_again_by_the_end_of_pass_plan_brakes(make_scene):
    fake, ris = subscribers(1)

    def undo(f):  # between the write and the plan at the end of the pass, someone names the copy again
        for r in f.rows_of(phone_name(0)):
            r["subname"] = "Mon nom"

    fake.hook("carriers", undo, call=2)
    scene = make_scene(fake, ris)
    drive(scene, scene.job.turn)
    braked(scene, f"PDM's plan does not converge on {phone_name(0)} (a bug): a change written and checked in the "
                  "pass is planned again")


def test_reads_that_fail_after_the_writes_brake_since_the_writes_cannot_be_checked(make_scene):
    fake, ris = subscribers(1)
    fake.inject("carriers", "fault", call=2)
    scene = make_scene(fake, ris)
    drive(scene, scene.job.turn)
    braked(scene, "the reads after the pass's writes failed (CucmFault: Item not valid: The specified IP Phone Service "
                  "was not found), so they could not be checked on a fresh plan: see the journal, then Start")
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)]


# ----- The per-phone limit, through the job -----


def renamed_by_self_care():
    """SEP…00 lists +33140000101's service U5 under a Self Care name: each pass rewrites it."""
    return PhoneAxl().service(own_row(U5, X)).phone(phone_name(0), X).subscribe(U5, phone_name(0), name="Mon nom")


def self_care(fake):
    """Someone names SEP…00's copy again (Self Care): the plan wants it rewritten once more."""
    def undo():
        for r in fake.rows_of(phone_name(0)):
            r["subname"] = "Mon nom"
    return undo


def test_the_job_writes_a_phone_twice_in_24_hours_an_hour_apart_then_leaves_it_until_start(make_scene):
    fake = renamed_by_self_care()
    scene = make_scene(fake)
    # Saved on System > Phone Settings, not applied yet: the job keeps the running value, 2.
    scene.store.set_settings({"phones.line_writes_per_day": 1})
    undo, t, counts, seen = self_care(fake), 1000, [], []

    def count():
        counts.append(scene.kinds("updatePhone"))
        state = scene.store.line_job()
        seen.append(([item_line(h) for h in state.last_pass.items], [item_line(h) for h in scene.store.line_holds()]))

    drive(scene,
          scene.job.turn, count,  # t: written
          undo, scene.at(t + 59 * MINUTE), scene.job.turn, count,  # held for this pass: 59 minutes ago
          scene.at(t + 61 * MINUTE), scene.job.turn, count,  # written again
          undo, scene.at(t + 130 * MINUTE), scene.job.turn, count,  # left alone until the next Start
          scene.at(t + 25 * HOUR), scene.job.turn, count,  # still, those writes 24 hours old
          scene.start, scene.job.turn, count,  # after Start: once more
          undo, scene.at(t + 25 * HOUR + 10 * MINUTE), scene.start, scene.job.turn, count)  # never within an hour
    assert counts == [1, 1, 2, 2, 2, 3, 3]
    spaced = (f"{phone_name(0)}: written 59 minutes ago: waits (60 minutes at least between two writes of a phone)")
    assert seen[1] == ([spaced], [])
    limited = [f"{phone_name(0)}: {LIMITED}"]
    assert seen[3] == ([], limited) and seen[4] == ([], limited)  # one line_hold row, listed first on the page
    assert seen[5] == ([], [])  # Start deleted it
    assert seen[6][0] == [f"{phone_name(0)}: written 10 minutes ago: waits (60 minutes at least between two writes of "
                          "a phone)"]


@pytest.mark.parametrize("n, written", [(1, [1, 1, 1]), (2, [1, 2, 2]), (3, [1, 2, 3])])
def test_the_per_phone_limit_is_the_running_setting(make_scene, n, written):
    fake = renamed_by_self_care()
    scene = make_scene(fake, phones={"line_writes_per_day": n})
    undo, counts = self_care(fake), []

    def count():
        counts.append(scene.kinds("updatePhone"))

    drive(scene, scene.job.turn, count, undo, scene.at(1000 + 61 * MINUTE), scene.job.turn, count, undo,
          scene.at(1000 + 122 * MINUTE), scene.job.turn, count)
    assert counts == written


def test_the_job_never_writes_a_device_left_out_and_lists_it_last_in_held_items(make_scene):
    """phones.line_services_excluded, the running setting: SEP…01's subscription is held at every
    pass, with no write and no row in the write log, while the others are written; the pass
    summary lists it and counts it in its own group, last. Nothing of it goes to line_hold: a Start
    does not release it, only the setting does."""
    fake, ris = subscribers(3)
    scene = make_scene(fake, ris, phones={"line_services_excluded": (phone_name(1),)})
    assert scene.job.cfg.phones.line_services_excluded == (phone_name(1),)
    drive(scene, scene.job.turn)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE), (JOB, PHONE_WRITE, phone_name(2), DONE)]
    assert scene.kinds("updatePhone") == 2 and scene.store.line_holds() == []
    assert not scene.job.brake_reason  # the plan still wants SEP…01: it was never written, so it converges
    summary = scene.store.line_job().last_pass
    assert (summary.written, summary.held) == (2, 1) and summary.kinds == {LEFT_OUT: 1}
    (item,) = summary.items
    assert (item.kind, item_line(item)) == (LEFT_OUT, f"{phone_name(1)}: left out on System > Phone Settings")
    assert count_line(scene.store.line_holds(), summary.kinds, n=2) == (
        "Until the next Start: 0; removals waiting: 0; this pass: 0; CUCM's: 0; left out on Phone Settings: 1")
    # The next passes, a Start in between: held again, nothing written.
    fake.posts.clear()
    drive(scene, scene.at(1000 + 11 * MINUTE), scene.job.turn, scene.start, scene.at(1000 + 22 * MINUTE),
          scene.job.turn)
    assert scene.kinds("updatePhone") == 0 and len(writes_of(scene)) == 2
    summary = scene.store.line_job().last_pass
    assert summary.kinds == {LEFT_OUT: 1} and [item_line(i) for i in summary.items] == [
        f"{phone_name(1)}: left out on System > Phone Settings"]
    assert [r["service"] for r in fake.rows_of(phone_name(1))] == []


def test_a_removal_waits_as_long_as_a_device_left_out_keeps_its_row(make_scene):
    """No line has +33140000900 any more; SEP…01 (left out) and SEP…02 list its service U6. After
    its 3 passes the job unsubscribes SEP…02 only: CUCM deletes a service only at zero rows, so U6
    stays while SEP…01, never written, keeps its row, and the hold says why."""
    fake = PhoneAxl().service(own_row(U5, X)).service(own_row(U6, Y)).phone(SEP1, X).phone(SEP2, X)
    fake.subscribe(U5, SEP1).subscribe(U6, SEP1).subscribe(U5, SEP2).subscribe(U6, SEP2)
    scene = make_scene(fake, phones={"line_services_excluded": (SEP1,)})
    drive(scene, scene.job.turn, scene.at(1000 + 11 * MINUTE), scene.job.turn, scene.at(1000 + 22 * MINUTE),
          scene.job.turn)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, SEP2, DONE)]
    assert [r["service"] for r in fake.rows_of(SEP2)] == [U5]
    assert sorted(r["service"] for r in fake.rows_of(SEP1)) == sorted([U5, U6]) and U6 in fake.services
    assert "removeIpPhoneServices" not in fake.kinds() and not scene.job.brake_reason
    summary = scene.store.line_job().last_pass
    assert [item_line(i) for i in summary.items] == [
        f"service {U6[:8]}: 1 subscription remains (1 on a device left out on System > Phone Settings): it is "
        "removed once it has none",
        f"{SEP1}: left out on System > Phone Settings"]
    assert summary.kinds == {REMAIN: 1, LEFT_OUT: 1}


def test_a_command_line_write_spaces_the_jobs_write_of_that_phone_and_never_counts_toward_n(make_scene):
    fake = renamed_by_self_care()
    scene = make_scene(fake, phones={"line_writes_per_day": 1})
    row = scene.store.record_line_write("command line (admin)", PHONE_WRITE, device=phone_name(0), now=scene.wall())
    scene.store.settle_line_write(row, DONE)
    found = drive(scene, scene.job.turn, lambda: scene.store.line_job().last_pass.items, scene.at(1000 + 61 * MINUTE),
                  scene.job.turn)
    assert [item_line(h) for h in found[1]] == [f"{phone_name(0)}: written less than a minute ago from the command "
                                                "line: waits (60 minutes at least between two writes of a phone)"]
    assert writes_of(scene)[1:] == [(JOB, PHONE_WRITE, phone_name(0), DONE)]  # N = 1 counts the job's writes only


@pytest.mark.parametrize("step, brakes, phones", [
    pytest.param(2 * DAY, True, 1, id="2 days forward"),
    pytest.param(HOUR, False, 2, id="1 hour forward"),
    pytest.param(-3 * HOUR, False, 1, id="3 hours back"),
])
def test_a_wall_clock_stepped_forward_more_than_24_hours_while_the_job_runs_brakes_before_anything_is_read(
        make_scene, step, brakes, phones):
    """Section 7: a step forward of more than 24 hours stops the job, also while PDM runs:
    else every row of the write log would look older than 24 hours, the next record would prune
    them, and a phone written minutes ago would be written again at once, then N more times. A
    smaller step, or one back, only makes a hold a little shorter or longer (accepted): no brake,
    and a step back holds the phone (its write looks newer)."""
    fake = renamed_by_self_care()
    scene = make_scene(fake)
    drive(scene, scene.job.turn)  # SEP…00 rewritten at 1000
    log, heartbeat, sent = scene.store.line_writes(0), scene.store.line_job().heartbeat, len(fake.posts)
    self_care(fake)()  # renamed again: the plan wants it once more
    scene.job.wall = lambda: WALL + step + scene.clock()  # the wall clock steps (NTP), the monotonic one does not
    drive(scene, scene.at(1000 + 5 * MINUTE), scene.job.turn)
    assert scene.kinds("updatePhone") == phones
    if brakes:
        braked(scene, clock_reason(heartbeat))
        assert fake.posts[sent:] == [] and scene.store.line_writes(0) == log  # nothing read, sent or pruned
    else:
        assert scene.store.line_job().started and not scene.job.halted


# ----- Removals: three passes, ten minutes apart, through the job's loop -----


def profiles_and_a_lost_line(count):
    """`count` numbers carried only by device profiles, each needing its service added (a profile
    itself is never written: held), and SEP…01, which lost +33140000900 (Y) that SEP…99 keeps: its
    row of Y's service is an unsubscription, which waits for its 3 passes."""
    fake = PhoneAxl().service(own_row(U5, X)).service(own_row(U6, Y)).phone(SEP1, X).phone(SEP99, Y)
    fake.subscribe(U5, SEP1).subscribe(U6, SEP1).subscribe(U6, SEP99)
    for i in range(count):
        fake.phone(f"UDP{i:04d}", number(i), tkclass="254", profiletype="1")
    return fake


def test_three_passes_chained_at_the_cap_within_a_minute_count_one_sighting_and_write_no_removal(make_scene,
                                                                                                 monkeypatch):
    """A first Start where many numbers are carried only by held device profiles: passes of service
    adds end on their cap in no time and chain at once. They count the waiting removal once; it
    is written at the pass that sees it 1200 s after its first sighting, one counted in between."""
    monkeypatch.setattr(lineservices, "MAX_WRITES_PER_PASS", 5)
    fake = profiles_and_a_lost_line(16)
    scene = make_scene(fake)
    waits = []

    def waiting(i):
        items = scene.store.line_job().last_pass.items
        waits.append([h.reason for h in items if h.kind == REMOVAL_WAITING])

    seen = loop(scene, 6, after=waiting)
    assert [(s[2], s[3], s[4]) for s in seen] == [(True, 0, 5), (True, 0, 5), (True, 0, 5), (False, 0, 1),
                                                  (False, 0, 0), (False, 1, 0)]
    assert [s[0] for s in seen] == [1000] * 4 + [1600, 2200]
    unsubscribe = f"unsubscribe from {Y} (service {U6[:8]})"
    assert waits[:5] == [[f"{unsubscribe}: seen in {k} of 3 passes"] for k in (1, 1, 1, 1, 2)] and waits[5] == []
    assert [r["service"] for r in fake.rows_of(SEP1)] == [U5]


# ----- Unregistered phones (3.5 step 6), through the job -----


def test_ten_unregistered_phones_among_forty_three_are_written_and_the_pass_goes_on_then_three_more(make_scene):
    unknown = {3, 7, 11, 15, 19, 23, 27, 31, 35, 39}
    fake, ris = subscribers(40, unregistered=unknown)
    scene = make_scene(fake, ris)
    held = []
    seen = loop(scene, 2, after=lambda i: held.append(
        [h.device for h in scene.store.line_job().last_pass.items if h.kind == UNREGISTERED]))
    assert [(s[2], s[3]) for s in seen] == [(False, 33), (False, 3)]
    assert seen[1][0] == seen[0][1] + INTERVAL
    assert held == [[phone_name(i) for i in (15, 19, 23, 27, 31, 35, 39)], [phone_name(i) for i in (27, 31, 35, 39)]]
    first = {w[2] for w in writes_of(scene)[:33]}
    assert first == {phone_name(i) for i in range(40) if i not in unknown or i in (3, 7, 11)}
    assert ris.most_in_a_minute() <= lineapply.RIS_JOB_PER_MINUTE


def test_unregistered_phones_held_beyond_three_take_no_cap_slot_and_no_risport_read_in_the_chained_passes(make_scene):
    """Engine gap 3: 60 unregistered phones on the first device names, then 10 registered ones. The
    first pass takes 50 (the cap), writes 3 blind and holds 47; the pass it chains holds those 47
    again with no RisPort read, so its 20 slots go to the rest: the 10 registered phones are
    written, and no other blind write (the chain made its 3)."""
    fake, ris = subscribers(70, unregistered=set(range(60)))
    scene = make_scene(fake, ris)
    queried = []
    seen = loop(scene, 2, after=lambda i: queried.append(len(ris.queries)))
    assert [(s[2], s[3]) for s in seen] == [(True, 3), (False, 10)] and seen[1][0] == seen[0][1]
    assert [w[2] for w in writes_of(scene)] == [phone_name(i) for i in (0, 1, 2, *range(60, 70))]
    assert {name for _, names in ris.queries[:queried[0]] for name in names} == {phone_name(i) for i in range(50)}
    chained = {name for _, names in ris.queries[queried[0]:] for name in names}
    assert chained == {phone_name(i) for i in range(50, 70)}
    assert scene.job.carried == () and (scene.job.spent, scene.job.spent_since) == (3, seen[0][0])  # the chain's 3
    # The next regular pass, at the default interval, starts afresh.
    assert blind_count(scene.job.spent, scene.job.spent_since, now=seen[1][1] + INTERVAL, chain=False)[0] == 0


# ----- The first phone of a model, another host (3.6), through the job -----


def test_the_first_phone_of_a_model_not_tried_goes_alone_and_the_rest_waits_for_start(make_scene):
    fake, ris = subscribers(3)
    scene = make_scene(fake, ris, tried=())
    found = drive(scene, scene.job.turn, scene.store.line_holds, scene.at(2000), scene.job.turn,
                  lambda: scene.store.line_job().last_pass.items, scene.start, scene.job.turn)
    assert found[0] is False  # written alone: not the cap's, so not chained
    assert [(h.kind, h.model, h.protocol, h.device, h.reason) for h in found[1]] == [
        (store.LINE_HOLD_MODEL, "Cisco 8845", "SIP", None,
         f"first phone written: {phone_name(0)}; check its screen, then click Start Processing (Stop Processing "
         "first, if the job is started): the rest of the model waits until then")]
    assert [(t.model, t.protocol, t.device) for t in scene.store.line_tried()] == [("Cisco 8845", "SIP", phone_name(0))]
    assert found[4] == ()  # the rest held by line_hold's row: the page reads it from the table itself
    assert [w[2] for w in writes_of(scene)] == [phone_name(i) for i in range(3)]  # the rest after Start


def test_a_first_phone_whose_hold_cannot_be_stored_brakes_and_its_model_is_not_tried(make_scene, monkeypatch):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris, tried=())

    def broken(*args, **kw):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(scene.store, "add_line_hold", broken)
    drive(scene, scene.job.turn)
    braked(scene, f"{phone_name(0)}: the first Cisco 8845 SIP written could not be stored (OperationalError): see the "
                  "journal, then Start")
    assert scene.store.line_tried() == []
    # Its write stays in flight: settled after the next Start, which holds the rest of the model then.
    assert scene.store.line_job().in_flight.device == phone_name(0)


def test_the_first_phone_of_a_model_holds_the_rest_of_it_as_its_write_settles_before_the_pass_ends(make_scene):
    """A shutdown (or a crash) between the first phone's write, done, and the end of its pass still
    leaves the rest of its model held: else the next pass would write a second phone of that model,
    with nobody having checked the first one."""
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris, tried=())

    def arrange(cancel):
        real = scene.job._on_result  # the engine's report, called once the write's row is settled

        async def report(result):
            if result.outcome == DONE:
                cancel()  # comes at the pass's next wait, before its end
            await real(result)

        scene.job._on_result = report

    cancelled(scene, arrange)
    assert [(h.kind, h.model, h.protocol) for h in scene.store.line_holds()] == [(store.LINE_HOLD_MODEL, "Cisco 8845",
                                                                                  "SIP")]
    assert scene.store.line_job().in_flight is None and writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)]
    restarted(scene)
    fake.posts.clear()
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert "updatePhone" not in fake.kinds() and len(scene.store.line_holds()) == 1  # SEP…01 waits for Start


def stale_copy(fake, *devices):
    """Each device also lists a stale copy of an additional directory's service U1 (its URL edited
    in CUCM without Update Subscriptions): the engine holds the phone at write time, from getPhone."""
    if U1 not in fake.services:
        fake.service(service_row(U1, f"Annuaire {NAME}", MENU))
    for device in devices:
        fake.subscribe(U1, device, url="http://old.example.net/menu")
    return fake


def test_an_untried_first_phone_held_at_write_time_gives_its_place_to_the_others_in_a_chained_pass(make_scene):
    """3.6, "held items are not counted": SEP…00, of a model not tried yet, is the first of its
    model, so select cuts the pass to it; the engine holds it at write time (a stale copy), with
    nothing sent. Else the same phone would be selected and held pass after pass, and nothing else
    written. The next pass goes on at once, holding it: the others are written. The next regular
    pass tries it again, and holds it again: nothing else is left, so it does not chain."""
    fake = PhoneAxl().service(own_row(U5, X))
    fake.phone(phone_name(0), X, model="Cisco 7975", protocol="SCCP").phone(phone_name(1), X).phone(phone_name(2), X)
    stale_copy(fake, phone_name(0))
    scene = make_scene(fake, tried={("Cisco 8845", "SIP")})
    items = []
    seen = loop(scene, 3, after=lambda i: items.append(
        [(h.device, h.kind) for h in scene.store.line_job().last_pass.items]))
    assert [(s[2], s[3]) for s in seen] == [(True, 0), (False, 2), (False, 0)]
    assert seen[1][0] == seen[0][1] and seen[2][0] == seen[1][1] + INTERVAL
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(1), DONE), (JOB, PHONE_WRITE, phone_name(2), DONE)]
    assert items == [[(phone_name(0), STALE)]] * 3  # the chained pass holds it too, and shows it
    assert scene.store.line_holds() == [] and scene.job.carried == ()  # no model waits: its first phone was not written


@pytest.mark.parametrize("stale, turns, written", [
    pytest.param((0,), [(True, 0), (True, 1), (False, 1), (False, 0)], [1, 2], id="one held"),
    pytest.param((0, 1, 2), [(True, 0), (True, 0), (False, 0), (True, 0)], [], id="all held"),
])
def test_cap_slots_taken_by_phones_held_at_write_time_go_to_the_others_in_chained_passes(make_scene, monkeypatch,
                                                                                        stale, turns, written):
    """With a cap of 1, the lowest name's phone, held at write time, takes the pass's only slot: the
    next pass goes on at once without it, and the chain goes on until the others are written. When
    every planned phone is held, each chained pass holds one more, so the chain ends, and the next
    regular pass comes after the full interval (with no RisPort read: nothing came that far)."""
    monkeypatch.setattr(lineservices, "MAX_WRITES_PER_PASS", 1)
    fake, ris = subscribers(3)
    stale_copy(fake, *(phone_name(i) for i in stale))
    scene = make_scene(fake, ris)
    seen = loop(scene, 4)
    assert [(s[2], s[3]) for s in seen] == turns
    assert all(seen[i][0] == seen[i - 1][1] + (0 if seen[i - 1][2] else INTERVAL) for i in range(1, 4))
    assert [w[2] for w in writes_of(scene)] == [phone_name(i) for i in written]
    if not written:
        assert ris.queries == []


def test_a_number_whose_service_points_to_another_host_is_held_with_its_phones_by_the_job(make_scene):
    fake = PhoneAxl().service(own_row(U7, X) | {"url": line_service_url("http://other.example.net/pdm", X)})
    fake.phone(SEP1, X).phone(SEP2, Y)
    scene = make_scene(fake)
    drive(scene, scene.job.turn)
    assert [w[2] for w in writes_of(scene)] == [Y, SEP2] and scene.kinds("updateIpPhoneServices") == 0
    (item,) = scene.store.line_job().last_pass.items
    assert (item.kind, item.number, item.service) == (OTHER_HOST, X, U7)


# ----- The database must work (3.18), and what a pass catches (3.17) -----


def failing(*args, **kw):
    raise sqlite3.OperationalError("database is locked")


def test_a_write_log_row_that_cannot_be_stored_sends_nothing_and_brakes(make_scene, monkeypatch):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    monkeypatch.setattr(scene.store, "record_line_write", failing)
    drive(scene, scene.job.turn)
    braked(scene, f"{phone_name(0)}: its phone could not be stored before it was sent: nothing sent (OperationalError)")
    assert scene.kinds("updatePhone") == 0


def test_a_write_that_cannot_be_settled_brakes_and_nothing_more_is_sent(make_scene, monkeypatch):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    monkeypatch.setattr(scene.store, "settle_line_write", failing)
    drive(scene, scene.job.turn)
    braked(scene, f"{phone_name(0)}: its phone could not be stored once done (OperationalError)")
    assert scene.kinds("updatePhone") == 1 and scene.store.line_job().in_flight.device == phone_name(0)


def test_a_list_the_client_refuses_before_sending_settles_its_row_as_not_sent(make_scene, monkeypatch):
    """Engine gap 1, through the job: update_phone_services refusing before anything was sent (a
    bug) brakes, and its write-log row and in-flight record are settled, so no record is left to
    be found unsettled by every later pass, and the row counts for neither per-phone rule."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)

    async def refuse(self, name, entries):
        raise ValueError("a list with an empty value is never sent")

    monkeypatch.setattr(AxlClient, "update_phone_services", refuse)
    drive(scene, scene.job.turn)
    braked(scene, f"phone {phone_name(0)}: a list with an empty value is never sent: nothing sent")
    assert scene.store.line_job().in_flight is None
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), NOT_SENT)]
    assert phone_limits([phone_name(0)], scene.store.line_writes(0), n=1, now=scene.wall(), started_at=None) == (
        PhoneLimits())


def test_a_per_phone_limit_hold_that_cannot_be_stored_writes_nothing_in_that_pass(make_scene, monkeypatch):
    fake = renamed_by_self_care()
    scene = make_scene(fake, phones={"line_writes_per_day": 1})

    def more():  # Self Care names SEP…00's copy again, and a new phone gets the line
        self_care(fake)()
        fake.phone(phone_name(1), X)
        monkeypatch.setattr(scene.store, "add_line_hold", failing)

    drive(scene, scene.job.turn, more, scene.at(1000 + 61 * MINUTE), scene.job.turn)
    state = scene.store.line_job()
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)]  # neither SEP…00 again nor SEP…01
    assert state.started and not scene.job.halted
    assert state.error == "the per-phone limit's holds could not be stored (OperationalError: database is locked)"


def test_a_soap_fault_that_cannot_be_held_until_the_next_start_brakes(make_scene, monkeypatch):
    """Else the faulted item would be tried again at every pass."""
    fake, ris = subscribers(2)
    fake.inject("updatePhone", "fault", target=phone_name(0))
    scene = make_scene(fake, ris)
    monkeypatch.setattr(scene.store, "add_line_hold", failing)
    drive(scene, scene.job.turn)
    braked(scene, f"{phone_name(0)}: its SOAP fault could not be held until the next Start (OperationalError): see the "
                  "journal, then Start")
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), FAULT)]  # nothing more sent


def test_a_brake_that_cannot_be_stored_still_stops_the_job_in_this_process(make_scene, monkeypatch, caplog):
    fake, ris = subscribers(2)
    ris.phone(phone_name(0), "never")
    scene = make_scene(fake, ris)
    monkeypatch.setattr(scene.store, "stop_line_job", failing)
    found = drive(scene, scene.job.turn, fake.posts.clear, scene.job.turn, lambda: list(fake.posts))
    assert scene.store.line_job().started and scene.job.halted and scene.job.brake_reason == NOT_BACK_REASON
    assert "the brake could not be stored (OperationalError): the job stays stopped in this process" in caplog.text
    assert found[-1] == [] and scene.kinds("updatePhone") == 0
    # The write's in-flight record stays, the trace of the surprise: after a restart of PDM
    # (the database working again), its settling brakes again, before anything else is read.
    assert scene.store.line_job().in_flight.device == phone_name(0)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), IN_FLIGHT)]
    monkeypatch.undo()
    restarted(scene)
    drive(scene, scene.job.note_restart, scene.job.turn)
    braked(scene, settle_reason(phone_name(0), "done, but not registered again within 3 minutes of the write"))
    assert scene.kinds("updatePhone") == 0 and "carriers" not in fake.kinds()


def test_a_brake_stored_late_is_stored_by_the_next_call_with_its_first_reason_and_time(make_scene, monkeypatch):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    real, calls = scene.store.stop_line_job, []

    def once_locked(*args):
        calls.append(args)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    monkeypatch.setattr(scene.store, "stop_line_job", once_locked)
    assert asyncio.run(scene.job.brake(NOT_BACK_REASON)) is False
    at = scene.job.brake_at
    scene.clock.now += MINUTE
    assert asyncio.run(scene.job.brake("a second reason")) is True
    assert asyncio.run(scene.job.brake("a third reason")) is True and len(calls) == 2  # stored: not again
    braked(scene, NOT_BACK_REASON)
    assert scene.store.line_job().changed_at == at


def test_a_brake_that_could_not_be_stored_is_stored_at_the_next_turn_with_nothing_read(make_scene, monkeypatch):
    """A brake outside any write (here the convergence check's), whose store failed once: nothing
    in the pass calls brake() again, so each turn while the job is stopped in this process tries it
    again, with its first reason and time, and reads nothing. Else, the database working again, a
    restart of PDM would read the job Started and go on."""
    fake, ris = subscribers(1)

    def undo(f):  # between the write and the plan at the end of the pass, someone names the copy again
        for r in f.rows_of(phone_name(0)):
            r["subname"] = "Mon nom"

    fake.hook("carriers", undo, call=2)
    scene = make_scene(fake, ris)
    real, calls = scene.store.stop_line_job, []

    def once_locked(*args):
        calls.append(args)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    monkeypatch.setattr(scene.store, "stop_line_job", once_locked)
    posts = []
    seen = loop(scene, 2, after=lambda i: posts.append(len(fake.posts)))
    assert seen[1][5].started and len(calls) == 2  # still Started in the database after the first turn
    braked(scene, f"PDM's plan does not converge on {phone_name(0)} {NOT_CONVERGING}")
    assert scene.store.line_job().changed_at == scene.job.brake_at < WALL + seen[1][0]  # its first time
    assert posts[1] == posts[0] and seen[1][3] == 0  # the second turn read and sent nothing


@pytest.mark.parametrize("arrange, outcome, reason", [
    pytest.param(lambda fake, ris: ris.phone(phone_name(0), "never"), NOT_BACK, NOT_BACK_REASON, id="not back"),
    pytest.param(lambda fake, ris: fake.inject("updatePhone", "stored-timeout"), MAYBE_DONE,
                 f"phone {phone_name(0)} maybe done (done: read back as sent)", id="maybe done"),
])
def test_a_shutdown_just_after_a_surprising_write_settled_still_leaves_the_job_braked(make_scene, arrange, outcome,
                                                                                    reason):
    """The brake is stored before the write's in-flight record is cleared: a shutdown (or a crash)
    between the write's settling and the end of its pass never leaves the job Started with no trace
    of the surprise, which the next start would then never see."""
    fake, ris = subscribers(2)
    arrange(fake, ris)
    scene = make_scene(fake, ris)

    def arrange_cancel(cancel):
        real = scene.job._on_result  # the engine's report, called once the write's row is settled

        async def report(result):
            if result.outcome == outcome:
                cancel()  # comes at the pass's next wait, before its end
            await real(result)

        scene.job._on_result = report

    cancelled(scene, arrange_cancel)
    braked(scene, reason)
    assert scene.store.line_job().in_flight is None and writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), outcome)]
    assert scene.kinds("updatePhone") == 1


def test_three_soap_faults_held_while_the_job_is_started_brake_the_next_pass_before_it_writes(make_scene):
    """Their brake was lost (it could not be stored, or PDM stopped just before it was): only
    a Start deletes line_hold's rows, so the next pass finds them and brakes again."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    for i in range(3):
        scene.store.add_line_hold(store.LINE_HOLD_FAULT, "its write got a SOAP fault", device=f"SEP00000000009{i}",
                                  now=scene.wall() + i)
    drive(scene, scene.job.turn)
    braked(scene, "3 SOAP faults since the last Start, the last on SEP000000000092: see Held Items, then Start")
    assert scene.kinds("updatePhone") == 0 and writes_of(scene) == []


@pytest.mark.parametrize("what", ["line_holds", "line_writes", "line_tried", "labels"])
def test_a_pass_whose_database_reads_fail_writes_nothing_and_does_not_brake(make_scene, monkeypatch, what):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    monkeypatch.setattr(scene.store, what, failing)
    drive(scene, scene.job.turn)
    state = scene.store.line_job()
    assert state.started and not scene.job.halted and scene.kinds("updatePhone") == 0
    assert state.error == "the pass's reads failed (OperationalError: database is locked)"


def test_the_jobs_state_unreadable_between_two_writes_ends_the_pass_and_is_its_last_error(make_scene, monkeypatch,
                                                                                         caplog):
    """should_stop cannot tell whether the job is still started (a Stop from the command line is
    read there): the engine sends nothing more, and the pass's end says why, with no brake."""
    fake, ris = subscribers(3)
    scene = make_scene(fake, ris)
    real, broken = scene.store.line_job_runs, []

    def runs():
        if broken:
            raise sqlite3.OperationalError("database is locked")
        return real()

    monkeypatch.setattr(scene.store, "line_job_runs", runs)
    fake.hook("updatePhone", lambda f: broken.append(True))  # from SEP…00's write on
    drive(scene, scene.job.turn)
    state = scene.store.line_job()
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)] and scene.kinds("updatePhone") == 1
    assert state.started and not state.braked and not scene.job.halted
    assert state.error == ("the job's state could not be read during the pass, so it ended (OperationalError: "
                           "database is locked)")
    assert (state.last_pass.written, state.last_pass.left) == (1, 2)
    assert "the next pass comes at the interval" in caplog.text


def test_an_exception_not_foreseen_in_the_loop_itself_brakes_and_the_loop_goes_on_after_the_next_start(
        make_scene, monkeypatch, caplog):
    """Outside any pass, in the loop: it never comes out of Job.run (it would end State.run's
    TaskGroup, and every refresh job with it). The job brakes, and the loop waits for the next
    Start, which a failure that comes back cannot spin on."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    real, failed = linejob.next_pass_at, []

    def next_pass(ended, *, chained, interval):
        if not failed:
            failed.append(True)
            raise RuntimeError(f"no '{NAME}' here")
        return real(ended, chained=chained, interval=interval)

    monkeypatch.setattr(linejob, "next_pass_at", next_pass)
    waited = []

    class StartWhenBraked(asyncio.Event):
        async def wait(self):
            if scene.job.brake_reason is not None and not self.is_set():  # an admin reads the reason, then Starts
                waited.append((scene.job.brake_reason, scene.store.line_job().reason))
                scene.start()
            return await super().wait()

    turns, real_turn = [], scene.job.turn

    async def counted():
        turns.append(await real_turn())
        if len(turns) == 2:
            raise Enough
        return turns[-1]

    scene.job.turn = counted
    new_loop(scene)
    scene.job.wake = StartWhenBraked()

    async def go():
        async with scene.fake.client:
            with pytest.raises(Enough):
                await scene.job.run()

    asyncio.run(go())
    reason = "an error not foreseen (RuntimeError: no): see the journal, then Start"
    assert waited == [(reason, reason)] and len(turns) == 2
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)]  # the first turn's
    assert scene.store.line_job().started and not scene.job.halted and NAME not in caplog.text


def test_an_exception_not_foreseen_after_a_post_brakes_with_its_type_and_first_words_only(make_scene, monkeypatch,
                                                                                         caplog):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)

    def bug(*args):
        raise RuntimeError(f"no '{NAME}' in the list")

    monkeypatch.setattr(lineapply, "after_problem", bug)
    drive(scene, scene.job.turn)
    braked(scene, "an error not foreseen (RuntimeError: no): see the journal, then Start")
    assert scene.kinds("updatePhone") == 1 and NAME not in caplog.text
    assert scene.store.line_job().in_flight.device == phone_name(0)  # sent and never settled: the next pass's


def test_an_exception_not_foreseen_at_the_end_of_a_pass_that_wrote_brakes(make_scene, monkeypatch, caplog):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)

    def bug(*args, **kw):
        raise KeyError(NAME)

    monkeypatch.setattr(linejob, "convergence_problem", bug)
    drive(scene, scene.job.turn)
    braked(scene, "an error not foreseen (KeyError): see the journal, then Start")
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)] and NAME not in caplog.text


def test_a_pass_ends_at_its_time_limit_before_a_new_item_and_the_next_one_goes_on_at_once(make_scene, monkeypatch):
    monkeypatch.setattr(linejob, "PASS_MAX_SECONDS", 50)  # each SIP phone takes 20 s: its wait until it is back
    fake, ris = subscribers(5)
    scene = make_scene(fake, ris)
    seen = loop(scene, 3)
    assert [(s[2], s[3]) for s in seen] == [(True, 3), (False, 2), (False, 0)]
    assert seen[1][0] == seen[0][1] and seen[0][1] - seen[0][0] >= 50 and seen[2][0] == seen[1][1] + INTERVAL
    assert [w[2] for w in writes_of(scene)] == [phone_name(i) for i in range(5)]


def test_an_exception_not_foreseen_before_any_write_is_recorded_and_the_next_pass_comes(make_scene, monkeypatch,
                                                                                       caplog):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)

    def bug(*args, **kw):
        raise RuntimeError(f"no '{NAME}' in the plan")

    monkeypatch.setattr(linejob, "select", bug)
    seen = loop(scene, 2)
    assert seen[1][0] == seen[0][1] + INTERVAL and not scene.job.halted
    state = scene.store.line_job()
    assert state.started and state.error == "the pass failed before any write (RuntimeError: no)"
    assert NAME not in caplog.text and scene.kinds("updatePhone") == 0


# ----- What the job stores, shows and logs names no label, copy name or service name (3.13) -----


def test_the_summary_and_the_log_name_devices_numbers_and_uuids_only(make_scene, caplog):
    caplog.set_level(logging.DEBUG, logger="voicepdm")
    own = own_row(U5, X, NAME) | {"asciiname": wanted_service(X, NAME, URL).ascii_name}  # as the label wants it
    fake = PhoneAxl().service(own).service(service_row(U1, f"Fournisseurs {NAME}", MENU))
    fake.phone(phone_name(0), X).phone(phone_name(1), X).phone(phone_name(2), X)
    fake.subscribe(U5, phone_name(0), name="Mon nom")  # a rewrite to the label
    fake.subscribe(U1, phone_name(2), name=f"Annuaire {NAME}", url="http://old.example.net/menu")  # a stale copy
    scene = make_scene(fake, labels={X: NAME})
    drive(scene, scene.job.turn)
    assert [w[2] for w in writes_of(scene)] == [phone_name(0), phone_name(1)]
    state = scene.store.line_job()
    (item,) = state.last_pass.items
    assert (item.device, item.kind, item.reason) == (
        phone_name(2), STALE, f"stale copy of service {U1[:8]}: Update Subscriptions on it in CUCM first")
    assert state.last_pass.kinds == {STALE: 1}
    stored = json.dumps([state.last_pass.items, state.reason, state.error], default=str, ensure_ascii=False)
    for text in (caplog.text, stored):
        assert NAME not in text and "Mon nom" not in text and "Fournisseurs" not in text and "Annuaire" not in text


def test_a_pass_summary_counts_the_report_and_keeps_its_held_items_in_the_pages_order():
    held = [Hold(UNREGISTERED, "not registered: waits", device=SEP2), Hold(PARAMETERS, "1 row", device=SEP1),
            Hold(FAULTED, "fault", device=SEP3), Hold(REMOVAL_WAITING, "seen in 1 of 3 passes", device=SEP4)]
    results = [phone_done(SEP1), phone_done(SEP2, FAULT), phone_done(SEP3, MAYBE_DONE), phone_done(SEP4, NOT_BACK),
               ItemResult(WriteItem(ADD, number=X), DONE)]
    summary = pass_summary(at=T, seconds=12.5, report=Report(tuple(results), tuple(held), None, 4, None, 12.5),
                           holds=held, waiting=1, since={held[3]: T - 600})
    assert (summary.added, summary.written, summary.not_done, summary.maybe_done, summary.left) == (1, 2, 1, 1, 4)
    assert (summary.held, summary.waiting, summary.run_file) == (4, 1, None)
    assert [(h.kind, h.at) for h in summary.items] == [(REMOVAL_WAITING, T - 600), (UNREGISTERED, T), (PARAMETERS, T)]
    assert summary.kinds == {REMOVAL_WAITING: 1, UNREGISTERED: 1, PARAMETERS: 1}
    assert pass_summary(at=T, seconds=1.0, report=None, holds=(), waiting=0) == LinePass(T, 1.0)


# ----- A write a restart of PDM cut, settled by the next pass (3.18) ----------------------------------


def phone_read(device, entries, *, parameters=0, name=None):
    rows = tuple(lineapply.SubscriptionRow(f"row-{i}", e.uuid, e.button, parameters) for i, e in enumerate(entries))
    return lineapply.PhoneRead("p", name or device, "1", "Cisco 8845", "SIP", 0, rows, ())


def test_the_run_files_record_of_a_cut_phone_write_is_its_one_write_of_that_device():
    record = LineInFlight(write=1, op=PHONE_WRITE, at=T, device=SEP1.lower())
    one = {"op": PHONE_WRITE, "device": SEP1, "before": [], "sent": []}
    other = {"op": PHONE_WRITE, "device": SEP2}
    assert linejob.cut_write({"writes": [other, one, {"op": ADD, "number": X}]}, record) is one  # by any spelling
    for doc in ({"writes": [other]}, {"writes": [one, dict(one)]}, {"writes": "x"}, [], None, {}):
        assert linejob.cut_write(doc, record) is None  # none, or twice: the lists cannot be compared
    assert linejob.cut_write({"writes": [one]}, replace(record, device=None)) is None


def test_a_cut_phone_write_is_done_as_sent_not_done_as_before_and_anything_else_does_not_settle():
    copy = PhoneEntry(U5, X, X, line_service_url(URL, X), 0, "", X)
    foreign = PhoneEntry(U1, "Intercom", "Intercom", "http://x/i", 0, "", "")
    before, sent = (foreign,), (foreign, copy)
    verdict = linejob.cut_verdict
    assert verdict(before, sent, phone_read(SEP1, sent), sent, SEP1) == DONE
    assert verdict(before, sent, phone_read(SEP1, before), before, SEP1.lower()) == linejob.NOT_DONE
    renamed = (foreign, replace(copy, name="Mon nom"))
    assert verdict(before, sent, phone_read(SEP1, renamed), renamed, SEP1) is None  # a third list
    assert verdict(before, sent, phone_read(SEP1, sent), before, SEP1) is None  # getPhone and SQL disagree
    assert verdict(before, sent, None, sent, SEP1) is None  # no row: the device is gone
    assert verdict(before, sent, phone_read(SEP1, sent, name=SEP2), sent, SEP1) is None  # another device
    assert verdict(before, sent, phone_read(SEP1, sent, parameters=1), sent, SEP1) is None  # a parameter row
    assert verdict(sent, sent, phone_read(SEP1, sent), sent, SEP1) is None  # nothing tells them apart


def restarted(scene):
    """A restart of PDM: a new job on the same database and the same CUCM; what the job kept
    in memory is gone."""
    scene.job = Job(axl=scene.fake.client, ris=scene.ris, store=scene.store, cfg=scene.job.cfg, clock=scene.ris.clock,
                    wall=scene.wall, sleep=scene.ris.clock.sleep)
    return scene.job


def cut_during(scene, kind="updatePhone", **kw):
    """The service shut down during the first POST of `kind`, which CUCM stored (a phone restarts),
    then started again: the record stays in flight, marked "shutdown during a write". Gives it."""
    cancelled(scene, lambda cancel: scene.fake.hook(kind, lambda f: cancel(), **kw))
    record = scene.store.line_job().in_flight
    assert record is not None and record.shutdown
    restarted(scene)
    return record


def settle_reason(device, why):
    return f"{device}: its write cut by a restart of PDM does not settle ({why}: check it, then Start)"


def test_a_phone_write_cut_by_a_restart_found_as_sent_is_done_once_it_is_back_and_the_pass_goes_on(make_scene,
                                                                                                    caplog):
    caplog.set_level(logging.INFO, logger="voicepdm")
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    record = cut_during(scene)
    restart_at, polled = ris.restarted[phone_name(0)], len(ris.times(phone_name(0)))
    drive(scene, scene.job.note_restart, scene.job.turn)
    state = scene.store.line_job()
    assert state.in_flight is None and state.started and not scene.job.halted and state.crash_at is None
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE), (JOB, PHONE_WRITE, phone_name(1), DONE)]
    assert scene.kinds("updatePhone") == 2  # SEP…00's write is never sent again
    polls = ris.times(phone_name(0))[polled:]
    assert polls and polls[-1] >= restart_at + 10  # polled until RisPort showed a newer TimeStamp
    assert record.registered is True and record.timestamp == 1_764_000_000
    assert (f"line services: job: {phone_name(0)}: its write cut by a restart of PDM settled: done: CUCM has it "
            "as sent; back on RisPort") in caplog.text


def test_a_phone_write_cut_by_a_restart_found_as_before_is_not_done_and_waits_for_the_spacing(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    fake.rows = [r for r in fake.rows if r["device"].upper() != phone_name(0)]  # CUCM never took it
    polled = len(ris.times(phone_name(0)))
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), linejob.NOT_DONE),
                                (JOB, PHONE_WRITE, phone_name(1), DONE)]
    state = scene.store.line_job()
    assert state.in_flight is None and not state.braked and len(ris.times(phone_name(0))) == polled
    # Its POST counts all the same: the phone waits for the 60-minute spacing, then is written.
    assert [(h.device, h.kind) for h in state.last_pass.items] == [(phone_name(0), SPACED)]
    drive(scene, scene.at(scene.clock() + HOUR), scene.job.turn)
    assert writes_of(scene)[-1] == (JOB, PHONE_WRITE, phone_name(0), DONE)


def test_a_phone_write_cut_by_a_restart_found_neither_as_sent_nor_as_before_brakes_and_is_cleared(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    fake.rows_of(phone_name(0))[0]["subname"] = "Mon nom"  # someone changed it since
    fake.posts.clear()
    drive(scene, scene.job.note_restart, scene.job.turn)
    braked(scene, settle_reason(phone_name(0), "CUCM has it neither as sent nor as before"))
    assert "updatePhone" not in fake.kinds() and "carriers" not in fake.kinds()  # nothing else read or sent
    assert scene.store.line_job().in_flight is None
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), linejob.NOT_SETTLED)]


def test_a_stop_while_a_cut_write_is_settled_lets_it_settle_then_ends_the_pass_with_nothing_more_read(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    stop, during = stop_from_the_page(scene), []

    def stop_while_settling():  # what the page reads then: Start is refused, "the pass in progress ends after SEP…"
        stop()
        during.append((scene.job.running, scene.job.writing))

    on_query(ris, len(ris.queries) + 1, stop_while_settling)  # during the settling's RisPort wait
    fake.posts.clear()
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert during == [(True, phone_name(0))] and (scene.job.running, scene.job.writing) == (False, None)
    state = scene.store.line_job()
    assert state.in_flight is None and (state.changed_by, state.braked) == (ADMIN, False)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)]
    assert "carriers" not in fake.kinds() and "updatePhone" not in fake.kinds()


def test_a_cut_write_that_does_not_settle_stays_in_flight_while_its_brake_cannot_be_stored(make_scene, monkeypatch):
    """Cleared, the record would leave nothing to brake on after a restart: the job would read
    Started again and go on."""
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    fake.rows_of(phone_name(0))[0]["subname"] = "Mon nom"  # someone changed it since
    monkeypatch.setattr(scene.store, "stop_line_job", failing)
    drive(scene, scene.job.note_restart, scene.job.turn)
    state = scene.store.line_job()
    assert scene.job.halted and state.started and state.in_flight is not None
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), IN_FLIGHT)]
    monkeypatch.undo()
    restarted(scene)
    drive(scene, scene.job.note_restart, scene.job.turn)
    braked(scene, settle_reason(phone_name(0), "CUCM has it neither as sent nor as before"))
    assert scene.store.line_job().in_flight is None and scene.kinds("updatePhone") == 1
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), linejob.NOT_SETTLED)]


def test_a_phone_not_registered_before_its_cut_write_is_not_waited_for(make_scene, caplog):
    caplog.set_level(logging.INFO, logger="voicepdm")
    fake, ris = subscribers(2, unregistered={0})
    scene = make_scene(fake, ris)
    record = cut_during(scene)
    polled = len(ris.times(phone_name(0)))
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert record.registered is False and len(ris.times(phone_name(0))) == polled
    assert writes_of(scene)[0] == (JOB, PHONE_WRITE, phone_name(0), DONE) and not scene.job.halted
    assert "settled: done: CUCM has it as sent (not registered before: not waited for)" in caplog.text


@pytest.mark.parametrize("how, why", [
    ("never", "done, but not registered again within 3 minutes of the write"),
    ("same", "done, but registered, with no newer TimeStamp within 3 minutes of the write (no restart seen)"),
])
def test_a_phone_found_as_sent_and_not_back_within_3_minutes_of_its_write_brakes(make_scene, how, why):
    fake, ris = subscribers(2, how={0: how})
    scene = make_scene(fake, ris)
    cut_during(scene)
    began, polled = scene.clock(), len(ris.times(phone_name(0)))
    drive(scene, scene.job.note_restart, scene.job.turn)
    braked(scene, settle_reason(phone_name(0), why))
    polls = ris.times(phone_name(0))[polled:]
    assert len(polls) >= 2 and polls[-1] <= began + lineapply.RIS_WAIT_SECONDS
    assert ris.most_in_a_minute() <= lineapply.RIS_JOB_PER_MINUTE
    assert scene.kinds("updatePhone") == 1 and scene.store.line_job().in_flight is None


@pytest.mark.parametrize("how, brakes", [("back", False), ("never", True)])
def test_a_restart_longer_than_3_minutes_still_polls_risport_once(make_scene, how, brakes):
    fake, ris = subscribers(1, how={0: how})
    scene = make_scene(fake, ris)
    cut_during(scene)
    ris.clock.now += HOUR  # PDM came back an hour later
    polled = len(ris.times(phone_name(0)))
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert len(ris.times(phone_name(0))) == polled + 1 and scene.job.halted is brakes
    assert scene.store.line_job().in_flight is None


def test_the_first_phone_of_a_model_found_done_after_a_restart_holds_the_rest_of_its_model(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris, tried=())
    cut_during(scene)
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)] and scene.kinds("updatePhone") == 1
    (hold,) = scene.store.line_holds()
    assert (hold.kind, hold.model, hold.protocol, hold.device) == (store.LINE_HOLD_MODEL, "Cisco 8845", "SIP", None)
    assert hold.reason == (f"first phone written: {phone_name(0)}; check its screen, then click Start Processing "
                           "(Stop Processing first, if the job is started): the rest of the model waits until then")
    assert [(t.model, t.protocol, t.device) for t in scene.store.line_tried()] == [("Cisco 8845", "SIP", phone_name(0))]
    scene.start()  # an admin checked its screen
    drive(scene, scene.job.turn)
    assert writes_of(scene)[-1] == (JOB, PHONE_WRITE, phone_name(1), DONE)


def test_a_first_phone_found_done_but_not_waited_for_holds_its_model_and_leaves_it_untried(make_scene):
    fake, ris = subscribers(2, unregistered={0})
    scene = make_scene(fake, ris, tried=())
    cut_during(scene)
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert [h.kind for h in scene.store.line_holds()] == [store.LINE_HOLD_MODEL] and scene.store.line_tried() == []


def an_add():
    """+33140000101 on SEP…00, with no service yet: the pass adds it, then subscribes the phone."""
    return PhoneAxl().phone(phone_name(0), X), FakeRis(FakeClock())


@pytest.mark.parametrize("text", lineservices.service_descriptions(X), ids=["today's", "old"])
def test_a_service_add_cut_by_a_restart_and_found_once_by_its_description_is_adopted(make_scene, caplog, text):
    """The old text: the restart was the upgrade to 0.3.0."""
    caplog.set_level(logging.INFO, logger="voicepdm")
    fake, ris = an_add()
    scene = make_scene(fake, ris)
    record = cut_during(scene, "addIpPhoneServices")
    (uuid_,) = fake.described(X)
    fake.services[uuid_]["description"] = text
    assert (record.op, record.number, record.service) == (ADD, X, None)
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert writes_of(scene) == [(JOB, ADD, X, DONE), (JOB, PHONE_WRITE, phone_name(0), DONE)]
    assert scene.store.line_writes(0)[0].service == uuid_ and scene.kinds("addIpPhoneServices") == 1
    assert (f"{X} service {lineapply.short(uuid_)}: its service add cut by a restart of PDM settled: done: "
            f"service {lineapply.short(uuid_)} has its description, adopted") in caplog.text


@pytest.mark.parametrize("change, why", [
    (lambda fake: fake.services.pop(fake.described(X)[0]), "no service has its description"),
    (lambda fake: fake.service(own_row(U6, X)), "2 services have PDM's description for it"),
    (lambda fake: fake.service(own_row(U6, X) | {"description": lineservices.OLD_DESCRIPTION + X}),
     "2 services have PDM's description for it"),
])
def test_a_service_add_cut_by_a_restart_found_by_its_description_none_or_twice_brakes(make_scene, change, why):
    fake, ris = an_add()
    scene = make_scene(fake, ris)
    cut_during(scene, "addIpPhoneServices")
    change(fake)
    drive(scene, scene.job.note_restart, scene.job.turn)
    braked(scene, f"{X}: its service add cut by a restart of PDM does not settle ({why}: check it, then Start)")
    assert scene.store.line_job().in_flight is None and writes_of(scene) == [(JOB, ADD, X, linejob.NOT_SETTLED)]


@pytest.mark.parametrize("op", [UPDATE, REMOVE])
def test_a_service_update_or_removal_cut_by_a_restart_is_settled_by_the_passs_fresh_plan(make_scene, op):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    drive(scene, lambda: scene.store.record_line_write(JOB, op, number=X, service=U5, in_flight=True,
                                                       now=scene.wall()),
          scene.job.turn)
    assert writes_of(scene) == [(JOB, op, X, linejob.SETTLED), (JOB, PHONE_WRITE, phone_name(0), DONE)]
    assert scene.store.line_job().in_flight is None and not scene.job.halted


def test_a_cut_phone_write_whose_run_file_cannot_be_read_or_holds_it_twice_brakes(make_scene, tmp_path):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    twice = tmp_path / "twice.json"
    write = {"op": PHONE_WRITE, "device": phone_name(0), "pkid": "x", "before": [], "sent": []}
    twice.write_text(json.dumps({"writes": [write, write]}), encoding="utf-8")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    for path, why in ((tmp_path / "gone.json", "its run file cannot be read (FileNotFoundError)"),
                      (broken, "its run file cannot be read (JSONDecodeError)"),
                      (twice, "its run file does not hold its lists once")):
        scene.start()
        drive(scene, lambda: scene.store.record_line_write(JOB, PHONE_WRITE, device=phone_name(0), in_flight=True,
                                                           registered=True, timestamp=1, run_file=path,
                                                           now=scene.wall()),
              scene.job.turn)
        braked(scene, settle_reason(phone_name(0), why))
        assert scene.store.line_job().in_flight is None and fake.posts == []


@pytest.mark.parametrize("kind, what, reason", [
    ("getPhone", "fault", settle_reason(phone_name(0), "a read failed (CucmFault: Item not valid)")),
    ("columns", "401", refusal_reason(soap.CucmAuthError("HTTP 401"))),
])
def test_a_read_that_fails_while_a_cut_write_is_settled_brakes_and_a_refusal_says_so(make_scene, caplog, kind, what,
                                                                                      reason):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    cut_during(scene)
    fake.inject(kind, what, text=f"Item not valid: '{NAME}' was not found")
    fake.posts.clear()
    drive(scene, scene.job.note_restart, scene.job.turn)
    braked(scene, reason)
    assert scene.store.line_job().in_flight is None and NAME not in caplog.text
    assert "carriers" not in fake.kinds() and "updatePhone" not in fake.kinds()  # the pass read nothing more


def test_a_settled_write_whose_outcome_cannot_be_stored_brakes(make_scene, monkeypatch, caplog):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    cut_during(scene)
    monkeypatch.setattr(scene.store, "settle_line_write", failing)
    drive(scene, scene.job.note_restart, scene.job.turn)
    braked(scene, f"{phone_name(0)}: its write cut by a restart of PDM does not settle (done: CUCM has it as "
                  "sent; back on RisPort, which could not be stored (OperationalError): see the journal, then Start)")
    assert "the write cut by a restart could not be cleared (OperationalError)" in caplog.text
    assert scene.kinds("updatePhone") == 1


def test_a_first_phones_hold_that_cannot_be_stored_after_a_restart_brakes_and_its_model_stays_untried(
        make_scene, monkeypatch):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris, tried=())
    cut_during(scene)
    monkeypatch.setattr(scene.store, "add_line_hold", failing)
    drive(scene, scene.job.note_restart, scene.job.turn)
    assert scene.job.halted and "which could not be stored (OperationalError)" in scene.job.brake_reason
    assert scene.store.line_tried() == [] and scene.kinds("updatePhone") == 1


def test_a_cancellation_while_a_cut_write_is_settled_keeps_it_marked_and_the_next_start_settles_it(make_scene):
    """Two clean restarts in a row, the second during the first one's settling (its RisPort wait):
    the record stays, marked each time, so neither counts as a crash's; the third start settles it."""
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    cancelled(scene, lambda cancel: on_query(ris, len(ris.queries) + 1, cancel))
    state = scene.store.line_job()
    assert state.in_flight is not None and state.in_flight.shutdown and not scene.job.halted
    restarted(scene)
    drive(scene, scene.job.note_restart, scene.job.turn)
    state = scene.store.line_job()
    assert state.in_flight is None and state.started and state.crash_at is None
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE), (JOB, PHONE_WRITE, phone_name(1), DONE)]


# ----- A write a restart cut, settled as PDM starts, whatever the job's state (3.18) --------------
#
# "Clear it at startup": the job's loop (Job.run) settles the in-flight record a
# restart left before anything else, read only, also while the job is stopped or braked, so that
# `directory-sync apply` and `restore` (which refuse while one is there) never wait for a Start, and a
# Start never has to write the plan to settle it.


async def no_health():
    return None


def writer_refusal(scene):
    """What `directory-sync apply` and `restore` answer now: the local service never answers here."""
    ctx = type("Ctx", (), {"store": scene.store, "local_health": staticmethod(no_health)})()
    return asyncio.run(cli.writer_refusal(scene.job.cfg, ctx))


NO_HEALTH = cli.health_refusal(None, None, apply=True)[0]


@pytest.mark.parametrize("by, reason", [(store.LINE_BY_INSTALL, "not run since 2026-11-29 10:00 UTC"),
                                        (ADMIN, None), ("command line (root)", None)])
def test_a_write_cut_by_a_restart_is_settled_as_pdm_starts_while_the_job_is_stopped(make_scene, by, reason):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    scene.store.stop_line_job(by, reason, now=scene.wall())  # it comes up Stopped, or was stopped before
    assert writer_refusal(scene).startswith(f"the job's write {phone_name(0)} of ")  # refused while it waits
    restart_at, polled, during = ris.restarted[phone_name(0)], len(ris.times(phone_name(0))), []
    on_query(ris, len(ris.queries) + 1, lambda: during.append((scene.job.running, scene.job.writing)))
    fake.posts.clear()
    loop(scene, 1)
    state = scene.store.line_job()
    assert state.in_flight is None and (state.state, state.changed_by, state.reason) == (store.LINE_STOPPED, by,
                                                                                         reason)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)] and not scene.job.halted
    assert "updatePhone" not in fake.kinds() and "carriers" not in fake.kinds()  # its own reads, nothing else
    polls = ris.times(phone_name(0))[polled:]
    assert polls and polls[-1] >= restart_at + 10  # waited for until RisPort showed a newer TimeStamp
    # Meanwhile the page refuses a Start: "the pass in progress ends after SEP…".
    assert during == [(True, phone_name(0))] and (scene.job.running, scene.job.writing) == (False, None)
    assert writer_refusal(scene) == NO_HEALTH  # no longer the write in flight: no Start needed


def test_a_write_cut_by_a_restart_found_as_before_at_start_is_not_done_and_the_job_stays_stopped(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    scene.store.stop_line_job(ADMIN, now=scene.wall())
    fake.rows = [r for r in fake.rows if r["device"].upper() != phone_name(0)]  # CUCM never took it
    polled = len(ris.times(phone_name(0)))
    fake.posts.clear()
    loop(scene, 1)
    state = scene.store.line_job()
    assert state.in_flight is None and (state.changed_by, state.braked, scene.job.halted) == (ADMIN, False, False)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), linejob.NOT_DONE)]
    assert len(ris.times(phone_name(0))) == polled and "updatePhone" not in fake.kinds()


def test_a_started_job_settles_a_cut_write_as_pdm_starts_before_its_first_pass(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    seen = loop(scene, 1)
    assert seen[0][5].in_flight is None  # settled before the first turn began
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE), (JOB, PHONE_WRITE, phone_name(1), DONE)]
    assert scene.kinds("updatePhone") == 2 and scene.store.line_job().started  # SEP…00's never sent again


def test_a_write_cut_by_a_restart_that_does_not_settle_at_start_keeps_crashed_twice_and_is_logged(make_scene,
                                                                                                monkeypatch, caplog):
    """The second crash in 24 hours brakes first (note_restart), with its reason; the record, settled
    then all the same, does not settle: the brake keeps its first reason, so the record's own is
    logged, and the record is cleared (its row NOT_SETTLED)."""
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    first = scene.store.record_line_write(JOB, PHONE_WRITE, device=phone_name(1), in_flight=True,
                                          now=scene.wall() - HOUR)
    scene.store.note_line_crash()  # a first crash an hour ago, counted at that start, then settled
    scene.store.settle_line_write(first, DONE)
    monkeypatch.setattr(scene.store, "mark_line_shutdown", failing)  # this stop is a crash's too: nothing marks
    cancelled(scene, lambda cancel: fake.hook("updatePhone", lambda f: cancel()))
    monkeypatch.undo()
    assert scene.store.line_job().in_flight.shutdown is False
    restarted(scene)
    fake.rows_of(phone_name(0))[0]["subname"] = "Mon nom"  # someone changed it since: neither as sent nor as before
    fake.posts.clear()
    loop(scene, 1)
    braked(scene, CRASHED_TWICE)
    assert scene.store.line_job().in_flight is None
    assert writes_of(scene)[-1] == (JOB, PHONE_WRITE, phone_name(0), linejob.NOT_SETTLED)
    unsettled = settle_reason(phone_name(0), "CUCM has it neither as sent nor as before")
    assert [r.levelname for r in caplog.records if unsettled in r.getMessage()] == ["ERROR"]
    assert "updatePhone" not in fake.kinds()


def test_a_write_cut_by_a_restart_while_a_command_line_run_writes_waits_for_the_first_pass_once_started(
        make_scene, caplog):
    caplog.set_level(logging.INFO, logger="voicepdm")
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    scene.store.stop_line_job(ADMIN, now=scene.wall())
    lock = FileLock(lineapply.lock_path(scene.store.path))
    lock.acquire()
    fake.posts.clear()
    try:
        loop(scene, 1)
    finally:
        lock.release()
    assert fake.posts == [] and scene.store.line_job().in_flight is not None and not scene.job.halted
    assert (f"line services: job: {phone_name(0)}: the write cut by a restart is settled later: a command-line run "
            "is writing") in caplog.text
    scene.start()
    drive(scene, scene.job.turn)
    assert scene.store.line_job().in_flight is None
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE), (JOB, PHONE_WRITE, phone_name(1), DONE)]


@pytest.mark.parametrize("turned, brakes", [(3 * DAY, False), (HOUR, True)])
def test_a_record_a_crash_left_found_again_counts_the_second_stop_not_its_own_time_again(make_scene, turned,
                                                                                         brakes):
    """A record a crash left that outlived the next start (a command-line run held the file lock
    then), then a second stop with no mark (the power lost): the second crash counts with the loop's
    last turn before it, never with the record's own write time again, which compared it with itself
    however far apart the two stops were. Three days later: no brake; within 24 hours: a brake."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, started=False)
    scene.store.record_line_write(JOB, PHONE_WRITE, device=phone_name(0), in_flight=True, now=scene.wall())
    lock = FileLock(lineapply.lock_path(scene.store.path))
    lock.acquire()
    try:
        loop(scene, 1)  # the first start: the crash counted, the record left (the lock)
        assert not scene.job.halted and scene.store.line_job().in_flight is not None
        ris.clock.now += turned
        scene.store.line_heartbeat(now=scene.wall())  # the loop's last turn, then the power is lost: nothing marks
        restarted(scene)
        loop(scene, 1)
    finally:
        lock.release()
    assert scene.job.halted is brakes and (scene.store.line_job().reason == CRASHED_TWICE) is brakes


def test_a_wall_clock_stepped_back_since_a_cut_write_never_stretches_its_risport_wait(make_scene):
    fake, ris = subscribers(2, how={0: "never"})
    scene = make_scene(fake, ris)
    cut_during(scene)
    scene.job.wall = lambda: scene.wall() - 2 * HOUR  # the wall clock stepped back 2 hours since the write
    began, polled = scene.clock(), len(ris.times(phone_name(0)))
    drive(scene, scene.job.note_restart, scene.job.turn)
    braked(scene, settle_reason(phone_name(0), "done, but not registered again within 3 minutes of the write"))
    polls = ris.times(phone_name(0))[polled:]
    assert polls and polls[-1] <= began + lineapply.RIS_WAIT_SECONDS
    assert scene.clock() - began <= lineapply.RIS_WAIT_SECONDS + lineapply.RIS_POLL_SECONDS  # not 2 hours and 3 min


def test_a_risport_slot_after_the_3_minutes_ends_the_wait_of_a_cut_write(make_scene):
    """The wait after a restart lasts RIS_WAIT_SECONDS from the write at most, its budget slots
    included: the job's budget (here 2 queries a minute, one slot held until 130 s from now by
    another query) gives its next slot only after them, so no poll is made then, and the phone is
    not confirmed back: the job brakes."""
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cut_during(scene)
    scene.job.budget = lineapply.RisBudget(2, clock=scene.clock, pause=scene.clock.sleep)
    scene.job.budget.sent.append(scene.clock() + 130)
    polled = len(ris.times(phone_name(0)))
    drive(scene, scene.job.note_restart, scene.job.turn)
    polls = ris.times(phone_name(0))[polled:]
    assert polls and all(t <= ris.restarted[phone_name(0)] + lineapply.RIS_WAIT_SECONDS for t in polls)
    braked(scene, settle_reason(phone_name(0), "done, but not registered again within 3 minutes of the write"))


def test_a_clean_shutdown_leaves_no_pass_shown_as_running_or_due_while_the_service_is_down(make_scene):
    """`voice-pdm check` and `directory-sync stop` read the job's state while the service is down: a
    shutdown during a pass, or while the loop waits for the next one, leaves neither shown."""
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    cancelled(scene, lambda cancel: fake.hook("updatePhone", lambda f: cancel()))  # during SEP…00's POST
    state = scene.store.line_job()
    assert (state.running_since, state.next_pass_at, state.in_flight.shutdown) == (None, None, True)
    text, _ = cli.line_job_text(state, scene.wall())
    assert "a pass runs since" not in text
    assert f"{phone_name(0)} since " in text and f"(cut by a shutdown of PDM): {linejob.SETTLED_AT_START}" in text
    restarted(scene)
    sleep = scene.job.sleep

    def arrange(cancel):
        async def idle(seconds):
            if seconds >= INTERVAL:  # the loop waits for its next pass: the service shuts down
                cancel()
                await asyncio.Event().wait()
            await sleep(seconds)
        scene.job.sleep = idle

    cancelled(scene, arrange)  # it settles SEP…00, writes SEP…01, then waits
    state = scene.store.line_job()
    assert [w[3] for w in writes_of(scene)] == [DONE, DONE]
    assert (state.running_since, state.next_pass_at, state.in_flight) == (None, None, None)
    assert "; next" not in cli.line_job_text(state, scene.wall())[0]


# ----- What only a test that removes a check can show (the final review's test gaps) --------------------


def test_should_stop_honours_a_stop_or_a_brake_in_this_process_that_the_database_does_not_hold_yet(make_scene):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    scene.job._deadline = float("inf")
    scene.job.halt()  # the page's Stop, its store still to come (or failed)
    assert scene.store.line_job_started()
    assert asyncio.run(scene.job._should_stop()) is True


def test_a_stop_in_this_process_the_database_does_not_hold_sends_nothing_more(make_scene):
    """The page's Stop halts the job, then stores Stopped: in between (or when that store fails),
    the database still says Started, and the next phone is not written."""
    fake, ris = subscribers(3)
    scene = make_scene(fake, ris)
    on_query(ris, 2, scene.job.halt)  # during SEP…00's RisPort wait
    drive(scene, scene.job.turn)
    assert scene.store.line_job_started() and scene.kinds("updatePhone") == 1
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)]


def test_an_untried_first_phone_written_but_not_seen_back_holds_its_model_and_leaves_it_untried(make_scene):
    fake, ris = subscribers(3, unregistered=(0,))
    scene = make_scene(fake, ris, tried=())
    drive(scene, scene.job.turn)
    assert [w[2] for w in writes_of(scene)] == [phone_name(0)]
    assert [h.kind for h in scene.store.line_holds()] == [store.LINE_HOLD_MODEL]
    assert scene.store.line_tried() == []  # written and checked, never seen back: not tried


# ----- Activate Selected and the run history (System > Directory Sync Jobs as CUCM's Job Scheduler) ----------


def test_a_runs_job_result_status_and_its_counts():
    """Number Of Records Processed: the writes CUCM took; Failed: not done or maybe done; Total: the
    writes attempted, plus the items held, plus the writes left. The status: Braked, Failed, Stopped
    (not the pass's time limit), Incomplete (writes left, or one not done), else Success."""
    done, add = phone_done(SEP1), ItemResult(WriteItem(ADD, number=X), DONE)
    assert linejob.run_result(None) == linejob.SUCCESS and linejob.run_counts(None, 37) == (0, 0, 37)
    ok = report([done, add])
    assert linejob.run_result(ok) == "Success" and linejob.run_counts(ok, 2) == (2, 0, 4)
    faulted = report([done, phone_done(SEP2, FAULT)])
    assert linejob.run_result(faulted) == "Incomplete" and linejob.run_counts(faulted, 0) == (1, 1, 2)
    left = report([done], left=3)
    assert linejob.run_result(left) == "Incomplete" and linejob.run_counts(left, 1) == (1, 0, 5)
    maybe = report([phone_done(SEP1, MAYBE_DONE)], stopped=Stop(MAYBE_DONE, "x"))
    assert linejob.run_result(maybe) == "Stopped" and linejob.run_counts(maybe, 0) == (0, 1, 1)
    assert linejob.run_result(maybe, braked=True) == "Braked"
    not_back = report([phone_done(SEP1, NOT_BACK)], stopped=Stop(NOT_BACK, "x"), left=2)
    assert linejob.run_counts(not_back, 4) == (1, 0, 7)  # CUCM took it: processed
    timed = report([done], stopped=Stop(ASKED, "asked"), left=2)
    assert linejob.run_result(timed, timed_out=True) == "Incomplete" and linejob.run_result(timed) == "Stopped"
    assert linejob.run_result(None, failed=True) == "Failed" and linejob.run_result(None, stopped=True) == "Stopped"


def activate(scene, by=ADMIN):
    """Activate Selected on the page: stored, then the job asked (server.State.run_line_job_now)."""
    def go():
        scene.store.activate_line_job(by, now=scene.wall())
        scene.job.run_now(by)
    return go


def runs_of(scene):
    return [(r.kind, r.result, r.processed, r.failed, r.total, r.who) for r in scene.store.line_runs()]


def test_activate_selected_while_on_hold_runs_exactly_one_pass_with_the_same_limits_and_the_job_stays_on_hold(
        make_scene, monkeypatch):
    """5 phones, a cap of 2: the pass asked writes 2 and never chains; SEP…04, written from the command
    line 10 minutes ago, is held as any pass holds it. Then the job is on hold again: nothing read."""
    monkeypatch.setattr(lineservices, "MAX_WRITES_PER_PASS", 2)
    fake, ris = subscribers(5)
    scene = make_scene(fake, ris, started=False)  # as installed: Stopped by install
    row = scene.store.record_line_write(CLI, PHONE_WRITE, device=phone_name(4), now=scene.wall() - 10 * MINUTE)
    scene.store.settle_line_write(row, DONE)
    found = drive(scene, scene.job.turn, fake.kinds, activate(scene), scene.job.turn, scene.store.line_job,
                  fake.posts.clear, scene.job.turn, fake.kinds)
    assert found[0] is False and found[1] == []  # on hold: nothing read
    assert found[3] is False  # one pass only: it never chains, whatever it left
    assert [w[2] for w in writes_of(scene)][1:] == [phone_name(0), phone_name(1)]
    state = found[4]
    assert (state.state, state.changed_by, state.run_once_at, state.activated_by) == (
        store.LINE_STOPPED, store.LINE_BY_INSTALL, None, ADMIN)
    assert state.last_pass.written == 2 and state.next_pass_at is None
    assert (phone_name(4), SPACED) in [(h.device, h.kind) for h in state.last_pass.items]
    assert found[6] is False and found[7] == []  # on hold again: the next turn reads nothing
    (run,) = scene.store.line_runs()
    assert (run.kind, run.result, run.processed, run.failed, run.who) == ("pass", "Incomplete", 2, 0, ADMIN)
    assert run.total == 2 + state.last_pass.held + 2 and run.run_file.endswith("-job.json")
    assert run.at < run.ended <= scene.wall()  # its end, by the job's clock (its Job End Time)
    assert run.submitted == state.activated_at <= run.at  # submitted when asked (its Submit Date Time)
    assert not scene.job.halted and scene.job.brake_reason is None


def test_activate_selected_lifts_a_stop_of_this_process_for_one_pass_but_never_a_brake(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    stop_from_the_page(scene)()  # Stop Processing: halted here, stored
    found = drive(scene, activate(scene), scene.job.turn, scene.store.line_job)
    assert found[1] is False and scene.kinds("updatePhone") == 2 and not found[2].started
    asyncio.run(scene.job.brake("a reason"))
    scene.job.wake.clear()
    with pytest.raises(ValueError, match="only Start lifts it"):
        scene.job.run_now(ADMIN)
    assert scene.job.halted and not scene.job.wake.is_set()


def test_activate_selected_while_processing_brings_the_next_pass_forward(make_scene, monkeypatch):
    """The job is started: its first pass writes the one phone, then the loop waits its 10 minutes;
    Activate Selected comes, with a phone more to write, and the next pass begins at once. Job.asked
    says so while it runs (the page shows it run Once), and not of the job's own pass."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    sleep, asked = scene.job.sleep, []
    during, began = [], scene.store.line_pass_began
    monkeypatch.setattr(scene.store, "line_pass_began", lambda at: (during.append(scene.job.asked), began(at))[1])

    async def idle(seconds):
        if seconds >= INTERVAL and not asked:
            asked.append(scene.clock())
            fake.phone(phone_name(5), X)
            activate(scene)()
            await asyncio.Event().wait()  # never ends by itself
        await sleep(seconds)

    scene.job.sleep = idle
    seen = loop(scene, 2)
    assert [(s[2], s[3]) for s in seen] == [(False, 1), (False, 1)]
    assert seen[1][0] == seen[0][1] == asked[0]  # at once, not 600 s later
    state = scene.store.line_job()
    assert state.started and state.run_once_at is None and state.last_user == (WALL + asked[0], ADMIN)
    assert [(r[0], r[1], r[2], r[5]) for r in runs_of(scene)] == [("pass", "Success", 1, ADMIN),
                                                                  ("pass", "Success", 1, None)]
    assert during == [False, True] and not scene.job.asked
    # Submitted: the pass asked when it was asked; the job's own pass when it was scheduled, at the Start.
    assert [r.submitted for r in scene.store.line_runs()] == [WALL + asked[0], state.started_at]


def test_a_stop_from_the_command_line_ends_a_pass_asked_while_on_hold_before_its_next_phone(make_scene):
    fake, ris = subscribers(3)
    scene = make_scene(fake, ris, started=False)
    on_query(ris, 2, lambda: scene.store.stop_line_job("command line (root)", now=scene.wall()))  # SEP…00's wait
    drive(scene, activate(scene), scene.job.turn)
    assert writes_of(scene) == [(JOB, PHONE_WRITE, phone_name(0), DONE)] and scene.kinds("updatePhone") == 1
    state = scene.store.line_job()
    assert (state.changed_by, state.run_once_at, state.last_user[1]) == ("command line (root)", None,
                                                                         "command line (root)")
    assert runs_of(scene)[0][:3] == ("pass", "Stopped", 1)


def test_a_pass_asked_while_on_hold_that_a_command_line_run_keeps_out_is_not_run_later(make_scene):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, started=False)
    lock = FileLock(lineapply.lock_path(scene.store.path))
    found = drive(scene, activate(scene), lock.acquire, scene.job.turn, lock.release, scene.job.turn, fake.kinds)
    assert found[2] is False and found[5] == []  # skipped, then never run later
    state = scene.store.line_job()
    assert state.run_once_at is None and state.error == ("the pass asked by Activate Selected was not run: a "
                                                         "command-line run is writing")
    assert scene.store.line_runs() == []  # not run: no row


def test_a_pass_asked_whose_end_cannot_be_stored_never_runs_twice(make_scene, monkeypatch):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, started=False)
    real = scene.store.end_line_once
    monkeypatch.setattr(scene.store, "end_line_once", failing)
    drive(scene, activate(scene), scene.job.turn, scene.job.turn)
    assert scene.store.line_job().run_once_at is not None  # still in the database...
    assert scene.kinds("updatePhone") == 1 and len(scene.store.line_runs()) == 1  # ...but one pass only
    monkeypatch.setattr(scene.store, "end_line_once", real)
    assert drive(scene, scene.job.turn) == [False]
    assert scene.store.line_job().run_once_at is None and scene.kinds("updatePhone") == 1


def test_every_pass_gets_its_row_in_the_run_history_braked_failed_or_with_nothing_to_do(make_scene):
    fake, ris = subscribers(3)
    ris.phone(phone_name(0), "never")
    scene = make_scene(fake, ris)
    drive(scene, scene.job.turn)
    braked(scene, NOT_BACK_REASON)
    (run,) = scene.store.line_runs()
    held = scene.store.line_job().last_pass.held
    assert (run.kind, run.result, run.processed, run.failed, run.total, run.who) == (
        "pass", "Braked", 1, 0, 1 + held + 2, None)
    assert run.at == scene.store.line_job().last_pass.at and run.run_file.endswith("-job.json")
    scene.start()
    fake.inject("carriers", "fault", text=f"Item not valid: '{NAME}' was not found")
    drive(scene, scene.job.turn)
    assert runs_of(scene)[0] == ("pass", "Failed", 0, 0, 0, None) and scene.store.line_runs()[0].run_file is None
    scene.start()
    drive(scene, scene.at(scene.clock() + 2 * HOUR), scene.job.turn)  # the spacing over: the others written
    assert runs_of(scene)[0][:4] == ("pass", "Success", 2, 0)
    assert NAME not in json.dumps([r.__dict__ for r in scene.store.line_runs()], ensure_ascii=False)


def test_a_write_cut_by_a_restart_settled_as_pdm_starts_gets_its_row(make_scene):
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)
    record = cut_during(scene)
    scene.store.stop_line_job(ADMIN, now=scene.wall())
    loop(scene, 1)
    (run,) = scene.store.line_runs()  # the pass the shutdown cut has none; the stopped job's turn neither
    assert (run.kind, run.result, run.processed, run.failed, run.total) == ("settle", "Success", 1, 0, 1)
    assert run.run_file == record.run_file.replace("\\", "/").rsplit("/", 1)[-1]
    assert run.submitted == scene.job.service_started <= run.at  # submitted when PDM started


def test_a_pass_asked_on_hold_after_a_long_downtime_runs_but_a_clock_step_once_running_brakes(make_scene):
    """PDM was down 3 days with the job on hold: the heartbeat in the database is that old, and
    service start does not check it for a job on hold. A pass asked before this process stored one
    (the loop's first turn waits for the inventory) runs: a downtime is no clock step, and a brake
    there could only be lifted by Start Processing, which the admin who keeps the job on hold does
    not want. Once this process stored a heartbeat, a wall clock stepped forward more than 24 hours
    brakes a pass asked, as it brakes a pass of a started job, before anything is read."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, started=False)
    scene.store.line_heartbeat(now=scene.wall() - 3 * DAY)
    drive(scene, activate(scene), scene.job.turn)
    assert scene.kinds("updatePhone") == 1 and scene.job.brake_reason is None
    assert runs_of(scene)[0][:3] == ("pass", "Success", 1) and not scene.store.line_job().started
    heartbeat = scene.store.line_job().heartbeat  # this pass's
    fake.phone(phone_name(5), X)  # one phone more to write
    scene.job.wall = lambda: WALL + 2 * DAY + scene.clock()  # the wall clock steps (NTP)
    sent = len(fake.posts)
    drive(scene, activate(scene), scene.job.turn)
    braked(scene, clock_reason(heartbeat))
    assert fake.posts[sent:] == [] and scene.kinds("updatePhone") == 1  # nothing read or sent


# ----- The interval between passes (phones.line_sync_minutes), and each pass's Submit Date Time -----


def test_the_interval_is_the_running_setting_and_sets_none_of_the_safety_spacings(make_scene):
    """Job.interval is phones.line_sync_minutes of the config the job was given (the running one: a value
    saved and not applied yet is not used), 10 minutes by default; the safety spacings are constants,
    the same whatever it is."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, started=False)
    assert scene.job.interval == INTERVAL == 10 * MINUTE
    for minutes in (1, 7, 60):
        cfg = replace(scene.job.cfg, phones=replace(scene.job.cfg.phones, line_sync_minutes=minutes))
        job = Job(axl=fake.client, ris=ris, store=scene.store, cfg=cfg, clock=ris.clock, wall=scene.wall,
                  sleep=ris.clock.sleep)
        assert job.interval == interval_seconds(cfg) == minutes * MINUTE
    scene.store.set_settings({"phones.line_sync_minutes": 1})  # saved on System > Phone Settings, not applied
    assert scene.job.interval == 10 * MINUTE
    assert (SIGHTING_SECONDS, WRITE_SPACING_SECONDS, PASS_MAX_SECONDS, HEARTBEAT_MAX_SECONDS) == (
        10 * MINUTE, HOUR, 15 * MINUTE, DAY)


@pytest.mark.parametrize("minutes", [1, 3, 60])
def test_the_next_pass_comes_the_interval_set_after_one_ends(make_scene, minutes):
    """The user's report: the passes came every 10 minutes whatever was set. Now the loop
    waits phones.line_sync_minutes from the end of one pass to the start of the next, and stores that
    time (next_pass_at) for the page and `voice-pdm check`."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris, phones={"line_sync_minutes": minutes})
    seen = loop(scene, 3)
    assert [(s[2], s[3]) for s in seen] == [(False, 1), (False, 0), (False, 0)]
    assert [seen[i][0] - seen[i - 1][1] for i in (1, 2)] == [minutes * MINUTE] * 2
    assert [s[5].next_pass_at for s in seen[1:]] == [WALL + seen[i][1] + minutes * MINUTE for i in (0, 1)]
    assert not scene.job.halted and scene.job.brake_reason is None


def test_with_a_one_minute_interval_a_removal_still_waits_for_3_sightings_10_minutes_apart(make_scene):
    """Passes every minute: each plans SEP…01's unsubscription, but a sighting counts only 10 minutes
    after the last counted (SIGHTING_SECONDS, not the interval): it is written at the pass 20 minutes
    after the first that saw it, the 21st, never at the 3rd."""
    fake = profiles_and_a_lost_line(0)
    scene = make_scene(fake, phones={"line_sync_minutes": 1})
    waits = []

    def waiting(i):
        items = scene.store.line_job().last_pass.items
        waits.append([h.reason for h in items if h.kind == REMOVAL_WAITING])

    seen = loop(scene, 21, after=waiting)
    assert [s[0] for s in seen] == [1000 + i * MINUTE for i in range(21)]  # a pass each minute
    assert [s[3] for s in seen] == [0] * 20 + [1]  # SEP…01 written at the 21st pass only
    unsubscribe = f"unsubscribe from {Y} (service {U6[:8]})"
    assert waits[:20] == [[f"{unsubscribe}: seen in {1 if i < 10 else 2} of 3 passes"] for i in range(20)]
    assert waits[20] == [] and [r["service"] for r in fake.rows_of(SEP1)] == [U5]
    assert seen[20][0] - seen[0][0] == 2 * SIGHTING_SECONDS


def test_with_a_one_hour_interval_each_pass_counts_a_sighting(make_scene):
    """Passes an hour apart: each sighting is more than 10 minutes after the one before, so the
    removal is written at its 3rd pass, two intervals after the first that saw it."""
    fake = profiles_and_a_lost_line(0)
    scene = make_scene(fake, phones={"line_sync_minutes": 60})
    seen = loop(scene, 3)
    assert [s[0] for s in seen] == [1000, 1000 + HOUR, 1000 + 2 * HOUR] and [s[3] for s in seen] == [0, 0, 1]
    assert [r["service"] for r in fake.rows_of(SEP1)] == [U5]


def test_with_a_five_minute_interval_a_phone_is_still_written_once_an_hour_at_most(make_scene):
    """Self Care renames SEP…00's copy after each pass: every pass wants it rewritten. With passes 5
    minutes apart, it is written again only at the first pass 60 minutes after its last write
    (WRITE_SPACING_SECONDS), held as written less than 60 minutes ago in between; then the per-phone
    limit (2 in 24 hours) leaves it alone."""
    fake = renamed_by_self_care()
    scene = make_scene(fake, phones={"line_sync_minutes": 5})
    undo = self_care(fake)
    spaced = []

    def after(i):
        spaced.append(any(h.kind == SPACED for h in scene.store.line_job().last_pass.items))
        undo()

    seen = loop(scene, 15, after=after)
    assert all(seen[i][0] == seen[i - 1][1] + 5 * MINUTE for i in range(1, 15))
    first, second = [w.at - WALL for w in scene.store.line_writes(0)]
    again = next(i for i, s in enumerate(seen) if s[0] >= first + HOUR)
    assert [i for i, s in enumerate(seen) if s[3]] == [0, again] and second - first >= HOUR
    assert seen[again - 1][0] < first + HOUR and spaced[1:again] == [True] * (again - 1)
    assert [h.kind for h in scene.store.line_holds()] == [store.LINE_HOLD_LIMIT]  # then left alone


def test_each_pass_is_submitted_when_it_was_scheduled_the_end_of_the_pass_before_or_the_start(make_scene):
    """A pass of the job by itself keeps when it was scheduled (its Submit Date Time, as CUCM's): the
    first after Start Processing, the Start; each next one, the end of the pass before; its launch
    (its Scheduled Date Time) comes the interval later. The time is the same the page shows for the
    job not executed yet (queued_at)."""
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    pending = []
    seen = loop(scene, 3, after=lambda i: pending.append(queued_at(scene.store.line_job().started_at,
                                                                    scene.store.line_runs())))
    third, second, first = scene.store.line_runs()
    started = scene.store.line_job().started_at
    assert started == WALL + 1000 and first.submitted == started and first.at == WALL + seen[0][0]
    assert (second.submitted, third.submitted) == (first.ended, second.ended)
    assert (second.at - second.submitted, third.at - third.submitted) == (INTERVAL, INTERVAL)
    assert pending == [first.ended, second.ended, third.ended]  # the next one's, after each
    # A Start after those passes: the next pass is submitted at the Start.
    scene.at(seen[2][1] + 30)()
    scene.start()
    assert queued_at(scene.store.line_job().started_at, scene.store.line_runs()) == WALL + seen[2][1] + 30
    drive(scene, scene.job.turn)
    assert scene.store.line_runs()[0].submitted == WALL + seen[2][1] + 30


def test_a_pass_whose_schedule_cannot_be_read_runs_and_is_stored_with_no_submit_time(make_scene, monkeypatch,
                                                                                    caplog):
    fake, ris = subscribers(1)
    scene = make_scene(fake, ris)
    monkeypatch.setattr(scene.store, "line_runs", failing)
    drive(scene, scene.job.turn)
    monkeypatch.undo()
    (run,) = scene.store.line_runs()
    assert (run.kind, run.result, run.processed, run.submitted) == ("pass", "Success", 1, None)
    assert "when the pass was scheduled could not be read" in caplog.text


def test_queued_at_is_the_end_of_the_last_pass_or_the_last_start():
    def run(kind, at, ended=None):
        return store.LineRun(1, kind, at, "Success", 0, 0, 0, ended=ended)

    assert queued_at(None, ()) is None
    assert queued_at(T, ()) == T  # no pass since the Start
    runs = [run("settle", T + 900, T + 950), run("pass", T + 600, T + 660), run("pass", T + 10, T + 20)]  # newest first
    assert queued_at(T, runs) == T + 660  # the end of the last pass: never a settled write's
    assert queued_at(T + 700, runs) == T + 700  # a Start after it
    assert queued_at(T, [run("apply", T + 900, T + 950), run("pass", T + 600)]) == T + 600  # stored before 17: launch


def test_with_a_one_minute_interval_unregistered_phones_are_still_written_3_every_10_minutes_at_most(make_scene):
    """9 phones RisPort does not show registered (a site down), passes a minute apart: the first
    writes 3 and holds the rest; the passes after it hold them all, until the first that begins 10
    minutes at least after the count began (BLIND_WINDOW_SECONDS), which writes 3 more: never 3 of
    them a minute, as the default interval allowed."""
    fake, ris = subscribers(9, unregistered=set(range(9)))
    scene = make_scene(fake, ris, phones={"line_sync_minutes": 1})
    held = []
    seen = loop(scene, 25, after=lambda i: held.append(
        sum(h.kind == UNREGISTERED for h in scene.store.line_job().last_pass.items)))
    assert all(seen[i][0] == seen[i - 1][1] + MINUTE for i in range(1, 25))  # a pass each minute
    writing = [i for i, s in enumerate(seen) if s[3]]
    assert [seen[i][3] for i in writing] == [3, 3, 3]
    for before, after in zip(writing, writing[1:]):
        assert seen[after][0] - seen[before][0] >= BLIND_WINDOW_SECONDS  # 10 minutes at least
        assert seen[after - 1][0] - seen[before][0] < BLIND_WINDOW_SECONDS  # and no later than due
    assert held[writing[0]:writing[1]] == [6] * (writing[1] - writing[0])  # held in between
    assert [w[2] for w in writes_of(scene)] == [phone_name(i) for i in range(9)]
    assert not scene.job.halted and scene.job.brake_reason is None


@pytest.mark.parametrize("minutes, retry", [(60, BRAKE_RETRY_SECONDS), (1, MINUTE)])
def test_a_brake_not_stored_is_tried_again_10_minutes_later_at_most_whatever_the_interval(make_scene, monkeypatch,
                                                                                          minutes, retry):
    """A brake whose store failed is tried again at the next turn: with a one-hour interval, that turn
    comes 10 minutes after (BRAKE_RETRY_SECONDS), as at the default interval, not an hour; with a
    shorter interval, at the interval. Once stored, the turns come at the interval again."""
    fake, ris = subscribers(1)

    def undo(f):  # between the write and the plan at the end of the pass, someone names the copy again
        for r in f.rows_of(phone_name(0)):
            r["subname"] = "Mon nom"

    fake.hook("carriers", undo, call=2)
    scene = make_scene(fake, ris, phones={"line_sync_minutes": minutes})
    real, calls = scene.store.stop_line_job, []

    def once_locked(*args):
        calls.append(args)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    monkeypatch.setattr(scene.store, "stop_line_job", once_locked)
    seen = loop(scene, 3)
    assert seen[1][5].started and len(calls) == 2  # not stored after the first turn; stored at the second
    assert (seen[1][0] - seen[0][1], seen[2][0] - seen[1][1]) == (retry, minutes * MINUTE)
    braked(scene, f"PDM's plan does not converge on {phone_name(0)} {NOT_CONVERGING}")
