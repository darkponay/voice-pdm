"""The line services job in the service (server.State; the design notes, 3.17 to 3.19): its
check at service start (the installation and the heartbeat), the state loaded, Start and Stop with
their refusals, its loop in State.run and its end with the lifespan, the /health entry and
`line_settings`, and the brake's warning on every admin page. Nothing is sent anywhere: the job's
passes, on a fake CUCM and a fake clock, are tests/test_linejob.py's."""

import asyncio
import dataclasses
import json
import logging
import sqlite3
import threading
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from ciscopdm import store
from ciscopdm.cucm import linejob
from ciscopdm.cucm.lineapply import lock_path
from ciscopdm.cucm.linejob import (
    HEARTBEAT_MAX_SECONDS,
    MOVED,
    START_CLI,
    START_NO_BASE_URL,
    START_NO_CUCM,
    START_PAUSED,
    START_SETUP,
    health_entry,
    install_problem,
    installation,
    line_settings,
    utc_text,
)
from ciscopdm.filelock import FileLock, LockTaken
from ciscopdm.server import create_app
from ciscopdm.store import LINE_BY_INSTALL, LINE_BY_PDM, LineJob, LinePass
from tests.test_admin_login import text
from tests.test_phone import make_state
from tests.test_web import login, web  # noqa: F401 - pytest fixture

ADMIN = "gbernard"  # an admin's user ID: /health never shows it
REASON = "SEP000000000001 not registered again within 3 minutes: check it before any other run"
NAME = "Élodie Cœur"  # a directory's label: a person's name


class Cucm:
    """What the job is given for CUCM here: AXL and RisPort clients it never uses (no pass runs in
    these tests), with the AuthGuard's answer (auth_retry_in: None while CUCM accepts the password)."""

    def __init__(self):
        self.retry_in = None

    def auth_retry_in(self):
        return self.retry_in

    async def aclose(self):
        pass


@pytest.fixture
def state(tmp_path):
    """A service whose job can run: AXL, RisPort and web.phone_base_url (the example's) are set."""
    s = make_state(tmp_path)
    s.axl, s.ris = Cucm(), Cucm()
    yield s
    s.store.close()


def failing(*args, **kw):
    raise sqlite3.OperationalError("database is locked")


def run(coro):
    return asyncio.run(coro)


# ----- The installation and the check at service start (3.18) -----


def test_the_installation_is_a_digest_of_the_machine_id_the_host_name_and_the_databases_path(tmp_path, monkeypatch):
    base = installation(tmp_path / "cisco-pdm.db", machine_id="m1", host="pdm")
    assert len(base) == 16 and int(base, 16) >= 0
    assert installation(tmp_path / "cisco-pdm.db", machine_id="m1", host="pdm") == base
    for other in (installation(tmp_path / "cisco-pdm.db", machine_id="m2", host="pdm"),
                  installation(tmp_path / "cisco-pdm.db", machine_id="m1", host="pdm2"),
                  installation(tmp_path / "copy" / "cisco-pdm.db", machine_id="m1", host="pdm")):
        assert other != base
    machine = tmp_path / "machine-id"
    machine.write_text("m1\n", encoding="ascii")
    monkeypatch.setattr(linejob, "MACHINE_ID", machine)
    monkeypatch.setattr(linejob.socket, "gethostname", lambda: "pdm")
    assert installation(tmp_path / "cisco-pdm.db") == base  # /etc/machine-id, the host name
    monkeypatch.setattr(linejob, "MACHINE_ID", tmp_path / "none")
    assert installation(tmp_path / "cisco-pdm.db") == installation(tmp_path / "cisco-pdm.db", machine_id="")


def job_state(**kw):
    fields = dict(state=store.LINE_STARTED, changed_at=0.0, changed_by=ADMIN, reason=None, started_at=0.0,
                  installation="here", heartbeat=1000.0, next_pass_at=None, running_since=None, in_flight=None,
                  crash_at=None, last_pass=None, error_at=None, error=None)
    return LineJob(**(fields | kw))


def test_a_started_job_comes_up_stopped_when_its_database_moved_or_it_has_not_run_for_24_hours():
    now = 1000.0 + HEARTBEAT_MAX_SECONDS
    assert install_problem(job_state(), installation="here", now=now) is None
    assert install_problem(job_state(), installation="there", now=now) == MOVED
    assert install_problem(job_state(), installation="here", now=now + 1) == f"not run since {utc_text(1000.0)}"
    assert utc_text(1_795_000_000) == "2026-11-18 11:06 UTC"
    assert install_problem(job_state(heartbeat=now + 3600), installation="here", now=now) is None  # clock set back
    assert install_problem(job_state(heartbeat=None), installation="here", now=now) == "not run since its last Start"
    stopped = job_state(state=store.LINE_STOPPED, installation="there", heartbeat=None)
    assert install_problem(stopped, installation="here", now=now) is None  # a Stopped job stays as it is


