"""System > Directory Sync Jobs: the directory sync job's two pages, as CUCM's Bulk Administration > Job
Scheduler (measured on CUCM 15), a mixin of AdminViews.

    GET  /ui/line-services       "Find and List Jobs": the runs as CUCM lists its jobs, the run not
                                 executed yet first (Pending, Processing, Stop Requested; Hold while
                                 processing is stopped), then the last 20 runs, newest first
    GET  /ui/line-services?select=all   the same, every box checked (Select All)
    POST /ui/line-services       action=start: Start Processing (the periodic job enabled, one click,
                                 as CUCM's); action=stop: Stop Processing (disabled at once);
                                 action=activate with selected=<the first row's Job Id>: Activate
                                 Selected (that run, now)
    GET  /ui/line-services/job?id=N   "Directory Sync Jobs" (CUCM's "Job Scheduler"): one run, from its
                                 Job Id: its Job Details and Job Results; the run not executed yet also
                                 shows what it will meet (Held Items, Phones Written in 24 Hours, Last
                                 Error)

A run is a job: each pass of the periodic job, each command-line `directory-sync apply` and `restore`,
each write a restart cut, settled as Cisco PDM starts (store.line_run, the last 20); its Job Id is its
row's id. The run not executed yet gets the id the next row will get (store.next_line_run_id), and
no Last User until it ran. Each job's Submit Date Time is when it was submitted (queued), as CUCM's,
not when it ran (its Scheduled Date Time): see _submitted and run_row.

The periodic job is CUCM's scheduler: Start Processing enables it (its passes come at its interval,
"Directory Sync Interval (Minutes)" on System > Phone Settings, 10 minutes by default; the first at
once), Stop Processing disables it (a phone already written finishes). Activate
Selected, with the first row's box checked, runs that pass now, outside the period: while enabled it
brings the next pass forward; while disabled (Hold) it runs exactly one pass and the job stays
disabled. It goes through the same pass code, limits, holds and brakes, and is refused while a brake
holds (Start Processing lifts it), while a pass runs and while a command-line run writes
(server.State). The runs already executed cannot be activated.

The pages are the kit's (ciscoapps_client). The actions are the buttons of one POST form, with _guard's
and read_form's checks. The server shows Stop Processing while the job is enabled
(or a pass asked while it is disabled has not ended) and Start Processing while it is disabled.
A run cannot be deleted: no Delete Selected, and no Clear All, as on CUCM's page.

The pages name devices, numbers, models, services by their 8-character uuid, counts and times; and
the admins and OS users who acted: never a directory's label, a copy name or a service name (they
can be a person's name), whatever CUCM holds (3.13). The job's reasons are built that way
(cucm/linejob.py); the pages add none of their own from CUCM's texts. A run file's name is shown,
never a link: run files hold names.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ciscoapps_client import lists, texts
from ciscoapps_client.forms import Cell, Fact, Grid, Group
from ciscoapps_client.lists import Column, ListRow
from ciscoapps_client.pages import Button
from starlette.requests import Request
from starlette.responses import Response

from ciscopdm import store as store_mod
from ciscopdm.cucm import linejob
from ciscopdm.cucm.lineapply import WriteItem
from ciscopdm.plural import plural
from ciscopdm.store import LineHold, LineJob, LineRun, LineWrite, Store

if TYPE_CHECKING:
    from ciscoapps_client import Session


log = logging.getLogger(__name__)

PATH = "/line-services"  # Find and List Jobs (the System menu's "Directory Sync Jobs")
JOB_PATH = "/line-services/job"  # a run's page (CUCM's Job Scheduler), ?id=<its Job Id>
TITLE = "Find and List Jobs"  # the list's title bar, as CUCM's
# A run's title bar: the menu item, as CUCM's job page repeats its menu item ("Job Scheduler").
JOB_TITLE = "Directory Sync Jobs"
TOPIC = "line-services"  # of the online help
COLUMNS = tuple(Column(key, word, sort=False) for key, word in (
    ("id", "Job Id"), ("scheduled", "Scheduled Date Time"), ("submitted", "Submit Date Time"), ("description", "Description"),
    ("status", "Status"), ("user", "Last User")))
RESULTS = ("Job Launched Date Time", "Job Result Status", "Number Of Records Processed", "Number Of Records Failed",
           "Total Number Of Records", "Log File Name")
ACTIVATE = Button("Activate Selected", "unlock", action="activate", form="listform")
START = Button("Start Processing", "start", action="start", form="listform")
STOP = Button("Stop Processing", "cancel", action="stop", form="listform")
ACTIONS = ("start", "stop", "activate")
LISTED = 20  # the phones written in 24 hours, by name at most
# The POST's fields: its two tokens, the action, and a box for each row (the run not executed yet, the
# executed ones).
MAX_FIELDS = 3 + 1 + store_mod.LINE_RUNS_KEPT
JOB_ID = re.compile(r"[0-9]{1,12}")  # a Job Id as a form or a link gives it

# The runs as CUCM lists its jobs: their description, their frequency.
DESCRIPTIONS = {
    linejob.PASS: "Directory sync pass",
    linejob.APPLY: "Directory sync: command line apply",
    linejob.RESTORE: "Directory sync: command line restore",
    linejob.SETTLE: "Directory sync: a write cut by a restart, settled",
}
ONCE = "Once"  # a command-line run, a pass asked by Activate Selected, a write settled
# Their status, in CUCM's words (its Find and List Jobs filter): the run not executed yet is Pending,
# Processing, Stop Requested or Hold; an executed one Completed (Success) or InComplete (any other
# result: its page says which and why).
PENDING, PROCESSING, HOLD, STOP_REQUESTED = "Pending", "Processing", "Hold", "Stop Requested"
COMPLETED, INCOMPLETE = "Completed", "InComplete"

# The names a stop is stored by when Cisco PDM makes it (store.start_line_job refuses them): an
# admin's user ID that reads as one of them is refused here, by name.
RESERVED = frozenset(name.casefold() for name in (store_mod.LINE_BY_INSTALL, store_mod.LINE_BY_PDM))

# What the pages say.
STARTED = ("Processing started by {user}: Cisco PDM syncs the line directories to CUCM by itself again, {every}; "
           "the first pass begins now.")
STOPPED = "Processing stopped by {user}: nothing more is written to CUCM until Start Processing."
ACTIVATED = "Job {job} activated by {user}: the next pass begins now."
ACTIVATED_ONCE = ("Job {job} activated by {user}: one pass begins now; then the job stays on hold (Start Processing "
                  "writes {every}).")
ONLY_NEXT = ("Only the job not executed yet can be activated (Job {job}, the first row): the jobs checked have run "
             "already. Nothing was run.")
UNKNOWN_JOB = "Job {job} is not in the list (the job not executed yet and the last 20 runs): nothing to show."
NO_JOB = "No job was chosen: click a Job Id in the list."
JOB_UNREADABLE = "The job cannot be shown: the directory sync job's state cannot be read from the database."
ENDING = "The pass in progress ends after {subject} (a phone already written finishes)."
ENDING_SOON = "The pass in progress ends in a moment."
ALREADY_STARTED = "Processing is already started (by {by}, {when}): nothing was changed."
ALREADY_STOPPED = "Processing is already stopped: nothing was changed."
RESERVED_USER = ("Your user ID {user} is a name Cisco PDM gives itself on this page (“Stopped by {user}”): log in "
                 "with another account to start, stop or activate the job (or stop it on the server: sudo -u "
                 "cisco-pdm cisco-pdm directory-sync stop). Nothing was changed.")
STATE_UNREADABLE = ("The job's state cannot be read from the database ({error}): Start Processing and Activate "
                    "Selected are refused; Stop Processing stops the job in this process.")
NOT_STORED = ("Stopped in this process only: the database still says Started (the Stop could not be stored). Stop "
              "Processing stores it.")
# An executed run that did not end in Success: its page's Status box says its result and why.
RESULT_WHY = "Job {job} ended {result}: {why}{detail}."
WHY = {
    linejob.INCOMPLETE: "it left writes for the next run, or a write it sent was not done (Number Of Records "
                        "Failed)",
    linejob.STOPPED: "it was stopped before its end (Stop Processing, directory-sync stop, a command-line run's "
                     "stop on a surprise, or a read before a write that failed)",
    linejob.BRAKED: "the job stopped itself during this run (a brake)",
    linejob.FAILED: "it ended on an error before any write (its reads, or the database, failed)",
}
IN_JOURNAL = "; its reason is in the journal (journalctl -u cisco-pdm)"


def frequency(minutes: int) -> str:
    """The periodic job's Frequency, from its interval (phones.line_sync_minutes): "Every 10 minutes"."""
    return plural("Every {n} minute", "Every {n} minutes", minutes).format(n=minutes)