def test_service_start_stops_a_job_started_on_another_installation(state, caplog):
    state.store.start_line_job(ADMIN, "another installation")
    run(state.load_line_job())
    found = state.store.line_job()
    assert (found.state, found.changed_by, found.reason, found.braked) == (store.LINE_STOPPED, LINE_BY_INSTALL, MOVED,
                                                                            False)
    assert state.line_state == found and state.line_brake() is None  # not a brake: no warning
    assert "line services: stopped by install: database moved" in caplog.text


def test_service_start_stops_a_job_whose_loop_has_not_turned_for_24_hours_and_keeps_a_fresh_one(state):
    old = time.time() - HEARTBEAT_MAX_SECONDS - 60
    state.store.start_line_job(ADMIN, state.line_installation(), now=old)
    run(state.load_line_job())
    found = state.store.line_job()
    assert (found.state, found.changed_by, found.reason) == (store.LINE_STOPPED, LINE_BY_INSTALL,
                                                              f"not run since {utc_text(old)}")
    state.store.start_line_job(ADMIN, state.line_installation(), now=time.time() - HEARTBEAT_MAX_SECONDS + 60)
    run(state.load_line_job())
    assert state.store.line_job().started


def test_service_start_clears_a_pass_the_last_run_did_not_end_and_keeps_the_heartbeat(state):
    at = time.time() - 600
    state.store.start_line_job(ADMIN, state.line_installation(), now=at)
    state.store.line_pass_began(now=at + 10)  # then the process was killed
    run(state.load_line_job())
    found = state.store.line_job()
    assert found.started and (found.running_since, found.next_pass_at, found.heartbeat) == (None, None, at + 10)
    state.store.stop_line_job(ADMIN)
    run(state.load_line_job())
    assert (state.store.line_job().changed_by, state.store.line_job().reason) == (ADMIN, None)  # as it was


def test_a_state_that_cannot_be_checked_at_service_start_brakes_the_job_here(state, monkeypatch):
    monkeypatch.setattr(state.store, "line_job", failing)
    run(state.load_line_job())
    job = state.line_services()
    reason = ("the directory sync job's state could not be checked at service start (OperationalError): see the "
              "journal, then Start")
    assert job.halted and job.brake_reason == reason and state.line_brake() == (job.brake_at, reason)
    monkeypatch.undo()
    assert state.store.line_job().braked and state.store.line_job().reason == reason


# ----- The job in the service -----


def test_the_job_gets_the_running_config_and_the_services_lock_cache_and_reads(state):
    state.store.set_settings({"phones.line_writes_per_day": 5, "phones.line_sync_minutes": 1},
                             by=ADMIN)  # saved, not applied yet
    job = state.line_services()
    assert job is state.line_services() and job.cfg is state.cfg and job.cfg.phones.line_writes_per_day == 2
    assert job.interval == 600 and job.service_started == state.started_at  # its interval; when the service started
    assert job.write_lock is state.cucm_write_lock and job.registrations is state.registrations
    assert job._load_services == state.load_services and job.cucm_paused == state.cucm_paused
    assert (job.axl, job.ris, job.store, job.setup_mode, job.runnable) == (state.axl, state.ris, state.store, False,
                                                                          True)


def test_a_cucm_job_paused_or_stopped_or_a_refused_password_counts_and_stalwarts_never_do(state):
    assert not state.cucm_paused()
    state.jobs["stalwart lab"] = {"paused": True}
    assert not state.cucm_paused()
    for info in ({"paused": True}, {"stopped": True}):
        state.jobs["inventory"] = info
        assert state.cucm_paused()
    state.jobs["inventory"] = {"ok_at": 1.0}
    state.axl.retry_in = 600.0
    assert state.cucm_paused()


def test_the_jobs_loop_runs_in_the_service_and_the_lifespan_cancels_it_before_the_store_closes(state, monkeypatch):
    began, ended = threading.Event(), []

    async def loop(job):
        began.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            ended.append(job.store.line_job().state)  # the store is still open: it can mark a write in flight
            raise

    monkeypatch.setattr(linejob.Job, "run", loop)
    with TestClient(create_app(state)):
        assert began.wait(10)
        assert state.line_state is not None and state.line_state.changed_by == LINE_BY_INSTALL  # checked first
    assert ended == [store.LINE_STOPPED]


def test_the_lifespan_cancels_the_real_loop_which_marks_a_write_left_in_flight_so_it_never_counts_twice(state,
                                                                                                      monkeypatch):
    """The job's own loop (Job.run), not a stand-in: it counts the record a crash left when it
    starts, cannot settle it then (a command-line run holds the file lock), then waits (the job is
    stopped, as installed); the service's shutdown cancels it inside State.run's TaskGroup, and it
    marks the record "shutdown during a write" while the store is still open, so the next start
    does not count it a second time."""
    at = time.time() - 60
    state.store.record_line_write(linejob.JOB, "phone", device="SEP000000000001", in_flight=True, now=at)
    noted, real = threading.Event(), linejob.Job.note_restart

    async def note_restart(job):
        await real(job)
        noted.set()

    monkeypatch.setattr(linejob.Job, "note_restart", note_restart)
    lock = FileLock(lock_path(state.store.path))
    lock.acquire()
    try:
        with TestClient(create_app(state)):
            assert noted.wait(10)
    finally:
        lock.release()
    again = store.Store(state.store.path)  # the lifespan closed the service's store
    try:
        found = again.line_job()
    finally:
        again.close()
    assert (found.crash_at, found.in_flight.shutdown, found.started) == (at, True, False)
    assert state.line_services().brake_reason is None


def test_an_installation_check_that_cannot_be_stored_stops_the_job_in_this_process(state, monkeypatch):
    state.store.start_line_job(ADMIN, "another installation")
    monkeypatch.setattr(state.store, "stop_line_job", failing)
    run(state.load_line_job())
    job = state.line_services()
    assert job.halted and job.brake_reason.startswith("the directory sync job's state could not be checked at "
                                                      "service start (OperationalError)")
    monkeypatch.undo()
    assert state.store.line_job().started  # the database still says so: nothing runs in this process
    assert state.line_brake() == (job.brake_at, job.brake_reason)


def test_in_setup_mode_the_job_is_neither_checked_nor_run(state, monkeypatch):
    state.setup_mode = True
    state.store.start_line_job(ADMIN, "another installation")
    ran = []

    async def loop(job):
        ran.append(job)

    monkeypatch.setattr(linejob.Job, "run", loop)

    async def go():
        task = asyncio.create_task(state.run())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(go())
    assert ran == [] and state.line_job is None and state.store.line_job().started


# ----- Start and Stop (3.11, 3.18, 3.19) -----


def no_base_url(s):
    s.cfg = dataclasses.replace(s.cfg, web=dataclasses.replace(s.cfg.web, phone_base_url=""))


@pytest.mark.parametrize("arrange, refusal", [
    pytest.param(lambda s: setattr(s, "setup_mode", True), START_SETUP, id="setup mode"),
    pytest.param(lambda s: setattr(s, "axl", None), START_NO_CUCM, id="no AXL"),
    pytest.param(lambda s: setattr(s, "ris", None), START_NO_CUCM, id="no RisPort"),
    pytest.param(no_base_url, START_NO_BASE_URL, id="no base URL"),
    pytest.param(lambda s: s.jobs.update(services={"paused": True}), START_PAUSED, id="a CUCM job paused"),
    pytest.param(lambda s: setattr(s.axl, "retry_in", 600.0), START_PAUSED, id="a refused password"),
])
def test_start_is_refused_without_cucm_in_setup_mode_or_while_cucm_refuses_the_password(state, arrange, refusal):
    arrange(state)
    assert state.line_start_refusal() == refusal
    assert run(state.start_line_job(ADMIN)) == refusal
    found = state.store.line_job()
    assert (found.state, found.changed_by) == (store.LINE_STOPPED, LINE_BY_INSTALL)  # as installed
    assert not state.line_services().wake.is_set()


def test_start_is_refused_while_a_pass_is_running_or_ending_after_a_stop(state):
    job = state.line_services()
    job.running, job.writing = True, "SEP000000000001"
    assert run(state.start_line_job(ADMIN)) == ("the pass in progress ends after SEP000000000001: Start again in a "
                                                "moment")
    job.writing = None
    assert run(state.start_line_job(ADMIN)) == "the pass in progress ends in a moment: Start again in a moment"
    job.running = False
    assert run(state.start_line_job(ADMIN)) is None and state.store.line_job().started