def every(minutes: int) -> str:
    """The interval as the Status box's sentences say it: "every 10 minutes"."""
    return plural("every {n} minute", "every {n} minutes", minutes).format(n=minutes)


def _lines(sentences: list[str]) -> Cell:
    """Several lines of one paragraph."""
    return Cell(sentences[0], more=tuple(sentences[1:]))


def _sentence(text: str) -> str:
    """A refusal of server.State (lower case, no full stop) as the Status box says it."""
    text = text.strip()
    if not text:
        return text
    return text[:1].upper() + text[1:] + ("" if text.endswith((".", "!", "?")) else ".")


@dataclass(frozen=True)
class JobRow:
    """A run as CUCM lists a job: an executed one (`run`), or the one not executed yet (None)."""

    id: int
    scheduled: float | None  # Scheduled Date Time: when it was due (an executed run: its launch)
    submitted: float | None  # Submit Date Time: when it was submitted (queued), as CUCM's
    description: str
    status: str  # in CUCM's words
    last_user: str  # empty for the run not executed yet: nobody ran it yet
    frequency: str
    ended: float | None = None  # Job End Time
    run: LineRun | None = None


def run_row(run: LineRun, minutes: int) -> JobRow:
    """An executed run as a job: scheduled when it was launched, submitted when it was submitted
    (queued: a pass of the job by itself when it was scheduled, one asked by Activate Selected when
    it was asked, a command-line run when the command started, a write settled when Cisco PDM
    started; a row stored before migration 18, when it was launched); its Last User the job itself
    (Cisco PDM), the admin who activated it, or the command line's OS user. A pass of the job by
    itself comes at the interval (`minutes`: the running phones.line_sync_minutes)."""
    if run.kind in (linejob.APPLY, linejob.RESTORE):
        who = f"command line ({run.who})" if run.who else "command line"
    else:
        who = run.who or store_mod.LINE_BY_PDM
    rate = frequency(minutes) if run.kind == linejob.PASS and not run.who else ONCE
    submitted = run.submitted if run.submitted is not None else run.at
    return JobRow(run.id, run.at, submitted, DESCRIPTIONS.get(run.kind, run.kind),
                  COMPLETED if run.result == linejob.SUCCESS else INCOMPLETE, who, rate, run.ended, run)