def test_start_is_refused_while_a_command_line_run_holds_the_lock_or_the_lock_cannot_be_told_free(state, monkeypatch):
    lock = FileLock(lock_path(state.store.path))
    lock.acquire()
    try:
        assert state.line_start_refusal() == START_CLI and run(state.start_line_job(ADMIN)) == START_CLI
    finally:
        lock.release()
    assert not state.store.line_job().started

    def broken(self):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(FileLock, "acquire", broken)
    assert run(state.start_line_job(ADMIN)) == ("cannot tell whether a command-line run is writing (PermissionError): "
                                                "the job was not started")
    assert not state.store.line_job().started


def test_start_stores_the_state_under_the_lock_then_lifts_the_brake_and_wakes_the_job(state, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ciscopdm")
    job = state.line_services()
    run(job.brake(REASON))
    state.store.add_line_hold(store.LINE_HOLD_FAULT, "its write got a SOAP fault", device="SEP000000000001")
    job.sightings.see([linejob.RemovalKey("a" * 36, "SEP000000000001")], 0.0)
    job.spent = 2
    real, probed = state.store.start_line_job, []

    def start(by, installation_, now=None):  # a command-line run that begins now finds the lock taken
        with pytest.raises(LockTaken):
            FileLock(lock_path(state.store.path)).acquire()
        probed.append(installation_)
        return real(by, installation_, now)

    monkeypatch.setattr(state.store, "start_line_job", start)
    assert run(state.start_line_job(ADMIN)) is None
    found = state.store.line_job()
    assert (found.state, found.changed_by, found.installation, found.reason) == (store.LINE_STARTED, ADMIN,
                                                                                  state.line_installation(), None)
    assert probed == [state.line_installation()] and state.store.line_holds() == []
    assert (job.halted, job.brake_reason, len(job.sightings), job.spent) == (False, None, 0, 0)
    assert job.wake.is_set() and not job.stop.is_set() and state.line_brake() is None
    assert state.line_state == found and "line services: started by gbernard" in caplog.text
    after = FileLock(lock_path(state.store.path))
    after.acquire()  # released once stored
    after.release()


def test_a_start_that_cannot_be_stored_is_refused_and_the_job_stays_stopped(state, monkeypatch, caplog):
    job = state.line_services()
    run(job.brake(REASON))
    monkeypatch.setattr(state.store, "start_line_job", failing)
    assert run(state.start_line_job(ADMIN)) == ("the Start could not be stored (OperationalError): the job was not "
                                                "started")
    assert job.halted and job.brake_reason == REASON and not job.wake.is_set()
    assert "the Start by gbernard could not be stored (OperationalError)" in caplog.text


def test_stop_halts_the_job_here_first_then_stores_it_and_one_not_stored_still_holds_here(state, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ciscopdm")
    run(state.start_line_job(ADMIN))
    job = state.line_services()
    assert run(state.stop_line_job(ADMIN)) is None
    found = state.store.line_job()
    assert (found.state, found.changed_by, found.braked) == (store.LINE_STOPPED, ADMIN, False)
    assert job.halted and job.stop.is_set() and state.line_brake() is None  # an admin's Stop: no warning
    assert "line services: stopped by gbernard" in caplog.text
    run(state.start_line_job(ADMIN))
    monkeypatch.setattr(state.store, "stop_line_job", failing)
    assert run(state.stop_line_job(ADMIN)) == ("the Stop could not be stored (OperationalError): the job is stopped "
                                               "until Cisco PDM restarts")
    assert job.halted and state.store.line_job().started
    assert "the Stop by gbernard could not be stored (OperationalError)" in caplog.text


# ----- /health (3.19) -----


def health(state):
    response = TestClient(create_app(state, run_jobs=False)).get("/health")
    return response, response.json()


def test_health_gives_the_jobs_state_its_last_pass_and_its_next_one_and_never_who_changed_it(state):
    run(state.start_line_job(ADMIN))
    now = time.time()
    state.store.set_line_last_pass(LinePass(at=now - 120, seconds=30.0, written=2, held=1, waiting=3, left=4))
    state.store.line_pass_ended(now + 300)
    response, data = health(state)
    entry = data["line services"]
    assert (entry["state"], entry["braked"], entry["reason"], entry["running"], entry["runs in this service"]) == (
        store.LINE_STARTED, False, None, False, True)
    assert 115 <= entry["last pass (seconds ago)"] <= 180 and 240 <= entry["next pass (in seconds)"] <= 300
    assert entry["last pass"] == {"written": 2, "added": 0, "updated": 0, "removed": 0, "held": 1,
                                  "removals waiting": 3, "not done": 0, "maybe done": 0, "left": 4}
    assert 0 <= entry["changed (seconds ago)"] <= 60
    assert ADMIN not in response.text and data["ready"] is True


def test_health_shows_a_brake_and_its_reason_and_the_job_never_changes_ready(state):
    run(state.start_line_job(ADMIN))
    run(state.line_services().brake(REASON))
    response, data = health(state)
    entry = data["line services"]
    assert (entry["state"], entry["braked"], entry["reason"], entry["next pass (in seconds)"]) == (
        store.LINE_STOPPED, True, REASON, None)
    assert response.status_code == 200 and data["ready"] is True


def test_health_shows_a_brake_that_could_not_be_stored_and_the_installation_checks_reason(state, monkeypatch):
    run(state.start_line_job(ADMIN))
    monkeypatch.setattr(state.store, "stop_line_job", failing)
    run(state.line_services().brake(REASON))
    monkeypatch.undo()
    entry = health(state)[1]["line services"]
    assert (entry["state"], entry["braked"], entry["reason"]) == (store.LINE_STOPPED, True, REASON)
    assert state.store.line_job().started  # the database still says so: this process does not write
    entry = health_entry(job_state(state=store.LINE_STOPPED, changed_by=LINE_BY_INSTALL, reason=MOVED), None, now=0.0)
    assert (entry["braked"], entry["reason"], entry["runs in this service"]) == (False, MOVED, False)
    entry = health_entry(job_state(state=store.LINE_STOPPED, changed_by="command line (root)"), None, now=0.0)
    assert entry["reason"] is None and "root" not in json.dumps(entry)


def test_line_settings_is_a_digest_of_each_setting_the_planner_reads_as_the_service_started_with_them(state):
    cfg, base = state.cfg, line_settings(state.cfg)
    assert len(base) == 12 and health(state)[1]["line_settings"] == base
    web, phones, general = cfg.web, cfg.phones, cfg.general
    for changed in (dataclasses.replace(cfg, web=dataclasses.replace(web, phone_base_url="http://other.example/pdm")),
                    dataclasses.replace(cfg, phones=dataclasses.replace(phones, device_prefixes=("SEP", "ATA"))),
                    dataclasses.replace(cfg, general=dataclasses.replace(general, default_region="BE")),
                    dataclasses.replace(cfg, phones=dataclasses.replace(phones, line_services_excluded=("SEP1",)))):
        assert line_settings(changed) != base
    assert line_settings(dataclasses.replace(cfg, phones=dataclasses.replace(phones, line_writes_per_day=5))) == base
    # The interval paces the job only: what a run writes does not change with it.
    assert line_settings(dataclasses.replace(cfg, phones=dataclasses.replace(phones, line_sync_minutes=1))) == base


# ----- The brake's warning on every admin page (3.18) -----


def warning_line(state, at, reason):
    zone = state.cfg.web.timezone
    tz = ZoneInfo(zone) if zone else None
    when = datetime.fromtimestamp(at, tz or UTC).astimezone(tz).strftime("%H:%M")
    return (f"Directory sync stopped by Cisco PDM at {when}: {reason}. See System > Directory Sync Jobs (Find and List "
            "Jobs), then Start Processing.")


PAGES = ("/ui/n/", "/ui/s/", "/ui/about", "/ui/n/33140000101")


def test_every_admin_page_shows_the_brake_while_it_holds_and_none_after_a_start_or_a_stop(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    state.store.set_label("+33140000101", NAME)
    at = time.time() - 3600
    state.store.stop_line_job(LINE_BY_PDM, REASON, now=at)  # a brake stored before a restart of Cisco PDM
    run(state.reload_line_state())
    for path in PAGES:
        page = text(client.get(path))
        assert warning_line(state, at, REASON) in page, path
        assert page.count("Directory sync stopped by Cisco PDM") == 1
    state.store.start_line_job(ADMIN, "here")
    run(state.reload_line_state())
    assert "Directory sync stopped" not in text(client.get("/ui/n/"))
    for by in (ADMIN, "command line (root)"):  # an admin's Stop, a stop from the command line: no warning
        state.store.stop_line_job(by)
        run(state.reload_line_state())
        assert "Directory sync stopped" not in text(client.get("/ui/n/"))
        state.store.start_line_job(ADMIN, "here")


def test_a_brake_that_could_not_be_stored_shows_its_warning_too(web, monkeypatch):  # noqa: F811
    client, state, *_ = web
    login(client)
    job = state.line_services()
    monkeypatch.setattr(state.store, "stop_line_job", failing)
    run(job.brake(REASON))
    monkeypatch.undo()
    page = text(client.get("/ui/n/"))
    assert warning_line(state, job.brake_at, REASON) in page
    job.resume()
    assert "Directory sync stopped" not in text(client.get("/ui/n/"))