# ----- What the pages read of the job ----------------------------------------------------------------


@dataclass(frozen=True)
class LineView:
    """The job as the pages show it: its state, line_hold's rows, the write log of the last 24 hours
    and the run history, from the database (`problem`: why they could not be read), and the job in
    this process."""

    state: LineJob | None
    holds: tuple[LineHold, ...]
    writes: tuple[LineWrite, ...]
    runs: tuple[LineRun, ...]  # newest first
    next_id: int  # the Job Id of the run not executed yet (0: not read)
    problem: str | None
    halted: bool  # stopped in this process (a Stop, a brake), whatever the database says
    running: bool  # a pass runs in this process (or a write a restart cut is settled)
    settling: bool  # that: a write a restart cut, settled as Cisco PDM starts
    writing: str | None  # the write in flight: "the pass in progress ends after SEP…"
    asked: bool = False  # the pass to come, or the one running, was asked by Activate Selected (Job.asked)
    service_started: float | None = None  # when Cisco PDM started (Job.service_started)

    @property
    def stored_started(self) -> bool:
        return self.state is not None and self.state.started

    @property
    def started(self) -> bool:
        """Enabled, as the pages show it: Started in the database, and not stopped in this process."""
        return self.stored_started and not self.halted

    @property
    def once(self) -> bool:
        """A pass asked by Activate Selected while the job is disabled, not ended yet."""
        return self.state is not None and not self.state.started and self.state.run_once_at is not None \
            and not self.halted

    @property
    def processing(self) -> bool:
        """Whether the toolbar offers Stop Processing (else Start Processing): while the database says
        Started (also when this process stopped the job and could not store it: Stop stores it), while
        a pass asked by Activate Selected has not ended, and when the state cannot be read (Stop stops
        the job in this process at least)."""
        return self.state is None or self.stored_started or self.once

    @property
    def stopping(self) -> bool:
        """A pass runs, and a Stop came: it ends after the write in flight."""
        if not self.running or self.settling:
            return False
        return self.halted or (self.state is not None and not self.state.started and self.state.run_once_at is None)

    @property
    def status(self) -> str:
        """The job's status, in CUCM's words: Processing during a pass, Stop Requested while one ends
        after a Stop, Pending while enabled (or a pass asked) and waiting, Hold while disabled."""
        if self.running:
            return STOP_REQUESTED if self.stopping else PROCESSING
        if self.state is None:
            return ""
        return PENDING if self.started or self.once else HOLD


def _read_view(store: Store, now: float) -> tuple[LineJob, tuple[LineHold, ...], tuple[LineWrite, ...],
                                                  tuple[LineRun, ...], int]:
    runs = tuple(store.line_runs())
    # Read after the runs: above each of their ids, even when a run ended meanwhile.
    next_id = max([store.next_line_run_id(), *(run.id + 1 for run in runs)])
    return (store.line_job(), tuple(store.line_holds()), tuple(store.line_writes(now - linejob.DAY_SECONDS)), runs,
            next_id)


# ----- The pages -----------------------------------------------------------------------------------


class LineServicesPages:
    """System > Directory Sync Jobs: Find and List Jobs, and a run's page (a mixin of AdminViews)."""

    _line_lock: asyncio.Lock | None = None  # one action at a time (a double submit, two admins)

    # ----- times, as the pages write them (the pages' time zone) -----

    def _local_time(self, at: float) -> datetime:
        zone = self._zone()
        return datetime.fromtimestamp(at, zone or UTC).astimezone(zone)

    def _clock(self, at: float) -> str:
        """"10:04", with the date in front when it is not today's (the Status box)."""
        local = self._local_time(at)
        text = local.strftime("%H:%M")
        if local.date() != self._local_time(time.time()).date():
            text = f"{local:%Y-%m-%d} {text}"
        return text

    def _moment(self, at: float) -> str:
        """"2026-11-30 10:04 CET", as the pages write a stored time."""
        return self.when(datetime.fromtimestamp(at, UTC).isoformat())

    def _long_time(self, at: float | None) -> str:
        """CUCM's Find and List Jobs and Server Date and Time, in CUCM's measured order and 24-hour
        time ("30 novembre 2026 17:16:43 CET"), the month in English: "30 November 2026 17:16:43
        CET"."""
        if at is None:
            return ""
        local, zone = self._local_time(at), self._moment(at).rpartition(" ")[2]
        return f"{local.day} {texts.MONTHS[local.month - 1]} {local.year} {local:%H:%M:%S} {zone}"

    def _short_time(self, at: float | None) -> str:
        """The Job Scheduler page's times, as CUCM's (measured): "11/30/2026 17:16:43"."""
        return "" if at is None else f"{self._local_time(at):%m/%d/%Y %H:%M:%S}"

    # ----- the job's state -----

    async def _line_view(self) -> LineView:
        """The job's state, line_hold's rows, the write log and the run history, read in a worker
        thread; the state read also refreshes the brake's warning of every admin page
        (State.line_state)."""
        job = self.state.line_job
        halted, running = bool(job and job.halted), bool(job and job.running)
        settling, writing = bool(job and job.settling), job.writing if job else None
        asked = bool(job and job.asked)
        began = job.service_started if job is not None else self.state.started_at
        try:
            state, holds, writes, runs, next_id = await asyncio.to_thread(_read_view, self.state.store, time.time())
        except Exception as exc:
            log.warning("line services: the job's state could not be read for the page (%s)", type(exc).__name__)
            return LineView(None, (), (), (), 0, linejob.error_words(exc), halted, running, settling, writing, asked,
                            began)
        self.state.line_state = state
        return LineView(state, holds, writes, runs, next_id, None, halted, running, settling, writing, asked, began)

    def _minutes(self) -> int:
        """The job's interval in minutes, as the running service has it (phones.line_sync_minutes: a
        value saved and not applied yet is not used)."""
        return self.state.cfg.phones.line_sync_minutes

    def _brake_line(self, job: linejob.Job) -> str:
        """The brake of the job in this process, as the Status box says it: when and why."""
        return self._brake_text(job.brake_at, job.brake_reason or "")

    def _brake_text(self, at: float | None, reason: str) -> str:
        when = f" at {self._clock(at)}" if at is not None else ""
        return f"Stopped by {store_mod.LINE_BY_PDM}{when}: {reason.rstrip('.')}."

    def _not_runnable(self) -> str | None:
        """Why the job does not run in this service (it is not runnable: linejob.Job.runnable)."""
        if self.state.axl is None or self.state.ris is None:
            return "Cisco PDM has no AXL or RisPort access to CUCM: the job does not run."
        if not self.state.cfg.web.phone_base_url:
            return "web.phone_base_url is not set (System > Phone Settings): the job does not run."
        return None

    def _scheduled(self, view: LineView) -> float | None:
        """When the job's next run is, or the one running began (Scheduled Date Time): none while
        the job is on hold, or when it is not known yet."""
        state = view.state
        if state is None:
            return None
        if view.running:
            return state.running_since
        if view.started:
            return state.next_pass_at
        if view.once:
            return state.run_once_at
        return None

    def _submitted(self, view: LineView) -> float | None:
        """When the run not executed yet was submitted (queued: its Submit Date Time, as CUCM's), as
        its row in the run history will say once it ran: a write a restart cut, being settled, when
        Cisco PDM started; a pass asked by Activate Selected, when it was asked; the job's next pass
        by itself (waiting, running, or ending after a Stop), when it was scheduled: the end of the
        pass before, or the last Start when none ended since (linejob.queued_at). None while the job
        is on hold with no pass asked: nothing is queued."""
        state = view.state
        if state is None:
            return None
        if view.settling:
            return view.service_started
        if view.once:
            return state.run_once_at
        if view.asked and state.activated_at is not None:
            return state.activated_at
        if view.running or view.started:
            return linejob.queued_at(state.started_at, view.runs)
        return None

    def _upcoming_row(self, view: LineView) -> JobRow | None:
        """The run not executed yet, as a job, first in the list: the pass that waits (Pending), runs
        (Processing; Stop Requested once a Stop came) or the write a restart cut being settled; Hold
        while processing is stopped and no pass is asked (Activate Selected runs one). A pass asked by
        Activate Selected, the job started or not, is run Once, as its row in the run history will
        say. Its Last User stays empty until it ran (the user: "the last user for the pending job
        should be empty until it is executed"). None when the job's state cannot be read."""
        state = view.state
        if state is None:
            return None
        asked = view.once or view.asked
        if view.settling:
            description, rate = DESCRIPTIONS[linejob.SETTLE], ONCE
        else:
            description, rate = DESCRIPTIONS[linejob.PASS], ONCE if asked else frequency(self._minutes())
        return JobRow(view.next_id, self._scheduled(view), self._submitted(view), description, view.status, "",
                      rate)

    def _job_rows(self, view: LineView) -> list[JobRow]:
        """Find and List Jobs' rows: the run not executed yet, then the last LINE_RUNS_KEPT, newest first."""
        upcoming = self._upcoming_row(view)
        minutes = self._minutes()
        return [*([upcoming] if upcoming is not None else []), *(run_row(run, minutes) for run in view.runs)]

    # ----- GET -----

    async def line_services_page(self, request: Request) -> Response:
        """Find and List Jobs (GET), and its actions (POST)."""
        if request.method == "POST":
            return await self._line_services_post(request)
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        view = await self._line_view()
        rows = self._job_rows(view)
        listing = lists.listing(request.query_params, session.lists, "jobs", path=PATH, columns=COLUMNS)
        shown = [ListRow([Cell(row.id, to=f"{JOB_PATH}?id={row.id}"), self._long_time(row.scheduled),
                          self._long_time(row.submitted), row.description, row.status, row.last_user], key=str(row.id))
                 for row in listing.show(rows, {})]
        return self.page(
            "ciscoapps/findlist.html", session, title=TITLE, topic=TOPIC, listing=listing, rows=shown, name="Jobs",
            selected=PATH, buttons=[
                Button("Select All", "select", to=listing.select_url(True), do="select-all"), ACTIVATE,
                STOP if view.processing else START],
            messages=[("info", texts.records_found(len(rows))), self._server_time(), *self._status_lines(view)],
            notices=self._other_notices(), empty="The jobs cannot be read from the database.")

    def _server_time(self) -> tuple[str, str]:
        return "info", f"Server Date and Time: {self._long_time(time.time())}"

    def _other_notices(self) -> list[tuple[str, str]]:
        """What every page says while it lasts, without the brake's warning: these two pages tell of it themselves."""
        text = self._cucm_notice()
        return [("warning", text)] if text else []

    async def line_job_page(self, request: Request) -> Response:
        """A run's page (CUCM's Job Scheduler page): one run, from its Job Id in Find and List Jobs
        (?id=N). A Job Id not in the list (or none) goes back to the list, with why."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        asked = request.query_params.get("id", "")
        view = await self._line_view()
        if view.state is None:  # the list's Status box says why
            session.flash.append(("error", JOB_UNREADABLE))
            return self._redirect(PATH)
        row = next((row for row in self._job_rows(view) if JOB_ID.fullmatch(asked) and row.id == int(asked)), None)
        if row is None:
            session.flash.append(("error", UNKNOWN_JOB.format(job=asked) if JOB_ID.fullmatch(asked) else NO_JOB))
            return self._redirect(PATH)
        lines = self._status_lines(view)
        why = self._run_why(view, row.run) if row.run is not None else None
        return self.page(
            "ciscoapps/form.html", session, title=JOB_TITLE, topic=TOPIC, related=[("jobs", "Back To Find/List")],
            messages=[("info", texts.READY), self._server_time(), *lines, *([why] if why else [])],
            notices=self._other_notices(), groups=self._job_groups(view, row))

    def _job_groups(self, view: LineView, row: JobRow) -> list[Group]:
        """One run's page: its Job Details (as CUCM's, without Sequence), and its Job Results: an
        executed run's one row; the run not executed yet none, but what it will meet: Held Items,
        Phones Written in 24 Hours, Last Error. The run file's name, never a link: run files hold names."""
        run = row.run
        details = Group("Job Details", [
            Fact("Job id", str(row.id)),
            Fact("Job Status", row.status),
            Fact("Scheduled Date Time", self._short_time(row.scheduled)),
            Fact("Submit Date Time", self._short_time(row.submitted)),
            Fact("Job Description", row.description),
            Fact("Frequency", row.frequency),
            Fact("Job End Time", self._short_time(row.ended)),
            Fact("Last Modified By", row.last_user),
        ])
        results = Group("Job Results", grid=Grid(RESULTS, [] if run is None else [
            (self._short_time(run.at), run.result, run.processed, run.failed, run.total, run.run_file or "")],
            empty="This job has not run yet."))
        if run is not None:
            return [details, results]
        state = view.state
        assert state is not None  # _upcoming_row gives no row without it
        error = f"{self._moment(state.error_at)}: {state.error}" if state.error and state.error_at is not None else "None."
        return [details, results, Group("Held Items", text=[_lines(self._held(view))]),
                Group("Phones Written in 24 Hours", text=[_lines(self._written(view))]), Group("Last Error", text=[error])]

    def _run_why(self, view: LineView, run: LineRun) -> tuple[str, str] | None:
        """Why an executed run is InComplete: its result and what it means; for a brake, its reason,
        and for a failure, its error, when the job's state still holds them from that run (else the
        journal has them). None for a Success."""
        why = WHY.get(run.result)
        if why is None:
            return None
        detail = ""
        if run.result == linejob.BRAKED:
            detail = self._run_during(run, self._line_brakes(view)) or IN_JOURNAL
        elif run.result == linejob.FAILED:
            state = view.state
            found = self._run_during(run, [] if state is None else [(state.error_at, state.error)])
            detail = found or IN_JOURNAL
        kind = "warning" if run.result in (linejob.BRAKED, linejob.FAILED) else "info"
        return kind, RESULT_WHY.format(job=run.id, result=run.result, why=why, detail=detail)

    def _line_brakes(self, view: LineView) -> list[tuple[float | None, str | None]]:
        """The brakes known now, with their time: the one stored, and this process's."""
        found: list[tuple[float | None, str | None]] = []
        state = view.state
        if state is not None and not state.started and state.changed_by == store_mod.LINE_BY_PDM:
            found.append((state.changed_at, state.reason))
        job = self.state.line_job
        if job is not None and job.brake_reason is not None:
            found.append((job.brake_at, job.brake_reason))
        return found

    @staticmethod
    def _run_during(run: LineRun, found: list[tuple[float | None, str | None]]) -> str:
        """": <text>" of the first text made while the run ran (from its launch to its end, a second
        either side), else ""."""
        if run.ended is None:
            return ""
        for at, words in found:
            if at is not None and words and run.at - 1 <= at <= run.ended + 1:
                return f": {words.rstrip('.')}"
        return ""

    def _held(self, view: LineView) -> list[str]:
        """Held Items: the count line, then up to HELD_ITEMS_MAX items in the job's order (the holds
        until the next Start first), then how many more."""
        state = view.state
        last = state.last_pass if state is not None else None
        items, more = linejob.page_items(view.holds, last)
        lines = [linejob.count_line(view.holds, last.kinds if last is not None else {},
                                    n=self.state.cfg.phones.line_writes_per_day)]
        lines += [f"{linejob.item_line(item)} (since {self._moment(item.at)})" for item in items]
        more_text = linejob.more_line(more)
        if more_text:
            lines.append(more_text)
        return lines

    def _written(self, view: LineView) -> list[str]:
        """Phones Written in 24 Hours: the job's own writes only (a command-line run's and a
        restore's count for the spacing alone), newest first, LISTED at most."""
        phones = linejob.written_phones(view.writes, now=time.time())
        if not phones:
            return ["None."]
        lines = [plural("1 phone", "{n} phones", len(phones)).format(n=len(phones))]
        for phone in phones[:LISTED]:
            times = plural("1 job write", "{n} job writes", phone.writes).format(n=phone.writes)
            lines.append(f"{phone.device}: {times}, the last on {self._moment(phone.last)}")
        if len(phones) > LISTED:
            lines.append(f"and {len(phones) - LISTED} more")
        return lines

    def _status_lines(self, view: LineView) -> list[tuple[str, str]]:
        """What Cisco PDM has to say of the job, after the Status box's first lines (3.19): a brake
        or the installation check's stop, and why; a Stop this process could not store; a pass in
        progress, or ending after a Stop; a pass asked that begins in a moment; the first phone of a
        model waiting for its check; a write a restart cut, not settled yet; a job that does not
        run here."""
        lines: list[tuple[str, str]] = []
        state = view.state
        job = self.state.line_job
        if state is None:
            lines.append(("error", STATE_UNREADABLE.format(error=view.problem)))
            # A brake, this process's or the one last read (State.line_brake): every other page warns
            # of it, and these pages have no such warning (_other_notices), so their Status box says it.
            brake = self.state.line_brake()
            if brake is not None:
                lines.append(("warning", self._brake_text(*brake)))
        elif view.stored_started and view.halted:  # stopped here, and the database could not store it
            if job is not None and job.brake_reason is not None:
                lines.append(("warning", self._brake_line(job) + " In this process only: the database still says "
                                                                 "Started."))
            else:
                lines.append(("warning", NOT_STORED))
        elif not state.started:
            # A brake, or the installation check (a database moved, not run for 24 hours): why.
            if state.reason and state.changed_by in (store_mod.LINE_BY_PDM, store_mod.LINE_BY_INSTALL):
                lines.append(("warning", f"Stopped by {state.changed_by} on {self._moment(state.changed_at)}: "
                                         f"{state.reason.rstrip('.')}."))
            # A brake of this process that the database does not hold (it could not be stored, or a
            # stop with its own reason came first): every other page warns of it (State.line_brake).
            if job is not None and job.brake_reason is not None and not state.braked:
                lines.append(("warning", self._brake_line(job)))
        if view.running:
            if view.settling:
                lines.append(("info", f"A write that a restart of Cisco PDM cut is being settled ({view.writing})."
                              if view.writing else "A write that a restart of Cisco PDM cut is being settled."))
            elif view.stopping:
                lines.append(("info", ENDING.format(subject=view.writing) if view.writing else ENDING_SOON))
            else:
                at = state.running_since if state is not None else None
                lines.append(("info", "A pass is running" + (f" since {self._clock(at)}." if at is not None else ".")))
        elif view.once and state is not None and state.run_once_at is not None:
            lines.append(("info", f"A pass asked by Activate Selected at {self._clock(state.run_once_at)} begins in a "
                                  "moment."))
        for hold in view.holds:
            if hold.kind == store_mod.LINE_HOLD_MODEL:
                lines.append(("warning", linejob.item_line(hold)))
        if state is not None and state.in_flight is not None and not view.running:
            record = state.in_flight
            subject = WriteItem(record.op, number=record.number, device=record.device, service=record.service).subject
            lines.append(("warning", f"A write that a restart of Cisco PDM cut is not settled yet ({subject}, "
                                     f"{self._moment(record.at)}): {linejob.SETTLED_AT_START}."))
        problem = self._not_runnable()
        if problem is not None:
            lines.append(("info", problem))
        return lines

    # ----- POST: Start Processing, Stop Processing, Activate Selected -----

    async def _line_services_post(self, request: Request) -> Response:
        """The actions: every admin, with _guard's checks (HTTPS, a session, the same Origin, still an
        admin) and read_form's (the CSRF token, a single-use form token)."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        form, refused = await self.read_form(request, session, max_fields=MAX_FIELDS, back=PATH)
        if refused is not None:
            return refused
        action = str(form.get("action") or "")
        if action not in ACTIONS:
            return self._redirect(PATH)
        if session.userid.casefold() in RESERVED:
            log.warning("%s: %s of the line services job refused: a name Cisco PDM gives itself", session.userid,
                        action)
            session.flash.append(("error", RESERVED_USER.format(user=session.userid)))
            return self._redirect(PATH)
        # The Job Ids checked (a box's value; anything else counts as none).
        chosen = {int(value) for value in lists.selected(form) if JOB_ID.fullmatch(value)}
        if action == "activate" and not chosen:
            session.flash.append(("error", texts.none_selected("Jobs")))
            return self._redirect(PATH)
        if self._line_lock is None:
            self._line_lock = asyncio.Lock()
        async with self._line_lock:
            if action == "stop":
                await self._line_stop(session)
            elif action == "start":
                await self._line_start(session)
            else:
                await self._line_activate(session, chosen)
        return self._redirect(PATH)

    async def _line_stop(self, session: Session) -> None:
        """Stop Processing (3.19): no confirmation (it writes nothing). The job stops in this process
        at once, then Stopped by the admin is stored (server.State.stop_line_job); a pass asked by
        Activate Selected while the job was on hold ends too."""
        view = await self._line_view()
        if view.state is not None and not view.processing:
            session.flash.append(("info", ALREADY_STOPPED))
            return
        error = await self.state.stop_line_job(session.userid)
        if error is not None:
            session.flash.append(("error", _sentence(error)))
            return
        # The pass in progress, if any: the page's Status box says when it ends (_status_lines), once.
        session.flash.append(("info", STOPPED.format(user=session.userid)))

    async def _line_start(self, session: Session) -> None:
        """Start Processing (3.19): one click, as CUCM's. Started by the admin, with the installation;
        line_hold's rows, the removals' sightings and a brake cleared; the job woken
        (server.State.start_line_job, which gives the refusals of 3.18). Refused while the job is
        started already (a double submit, or another admin's Start meanwhile: a Start deletes
        every line_hold row)."""
        view = await self._line_view()
        if view.state is None:
            session.flash.append(("error", STATE_UNREADABLE.format(error=view.problem)))
            return
        if view.started:
            session.flash.append(("info", ALREADY_STARTED.format(by=view.state.changed_by,
                                                                 when=self._moment(view.state.changed_at))))
            return
        refusal = await self.state.start_line_job(session.userid)
        if refusal is not None:
            log.info("%s: Start Processing of the line services job refused: %s", session.userid, refusal)
            session.flash.append(("error", _sentence(refusal)))
            return
        session.flash.append(("info", STARTED.format(user=session.userid, every=every(self._minutes()))))

    async def _line_activate(self, session: Session, chosen: set[int]) -> None:
        """Activate Selected, with the run not executed yet checked (the first row; executed runs
        checked with it are left as they are): that pass now (server.State.run_line_job_now, which
        gives the refusals: a brake, a pass running, a command-line run writing...). Executed runs
        checked alone: nothing is run (as when the list shown is older than a run that ended since:
        the box checked is an executed run's now)."""
        view = await self._line_view()
        if view.state is None:
            session.flash.append(("error", STATE_UNREADABLE.format(error=view.problem)))
            return
        if view.next_id not in chosen:
            session.flash.append(("info", ONLY_NEXT.format(job=view.next_id)))
            return
        refusal = await self.state.run_line_job_now(session.userid)
        if refusal is not None:
            log.info("%s: Activate Selected of the line services job refused: %s", session.userid, refusal)
            session.flash.append(("error", _sentence(refusal)))
            return
        text = ACTIVATED if view.started else ACTIVATED_ONCE
        session.flash.append(("info", text.format(job=view.next_id, user=session.userid, every=every(self._minutes()))))
