"""The line services' commands (the design notes, 3.3, 3.9, 3.10, 3.13, 3.14): `directory-sync
plan`, `apply`, `restore` and `stop`, and `check`'s two lines. They run on PhoneAxl (a fake CUCM behind a real
AxlClient on httpx.MockTransport), FakeRis on a FakeClock (nothing really sleeps) and a real Store in
tmp_path; the local service's /health is the test's (never asked for real). Nothing is sent anywhere."""

import asyncio
import dataclasses
import json
import logging
import re
import sqlite3
from contextlib import closing

import pytest
from ciscoapps_client import Settings
from starlette.testclient import TestClient

from ciscopdm import cli, store
from ciscopdm.cucm import lineapply, linejob
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.lineapply import DONE, PHONE_WRITE, lock_path, read_run_file, runs_folder
from ciscopdm.cucm.lineservices import wanted_service
from ciscopdm.cucm.services import load_services
from ciscopdm.filelock import FileLock, is_taken
from ciscopdm.server import create_app
from ciscopdm.store import LINE_BY_PDM, LineHold, LinePass, Store
from tests.conftest import SHARED
from tests.test_cli import FakeContext, make, run
from tests.test_lineapply import (
    D1,
    D2,
    D3,
    MENU,
    TRIED,
    X,
    Y,
    Z,
    FakeClock,
    FakeRis,
    PhoneAxl,
    office,
)
from tests.test_linejob import drive, make_scene, on_query, subscribers  # noqa: F401 - make_scene: a fixture
from tests.test_linejob_service import state  # noqa: F401 - a fixture
from tests.test_lineservices import U5, U6, PlanAxl, line, own_row, own_sub, run_plan
from tests.test_services import U1, U2, URL, device_pkid, service_row

WALL = 1_795_000_000.0  # the wall time of the fake clock's 0
USER = "tester"
ACTOR = f"command line ({USER})"
NAME = "Élodie Cœur"  # a directory's label: a person's name, in service names and copy names
SELF_CARE = "Mon nom"  # a copy name given in Self Care
REASON = "SEP000000000001 not registered again within 3 minutes: check it before any other run"
NOW = WALL + FakeClock().now  # the commands' wall time: the fake clock starts at 1000
DEFAULT = object()


@pytest.fixture(autouse=True)
def os_user(monkeypatch):
    monkeypatch.setenv("SUDO_USER", USER)


@pytest.fixture
def line_loggers():
    """The loggers line_logging sets, put back as they were after the test."""
    saved = [(logging.getLogger(n), logging.getLogger(n).level, list(logging.getLogger(n).handlers))
             for n in cli.LINE_LOGGERS]
    yield
    for logger, level, handlers in saved:
        logger.setLevel(level)
        logger.handlers[:] = handlers


class Scene:
    """A command line on a fake CUCM: its config and database (labels, the models tried), and a new
    Context for each command, as each run of the command line is a new process."""

    def __init__(self, tmp_path, fake, ris=None, *, labels=None, tried=TRIED):
        self.cfg, _ = make(tmp_path)
        self.fake, self.ris = fake, ris or FakeRis(FakeClock())
        fake.on_restart = self.ris.restart
        self.health = DEFAULT
        self.shared = SHARED  # CUCM's settings, as cisco-apps gave them
        with closing(Store(self.cfg.database.path)) as db:
            for number, label in ({X: "Bureau"} if labels is None else labels).items():
                db.set_label(number, label)
            for model, protocol in sorted(tried):
                db.add_line_tried(model, protocol, "SEP000000000999", now=WALL)

    def wall(self):
        return WALL + self.ris.clock()

    def ctx(self):
        self.fake.reconnect()
        ctx = FakeContext(self.cfg, self.cfg.database.path)
        ctx._axl, ctx._ris = self.fake.client, self.ris
        ctx.clock, ctx.pause, ctx.wall = self.ris.clock, self.ris.clock.sleep, self.wall
        if self.health is not DEFAULT:
            ctx.health = self.health
        ctx._shared = self.shared
        return ctx

    def store(self):
        return closing(Store(self.cfg.database.path))

    def apply(self, **kw):
        result = run(cli.cmd_line_services_apply, self.cfg, self.ctx(), **({"number": None, "device": None,
                                                                            "confirm": None} | kw))
        self.fake.check()
        return result

    def plan(self, **kw):
        result = run(cli.cmd_line_services_plan, self.cfg, self.ctx(), **({"number": None, "device": None,
                                                                           "all": False} | kw))
        self.fake.check()
        return result

    def writes(self):
        with self.store() as db:
            return [(w.actor, w.op, w.device or w.number or w.service, w.outcome) for w in db.line_writes(0)]

    def sent(self):
        return [k for k in self.fake.kinds() if k in ("addIpPhoneServices", "updateIpPhoneServices",
                                                      "removeIpPhoneServices", "updatePhone")]


def digest_of(out):
    return re.search(r"--confirm ([0-9a-f]{12})\n", out).group(1)


def confirmed(scene, capsys, **kw):
    """`apply` without --confirm, then with the digest it printed: what the second run printed."""
    assert scene.apply(**kw) == 0
    digest = digest_of(capsys.readouterr().out)
    status = scene.apply(confirm=digest, **kw)
    out, err = capsys.readouterr()
    return status, out, err, digest


# ----- The parser ------------------------------------------------------------------------------


def test_the_parser_takes_plan_apply_and_stop_with_their_scope_and_digest():
    parse = cli._parser().parse_args
    args = parse(["directory-sync", "apply", "--number", X, "--number", Z, "--device", "sep000000000001",
                  "--confirm", "0123456789ab"])
    assert (args.func, args.number, args.device, args.confirm) == (
        cli.cmd_line_services_apply, [X, Z], ["sep000000000001"], "0123456789ab")
    args = parse(["directory-sync", "plan", "--device", D1, "--all"])
    assert (args.func, args.number, args.device, args.all) == (cli.cmd_line_services_plan, None, [D1], True)
    assert parse(["directory-sync", "stop"]).func is cli.cmd_line_services_stop
    with pytest.raises(SystemExit):
        parse(["directory-sync", "stop", "--number", X])  # it only stops
    with pytest.raises(SystemExit):
        parse(["directory-sync", "start"])  # Start is on the page only


# ----- apply: the list, the digest, the writes --------------------------------------------------


def test_apply_without_confirm_lists_every_restart_and_its_digest_and_sends_nothing(tmp_path, capsys):
    scene = Scene(tmp_path, office())
    assert scene.apply() == 0
    out = capsys.readouterr().out
    assert out.startswith("Read only until --confirm: nothing sent.\n")
    assert f"\n{X}  service {U5[:8]}: no change\n" in out and f"\n{Z}  service to add: '{Z}'\n" in out
    assert f"\n{Y}  service {U6[:8]} to remove (no line has the number)\n" in out
    assert f"\nrenaming {X} to 'Bureau' restarts 1 phone\nPhones to write." in out  # SEP…01's Self Care name
    assert ("Phones to write. Each restarts, and the run waits until it is registered again (at most 3 min):\n"
            f"  {D1}  Cisco 8845 SIP     about 10 s down   rename {X} '{SELF_CARE}' -> 'Bureau'; subscribe {Z}; "
            f"unsubscribe {Y} (service {U6[:8]})\n"
            f"  {D2}  Cisco 8845 SIP     about 10 s down   subscribe {Z}\n") in out
    digest = digest_of(out)
    assert (f"4 writes, 2 phones restart, about 1 min (at least 15 s between phones). Digest {digest}\n"
            f"To write them: cisco-pdm directory-sync apply --confirm {digest}\n") in out
    assert scene.sent() == [] and scene.writes() == []  # read only
    assert not runs_folder(scene.cfg.database.path).exists()


def test_plan_and_apply_say_how_many_phones_a_rename_restarts_over_every_run(tmp_path, capsys):
    """3.9: "renaming X restarts N phones", one line per number, its phones counted over the whole
    plan (every run it takes), not only those of the next run; a copy already named as wanted is no
    rename. The name is the label: stdout only."""
    fake = office()
    for device, name in ((D3, "Copie 3"), ("SEP000000000004", "Copie 4"), ("SEP000000000005", "Bureau")):
        fake.phone(device, X).subscribe(U5, device, name=name)
    scene = Scene(tmp_path, fake)
    assert scene.plan() == 0
    out = capsys.readouterr().out
    head = out[:out.index('\nWhat "cisco-pdm directory-sync apply" would write now')]
    assert f"\n               renaming {X} to 'Bureau' restarts 3 phones\n" in head
    assert scene.apply(device=[D3]) == 0  # this run writes SEP…03 alone
    out = capsys.readouterr().out
    assert f"\nrenaming {X} to 'Bureau' restarts 3 phones\nPhones to write." in out
    assert f"  {D3}  " in out and f"  {D1}  " not in out


def test_apply_renames_a_subscribed_service_then_rewrites_its_phones_copy(tmp_path, capsys):
    """A new name for a directory whose service SEP…01 lists: the update first, then the phone's
    write with the new name, under one digest."""
    scene = Scene(tmp_path, office(), labels={X: "Accueil"})
    assert scene.apply() == 0
    out = capsys.readouterr().out
    assert f"\n{X}  service {U5[:8]} to update: name, ASCII name\n" in out
    assert f"\nrenaming {X} to 'Accueil' restarts 1 phone\nPhones to write." in out
    assert f"rename {X} '{SELF_CARE}' -> 'Accueil'" in out
    assert scene.sent() == []  # read only
    assert scene.apply(confirm=digest_of(out)) == 0
    capsys.readouterr()
    sent = scene.sent()
    assert sent[0] == "addIpPhoneServices" and "updatePhone" in sent  # +33140000555's add comes first
    assert sent.index("updateIpPhoneServices") < sent.index("updatePhone")
    assert scene.fake.services[U5]["name"] == "Accueil"
    assert [r["subname"] for r in scene.fake.rows_of(D1) if r["service"] == U5] == ["Accueil"]


def test_apply_with_its_digest_writes_logs_each_post_and_leaves_its_run_file(tmp_path, capsys, caplog):
    caplog.set_level(logging.INFO, logger="ciscopdm")
    scene = Scene(tmp_path, office(), labels={X: "Bureau", Z: NAME})  # the new service and its copies: NAME
    status, out, err, digest = confirmed(scene, capsys)
    assert status == 0 and err == ""
    assert scene.sent() == ["addIpPhoneServices", "updatePhone", "updatePhone", "removeIpPhoneServices"]
    # Each POST's row in the write log, by this command line: the job's 60-minute spacing counts them.
    (z_uuid,) = scene.fake.described(Z)
    assert scene.writes() == [(ACTOR, "add", Z, DONE), (ACTOR, PHONE_WRITE, D1, DONE), (ACTOR, PHONE_WRITE, D2, DONE),
                              (ACTOR, "remove", Y, DONE)]
    with scene.store() as db:
        assert db.line_writes(0)[0].service == z_uuid  # the add's uuid, once CUCM gave it
        limits = linejob.phone_limits([D1], db.line_writes(0), n=2, now=scene.wall(), started_at=None)
    assert [h.device for h in limits.spaced] == [D1] and limits.limited == ()  # spaced, never counted toward N
    # One line per write, then the report; the run file's name, expected at the start, final at the end.
    assert f"Digest {digest} confirmed: 4 writes, 2 phones restart.\n" in out
    expected = re.search(r"Run file \(expected\): (\S+), once its first write is recorded\n", out).group(1)
    assert expected.endswith(f"-{digest}.json")
    assert f"  phone {D1}: done: +1 -1 ~1 for {X}, {Z}, {Y}; restarted, back after 20 s (" in out
    assert f"  add {Z} service {z_uuid[:8]}: done (" in out and f"  remove {Y} service {U6[:8]}: done (" in out
    (path,) = runs_folder(scene.cfg.database.path).iterdir()
    assert str(path) == expected and f"\nRun file: {path}\n" in out
    assert re.search(r"\nRun: services \+1 ~0 -1; 2 phones written; 0 held; 0 not done; 0 maybe done; 0 left; "
                     rf"\d+ s; run file {re.escape(path.name)}\n", out)
    assert out.rstrip().endswith("Left now: nothing to do")
    doc = read_run_file(path)
    assert (doc["actor"], doc["digest"], [w["outcome"] for w in doc["writes"]]) == (ACTOR, digest, [DONE] * 4)
    # The log: one line per write and the summary, as the command line's actor; never a label or a copy name.
    assert f"line services: {ACTOR}: phone {D1}: done: +1 -1 ~1 for {X}, {Z}, {Y}; restarts, back after" in caplog.text
    assert re.search(rf"line services: {re.escape(ACTOR)}: run: services \+1 ~0 -1; 2 phones written; .*; "
                     "0 removals waiting", caplog.text)
    for name in (NAME, "Elodie", SELF_CARE, "Annuaires", "Fournisseurs", "VisualVoiceMail"):
        assert name not in caplog.text
    assert NAME not in err
    # The next run has nothing to write.
    assert scene.apply() == 0 and "Nothing to write.\n" in capsys.readouterr().out


def test_a_digest_that_differs_writes_nothing_and_shows_the_list_now(tmp_path, capsys):
    scene = Scene(tmp_path, office())
    assert scene.apply() == 0
    digest = digest_of(capsys.readouterr().out)
    scene.fake.phone(D3, Z)  # a third phone gets the line since the list was shown
    assert scene.apply(confirm=digest) == 2
    out = capsys.readouterr().out
    assert out.startswith(f"CUCM or Cisco PDM changed since the list was shown (digest {digest}): nothing sent. "
                          "The list now:\n")
    assert f"  {D3}  Cisco 8845 SIP" in out and digest_of(out) != digest
    assert scene.sent() == [] and scene.writes() == []
    assert scene.apply(confirm="not-a-digest") == 2 and "a digest is 12 hex characters" in capsys.readouterr().err


def test_plan_gives_the_digest_apply_takes_for_the_same_scope(tmp_path, capsys):
    scene = Scene(tmp_path, office())
    assert scene.plan(number=[Z.replace("+33", "0")]) == 0  # a number as dialled: made +E.164
    out = capsys.readouterr().out
    assert f'\nWhat "cisco-pdm directory-sync apply --number {Z}" would write now (read only: nothing sent):\n' in out
    digest = digest_of(out)
    assert f"To write them: cisco-pdm directory-sync apply --number {Z} --confirm {digest}\n" in out
    assert f"\n{X}  (directory" not in out  # with --number, only that number's block
    # D1 restarts for +33140000555 only: its other changes wait, and the list says so.
    assert f"\n1 of these phones will restart again for other numbers: {D1}\n" in out
    assert scene.apply(number=[Z]) == 0 and digest_of(capsys.readouterr().out) == digest
    status, out, _, _ = confirmed(scene, capsys, number=[Z])
    assert status == 0 and [w[2] for w in scene.writes()] == [Z, D1, D2]


def test_device_scope_writes_those_phones_with_the_adds_they_need(tmp_path, capsys):
    scene = Scene(tmp_path, office())
    assert scene.apply(device=["sep000000000002", "SEP00000000ABCD"]) == 0
    out = capsys.readouterr().out
    assert f"  {D2}  Cisco 8845 SIP" in out and f"  {D1} " not in out and f"{Z}  service to add" in out
    assert "NOTE: SEP00000000ABCD: nothing to write for it\n" in out
    assert f"--device {D2} --device SEP00000000ABCD --confirm" in out
    status, out, _, _ = confirmed(scene, capsys, device=[D2, "SEP00000000ABCD"])
    assert status == 0 and [w[2] for w in scene.writes()] == [Z, D2]


# ----- apply: what it refuses, before any request -------------------------------------------------


def started(scene):
    with scene.store() as db:
        db.start_line_job("admin", "test install", now=WALL)


def in_flight(scene):
    with scene.store() as db:
        db.record_line_write(linejob.JOB, PHONE_WRITE, device=D1, in_flight=True, now=WALL)


def health(**kw):
    def arrange(scene):
        scene.health = {"ready": True, "line_settings": linejob.line_settings(scene.cfg), cli.HEALTH_STOPPED: [],
                        cli.HEALTH_PAUSED: []} | kw
    return arrange


def no_health(scene):
    scene.health = None


def no_cucm(scene):
    scene.shared = Settings()


@pytest.mark.parametrize("arrange, refusal", [
    (started, "the directory sync job is started: Stop the job on System > Directory Sync Jobs, or with "
              "cisco-pdm directory-sync stop, first: nothing sent"),
    (in_flight, f"the job's write {D1} of {linejob.utc_text(WALL)} is not settled (a restart of Cisco PDM cut it): "
                "Cisco PDM settles it when it starts, whatever the job's state (if it could not then: at its next "
                "start, or the job's first pass once started); a write from here would change what it is compared "
                "with"),
    (no_health, "the local service does not answer /health (is cisco-pdm running?)"),
    (health(**{cli.HEALTH_PAUSED: ["inventory", "services"]}),
     "the service's CUCM jobs are paused or stopped (inventory, services): CUCM refused its account's password"),
    (health(**{cli.HEALTH_STOPPED: ["services"]}), "the service's CUCM jobs are paused or stopped (services)"),
    (health(line_settings="000000000000"), "saved settings not applied yet: Restart Cisco PDM to Apply first: "
                                           "nothing sent"),
    (health(ready=False, line_settings=None), "saved settings not applied yet"),  # an older service: no digest
    (no_cucm, "CUCM is not set up yet: set it on Cisco Apps Administration (System > CUCM Settings); the service then "
              "gives it to these commands: nothing sent"),
])
def test_apply_refuses_to_start_and_reads_nothing_from_cucm(tmp_path, capsys, arrange, refusal):
    scene = Scene(tmp_path, office())
    arrange(scene)
    assert scene.apply() == 2
    out, err = capsys.readouterr()
    assert err.startswith("error: ") and refusal in err and err.rstrip().endswith("nothing sent") and out == ""
    assert scene.fake.posts == []  # not a read either
    assert not is_taken(lock_path(scene.cfg.database.path))  # let go


@pytest.mark.parametrize("changed", [{"line_writes_per_day": 7}, {"line_sync_minutes": 1}])
def test_only_the_per_phone_limit_or_the_interval_saved_and_not_applied_never_refuses_apply(tmp_path, capsys,
                                                                                          changed):
    scene = Scene(tmp_path, office())
    other = dataclasses.replace(scene.cfg, phones=dataclasses.replace(scene.cfg.phones, **changed))
    health(line_settings=linejob.line_settings(other))(scene)  # the service runs with N = 7, or a 1-minute interval
    assert scene.apply() == 0 and "Digest " in capsys.readouterr().out


def test_a_command_line_runs_submit_date_time_is_when_the_command_started(tmp_path, capsys, monkeypatch):
    """System > Directory Sync Jobs' Submit Date Time of a confirmed apply or restore: when the command
    started, not when its writes began (its launch): here its checks took 45 s in between."""
    real = cli.writer_refusal

    async def slow(cfg, ctx):
        ctx.clock.now += 45
        return await real(cfg, ctx)

    monkeypatch.setattr(cli, "writer_refusal", slow)
    scene, _, path = d1_applied(tmp_path, capsys)
    with scene.store() as db:
        (applied,) = db.line_runs()
    assert applied.kind == "apply" and applied.submitted == pytest.approx(applied.at - 45)
    assert applied.at <= applied.ended
    assert restore(scene, run_file=str(path)) == 0
    digest = restore_digest_of(capsys.readouterr().out)
    assert restore(scene, run_file=str(path), confirm=digest) == 0
    with scene.store() as db:
        restored, first = db.line_runs()
    assert restored.kind == "restore" and restored.submitted == pytest.approx(restored.at - 45)
    assert first == applied and restored.submitted > applied.at


def left_out(scene, *devices):
    """The devices left out on System > Phone Settings (phones.line_services_excluded), saved and
    applied: the command line's settings and the running service's (its /health) agree."""
    scene.cfg = dataclasses.replace(scene.cfg, phones=dataclasses.replace(scene.cfg.phones,
                                                                          line_services_excluded=devices))


def test_devices_left_out_saved_and_not_applied_refuse_apply(tmp_path, capsys):
    """A list saved on System > Phone Settings and not applied yet: the job would still write what
    this run leaves out (or the other way round), so apply refuses until the restart."""
    scene = Scene(tmp_path, office())
    running = linejob.line_settings(scene.cfg)  # the service runs with no device left out
    left_out(scene, D2)
    assert linejob.line_settings(scene.cfg) != running
    health(line_settings=running)(scene)
    assert scene.apply() == 2
    assert "saved settings not applied yet: Restart Cisco PDM to Apply first: nothing sent" in capsys.readouterr().err
    assert scene.fake.posts == []


def test_apply_refuses_while_the_lock_is_taken_and_takes_it_before_it_reads_the_jobs_state(tmp_path, capsys,
                                                                                           monkeypatch):
    scene = Scene(tmp_path, office())
    path = lock_path(scene.cfg.database.path)
    with FileLock(path):  # the job's pass, or another command-line run
        assert scene.apply() == 2
    assert ("the directory sync job's pass is writing, or another command-line run is (its lock, "
            "line-services.lock, is taken): try again once it ended: nothing sent") in capsys.readouterr().err
    assert scene.fake.posts == []
    # A lock that cannot be told free refuses it too, with its own text.
    with monkeypatch.context() as m:
        m.setattr(FileLock, "acquire", lambda self: (_ for _ in ()).throw(PermissionError(13, "denied")))
        assert scene.apply() == 2 and "cannot be taken ([Errno 13] denied): nothing sent" in capsys.readouterr().err
    # The lock is held when the job's state is read, and the whole run long.
    real, seen = Store.line_job, []

    def line_job(self):
        seen.append(is_taken(path))
        return real(self)

    monkeypatch.setattr(Store, "line_job", line_job)
    assert scene.apply() == 0 and seen and all(seen)
    assert not is_taken(path)


def test_plan_works_while_a_pass_holds_the_lock_and_warns_when_health_does_not_answer(tmp_path, capsys):
    scene = Scene(tmp_path, office())
    no_health(scene)
    with FileLock(lock_path(scene.cfg.database.path)):
        assert scene.plan() == 0
    out = capsys.readouterr().out
    assert ("WARNING: the local service does not answer /health (is cisco-pdm running?): whether CUCM refuses its "
            "password, and whether the saved settings are applied, is not known\n") in out
    health(line_settings="000000000000")(scene)
    assert scene.plan() == 0 and "WARNING: saved settings not applied yet" in capsys.readouterr().out
    health(**{cli.HEALTH_PAUSED: ["inventory"]})(scene)
    scene.fake.posts.clear()
    assert scene.plan() == 2
    assert "CUCM refused its account's password" in capsys.readouterr().err and scene.fake.posts == []


def test_the_cli_reads_the_services_own_health_as_it_gives_it(state):  # noqa: F811
    data = TestClient(create_app(state, run_jobs=False)).get("/health").json()
    assert cli.health_refusal(state.cfg, data, apply=True) == (None, [])
    state.jobs["inventory"] = {"paused": True}
    data = TestClient(create_app(state, run_jobs=False)).get("/health").json()
    assert "(inventory)" in cli.health_refusal(state.cfg, data, apply=True)[0]


def test_the_local_health_is_reached_on_its_socket_or_its_loopback_address(tmp_path):
    cfg, _ = make(tmp_path)

    def url(**web):
        return cli.health_url(dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, **web)))

    assert url(listen_socket="/run/cisco-pdm/http.sock") == ("http://localhost/health", "/run/cisco-pdm/http.sock")
    assert url(listen_socket="", listen_host="127.0.0.1", listen_port=8085) == ("http://127.0.0.1:8085/health", None)
    assert url(listen_socket="", listen_host="0.0.0.0", listen_port=8085)[0] == "http://127.0.0.1:8085/health"
    assert url(listen_socket="", listen_host="::", listen_port=9000)[0] == "http://[::1]:9000/health"


# ----- apply: what became of the writes, and the exit codes -----------------------------------------


def two_phones():
    """+33140000101's service U5 exists; SEP…01 and SEP…02 have the line and list nothing: two subscriptions."""
    return PhoneAxl().service(own_row(U5, X, "Bureau")).phone(D1, X).phone(D2, X)


def test_a_phone_held_gives_1_and_the_others_are_written(tmp_path, capsys):
    fake = two_phones()
    fake.service(service_row(U1, "Annuaires", MENU)).subscribe(U1, D2, parameters=1)
    scene = Scene(tmp_path, fake)
    status, out, _, _ = confirmed(scene, capsys)
    assert status == 1 and f"Held: {D2}: 1 service parameter row (an update would delete it)\n" in out
    assert [w[2] for w in scene.writes()] == [D1]


def test_a_device_left_out_is_held_in_plan_and_apply_and_never_written(tmp_path, capsys):
    """phones.line_services_excluded: SEP…02's subscription is held in plan's list and in apply's,
    which writes SEP…01 only (exit 1: something held); a run limited to SEP…02 writes nothing."""
    scene = Scene(tmp_path, two_phones())
    left_out(scene, D2.lower())
    assert scene.plan() == 0
    out = capsys.readouterr().out
    assert f"Held: {D2}: left out on System > Phone Settings\n" in out
    assert "1 write, 1 phone restarts" in out
    status, out, _, _ = confirmed(scene, capsys)
    assert status == 1 and f"Held: {D2}: left out on System > Phone Settings\n" in out
    assert [w[2] for w in scene.writes()] == [D1] and scene.sent() == ["updatePhone"]
    assert [r["service"] for r in scene.fake.rows_of(D2)] == []
    scene.fake.posts.clear()
    assert scene.apply(device=[D2]) == 0
    out = capsys.readouterr().out
    assert f"Held: {D2}: left out on System > Phone Settings\n" in out and "Nothing to write in this scope." in out
    assert scene.sent() == []


def test_a_soap_fault_gives_1_with_its_whole_text_on_stdout_and_its_first_words_only_in_the_log(tmp_path, capsys,
                                                                                               caplog):
    caplog.set_level(logging.INFO, logger="ciscopdm")
    fake = two_phones().inject("updatePhone", "fault", target=D2, text=f"Could not update '{NAME}' now")
    scene = Scene(tmp_path, fake)
    status, out, _, _ = confirmed(scene, capsys)
    assert status == 1 and scene.writes() == [(ACTOR, PHONE_WRITE, D1, DONE), (ACTOR, PHONE_WRITE, D2, "fault")]
    assert f"  phone {D2}: fault: refused by CUCM: Could not update (" in out
    assert f"      SOAP fault soapenv:Server: Could not update '{NAME}' now\n" in out
    assert "refused by CUCM: Could not update" in caplog.text and NAME not in caplog.text


def test_a_phone_not_back_stops_the_run_with_2_and_its_lists_are_printed(tmp_path, capsys):
    ris = FakeRis(FakeClock()).phone(D1, "never")
    scene = Scene(tmp_path, two_phones(), ris)
    status, out, _, _ = confirmed(scene, capsys)
    assert status == 2 and scene.sent() == ["updatePhone"]  # nothing more after it
    assert f"Stopped: {D1} not registered again within 3 minutes: check it before any other run\n" in out
    assert "      before:\n" in out and "      sent:\n" in out and "      after:\n" in out
    assert f"        {U5[:8]} 'Bureau' {URL}/phone/dir?d=33140000101&name=#DEVICENAME# button 0 ascii 'Bureau'" in out


@pytest.mark.parametrize("status, note", [("401", True), ("403", False)])
def test_a_refusal_stops_the_run_and_only_a_refused_password_says_to_wait_35_minutes(tmp_path, capsys, status, note):
    scene = Scene(tmp_path, two_phones().inject("updatePhone", status))
    code, out, err, _ = confirmed(scene, capsys)
    assert code == 2 and scene.sent() == ["updatePhone"]
    assert ("do not run any cisco-pdm command that contacts CUCM for the next 35 minutes" in err) is note
    assert "Left now" not in out  # no read after a refusal


def test_an_error_not_foreseen_stops_with_2_and_keeps_what_the_run_did(tmp_path, capsys, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="ciscopdm")

    async def boom(self, selection):
        raise RuntimeError(f"boom {NAME!r} in the removals")

    monkeypatch.setattr(lineapply.Run, "apply_removals", boom)
    scene = Scene(tmp_path, office(), labels={X: "Bureau", Z: NAME})
    status, out, _, _ = confirmed(scene, capsys)
    assert status == 2 and [w[2] for w in scene.writes()] == [Z, D1, D2]  # the removal never came
    assert f"The run stopped on an error not foreseen: RuntimeError: boom '{NAME}' in the removals\n" in out
    assert re.search(r"\nRun: services \+1 ~0 -0; 2 phones written; .*; stopped \(bug\); run file ", out)
    assert "Stopped: an error not foreseen (RuntimeError: boom)\n" in out
    assert "the run stopped on an error not foreseen (RuntimeError: boom): see its run file" in caplog.text
    assert NAME not in caplog.text


def locked(*args, **kw):
    raise sqlite3.OperationalError("database is locked")


def test_a_write_log_row_that_cannot_be_stored_sends_nothing_and_gives_2(tmp_path, capsys, monkeypatch):
    scene = Scene(tmp_path, two_phones())
    assert scene.apply() == 0
    digest = digest_of(capsys.readouterr().out)
    monkeypatch.setattr(Store, "record_line_write", locked)
    assert scene.apply(confirm=digest) == 2
    out = capsys.readouterr().out
    assert scene.sent() == []  # the first POST's row could not be committed: not sent
    assert f"Stopped: {D1}: its phone could not be stored before it was sent: nothing sent (OperationalError)\n" in out


def test_a_plan_after_the_run_that_fails_keeps_the_runs_exit_code_and_its_summary_line(tmp_path, capsys, caplog,
                                                                                        monkeypatch):
    caplog.set_level(logging.INFO, logger="ciscopdm")
    scene = Scene(tmp_path, two_phones())
    assert scene.apply() == 0
    digest = digest_of(capsys.readouterr().out)

    async def failing(cfg, ctx, services=None):  # only the read after the run makes this plan
        raise store.StoreError("the line directories' labels not read")

    monkeypatch.setattr(cli, "line_services_plan", failing)
    assert scene.apply(confirm=digest) == 0 and [w[2] for w in scene.writes()] == [D1, D2]
    out = capsys.readouterr().out
    assert "WARNING: the plan after the run not read: StoreError: the line directories' labels not read\n" in out
    assert re.search(rf"line services: {re.escape(ACTOR)}: run: services \+0 ~0 -0; 2 phones written; 0 held; ",
                     caplog.text)


# ----- apply: the first phone of a model not tried yet -------------------------------------------------


def test_the_first_phone_of_a_model_not_tried_goes_alone_then_its_model_counts_as_tried(tmp_path, capsys, caplog):
    """As the job counts it (3.6): written, checked and seen back. The next run then goes on with the
    rest of that model (the first 8845 SIP written makes that model tried)."""
    caplog.set_level(logging.INFO, logger="ciscopdm")
    scene = Scene(tmp_path, two_phones(), tried=())
    assert scene.apply() == 0
    out = capsys.readouterr().out
    assert f"\n{D1} (Cisco 8845 SIP) is the first of its model: this run writes it alone\n" in out
    assert "\n1 more write is left for the next run (at most 50 per run)\n" in out
    status = scene.apply(confirm=digest_of(out))
    out = capsys.readouterr().out
    assert status == 1 and [w[2] for w in scene.writes()] == [D1]  # 1: SEP…02 is left for the next run
    assert (f"\n{D1} (Cisco 8845 SIP), the first of its model, was written, checked and seen back: Cisco 8845 SIP "
            "counts as tried from now on. Check its screen before the next run, which writes the other phones of "
            "that model.\n") in out
    with scene.store() as db:
        assert [(t.model, t.protocol, t.device) for t in db.line_tried()] == [("Cisco 8845", "SIP", D1)]
    assert f"line services: {ACTOR}: Cisco 8845 SIP: tried: {D1} written, checked and back" in caplog.text
    # The next run writes the rest of the model as one list.
    status, out, _, _ = confirmed(scene, capsys)
    assert status == 0 and [w[2] for w in scene.writes()] == [D1, D2]
    assert "first of its model" not in out


def test_a_first_phone_not_seen_back_leaves_its_model_untried(tmp_path, capsys):
    ris = FakeRis(FakeClock()).phone(D1, "unregistered")  # switched off: written blind, not waited for
    scene = Scene(tmp_path, two_phones(), ris, tried=())
    status, out, _, _ = confirmed(scene, capsys)
    assert status == 1 and [w[2] for w in scene.writes()] == [D1]
    assert (f"\n{D1} (Cisco 8845 SIP), the first of its model, was not registered before its write, so it was not "
            "seen back: Cisco 8845 SIP is not tried yet, and the next run writes one more phone of it alone\n") in out
    with scene.store() as db:
        assert db.line_tried() == []
    assert scene.apply() == 0
    assert f"\n{D2} (Cisco 8845 SIP) is the first of its model: this run writes it alone\n" in capsys.readouterr().out


def test_a_tried_model_that_cannot_be_stored_gives_2(tmp_path, capsys, monkeypatch):
    scene = Scene(tmp_path, two_phones(), tried=())
    assert scene.apply() == 0
    digest = digest_of(capsys.readouterr().out)
    monkeypatch.setattr(Store, "add_line_tried", locked)
    assert scene.apply(confirm=digest) == 2 and [w[2] for w in scene.writes()] == [D1]
    err = capsys.readouterr().err
    assert (f"error: {D1} was written, checked and seen back, but Cisco 8845 SIP could not be stored as tried (the "
            "database could not be written: database is locked)") in err


# ----- stop ------------------------------------------------------------------------------------------


def test_stop_writes_stopped_by_the_command_line_and_logs_it(tmp_path, capsys, caplog):
    caplog.set_level(logging.INFO, logger="ciscopdm")
    scene = Scene(tmp_path, office())
    started(scene)
    assert run(cli.cmd_line_services_stop, scene.cfg, scene.ctx()) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"Directory sync job: Stopped by {ACTOR} at {linejob.utc_text(NOW)}\n")
    assert "Start it again on System > Directory Sync Jobs (there is no start command)." in out
    with scene.store() as db:
        state_ = db.line_job()
    assert (state_.started, state_.changed_by, state_.braked) == (False, ACTOR, False)
    assert f"line services: stopped from the command line by {USER}" in caplog.text
    assert scene.fake.posts == []  # no CUCM
    caplog.clear()
    assert run(cli.cmd_line_services_stop, scene.cfg, scene.ctx()) == 0
    assert capsys.readouterr().out.startswith(f"Directory sync job: already Stopped by {ACTOR}")
    assert "stopped from the command line" not in caplog.text  # nothing changed


def test_stop_works_with_the_lock_taken_and_fails_with_2_when_the_database_cannot_be_written(tmp_path, capsys,
                                                                                            monkeypatch):
    scene = Scene(tmp_path, office())
    started(scene)
    with FileLock(lock_path(scene.cfg.database.path)):  # a pass is writing
        assert run(cli.cmd_line_services_stop, scene.cfg, scene.ctx()) == 0
    capsys.readouterr()
    started(scene)

    def locked(*args, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "stop_line_job", locked)
    assert run(cli.cmd_line_services_stop, scene.cfg, scene.ctx()) == 2
    assert "the database could not be written (database is locked)" in capsys.readouterr().err


def test_the_shells_stop_reaches_a_running_job_before_its_next_post(make_scene):  # noqa: F811
    fake, ris = subscribers(2)
    scene = make_scene(fake, ris)

    def stop():  # from another process: its own connection to the database
        with closing(Store(scene.store.path)) as other:
            cli.line_stop(other, USER, now=scene.wall())

    on_query(ris, 3, stop)  # SEP…01's RisPort read, just before its write
    drive(scene, scene.job.turn)
    assert scene.kinds("updatePhone") == 1 and scene.store.line_job().changed_by == ACTOR


# ----- restore: one phone's list put back from a run file ---------------------------------------------


class Crash(BaseException):
    """The command line killed in the middle of a run: no except clause of the run catches it."""


def d1_rows(fake):
    """SEP…01's list in CUCM, as a phone shows it: (service, copy name, copy URL, ASCII name)."""
    return [(r["service"], r["subname"], r["suburl"], r["ascii"]) for r in fake.rows_of(D1)]


def run_files(scene):
    folder = runs_folder(scene.cfg.database.path)
    return sorted(folder.iterdir()) if folder.exists() else []


def d1_applied(tmp_path, capsys, **kw):
    """office() with SEP…01 written by `apply --device SEP…01`: +33140000555's service added, then
    SEP…01 renamed, subscribed to it and unsubscribed from +33140000900 (whose service stays: a run
    limited to devices removes no service). Gives the scene, SEP…01's list before, and the run file."""
    scene = Scene(tmp_path, office(), **kw)
    before = d1_rows(scene.fake)
    status, _, _, _ = confirmed(scene, capsys, device=[D1])
    assert status == 0 and d1_rows(scene.fake) != before
    (path,) = run_files(scene)
    return scene, before, path


def restore(scene, **kw):
    result = run(cli.cmd_line_services_restore, scene.cfg, scene.ctx(),
                 **({"run_file": None, "device": D1, "confirm": None} | kw))
    scene.fake.check()
    return result


def restore_digest_of(out):
    return re.search(r" --confirm ([0-9a-f]{12})\n", out).group(1)


def test_the_parser_takes_restore_with_its_run_file_its_device_and_its_digest():
    parse = cli._parser().parse_args
    args = parse(["directory-sync", "restore", "--from", "x.json", "--device", "sep000000000001",
                  "--confirm", "0123456789ab"])
    assert (args.func, args.run_file, args.device, args.confirm) == (
        cli.cmd_line_services_restore, "x.json", "sep000000000001", "0123456789ab")
    for missing in (["--device", D1], ["--from", "x.json"]):  # both are needed: one phone, from one file
        with pytest.raises(SystemExit):
            parse(["directory-sync", "restore", *missing])


def test_restore_shows_the_list_before_the_write_and_its_digest_and_sends_nothing(tmp_path, capsys):
    scene, before, path = d1_applied(tmp_path, capsys, labels={X: "Bureau", Z: NAME})
    writes = scene.writes()
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(path), device="sep000000000001") == 0
    out = capsys.readouterr().out
    assert out.startswith("Read only until --confirm: nothing sent.\n"
                          f"{D1}  Cisco 8845 SIP: its write in {path.name} (done, ")
    # Every entry as it was before the write, in its order, with its names (stdout only).
    lines = out.splitlines()
    at = lines.index("To send back, its list before that write (5 entries):")
    assert [text.split()[0] for text in lines[at + 1:at + 6]] == [r[0][:8] for r in before]
    assert lines[at + 1] == f"  {U1[:8]} 'Annuaires' {MENU} button 0 ascii 'Annuaires'"
    assert lines[at + 2].startswith(f"  {U5[:8]} '{SELF_CARE}' {URL}/phone/dir?d=33140000101")
    (z_uuid,) = scene.fake.described(Z)
    assert (f"NOTE: service {z_uuid[:8]}, which that run added for {Z}, leaves this phone: restore puts phones back "
            "only.") in out
    digest = restore_digest_of(out)
    assert ("CUCM has it as that write left it (the run file's after list). Sending its list back (+1 -1 ~1) restarts "
            f"it (about 10 s down), and the command waits until it is registered again (at most 3 min). Digest "
            f"{digest}\n"
            f"To send it: cisco-pdm directory-sync restore --from {path} --device {D1} --confirm {digest}\n") in out
    assert scene.sent() == [] and scene.writes() == writes  # read only
    assert run_files(scene) == [path]


def test_restore_with_its_digest_sends_the_list_back_waits_for_the_phone_and_leaves_its_own_run_file(
        tmp_path, capsys, caplog):
    caplog.set_level(logging.INFO, logger="ciscopdm")
    scene, before, path = d1_applied(tmp_path, capsys, labels={X: "Bureau", Z: NAME})
    original = read_run_file(path)["writes"][1]  # the add, then SEP…01's write
    assert original["op"] == PHONE_WRITE and original["device"] == D1
    assert restore(scene, run_file=str(path)) == 0
    digest = restore_digest_of(capsys.readouterr().out)
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(path), confirm=digest) == 0
    out, err = capsys.readouterr()
    assert err == "" and scene.sent() == ["updatePhone"]  # one write: the phone only, never a service
    assert d1_rows(scene.fake) == before  # every entry back as it was, the copy names and ASCII names included
    # The one updatePhone, made from its fresh reads, checked after, and waited for until the phone came back.
    assert scene.fake.kinds() == ["columns", "phone", "lines", "getPhone", "service", "service", "service", "service",
                                  "service", "phone", "lines", "getPhone", "updatePhone", "getPhone", "phone", "lines"]
    assert f"Digest {digest} confirmed: {D1} gets its list before that write back from {path.name} (one write: it " \
           "restarts).\n" in out
    assert f"  phone {D1}: done: restored from {path.name}: +1 -1 ~1; restarted, back after 20 s (" in out
    assert re.search(r"\nRestore: services \+0 ~0 -0; 1 phones written; 0 held; 0 not done; 0 maybe done; 0 left; "
                     r"\d+ s; run file \S+\n", out)
    assert scene.writes()[-1] == (ACTOR, PHONE_WRITE, D1, DONE)  # the job's 60-minute spacing counts it
    (z_uuid,) = scene.fake.described(Z)
    assert z_uuid in scene.fake.services  # restore puts phones back only: the service the run added stays
    assert f"NOTE: service {z_uuid[:8]}, which that run added for {Z}, leaves this phone" in out
    assert "Start the job on System > Directory Sync Jobs only once the cause is fixed." in out
    # Its own run file: who, from which file, and SEP…01's lists: before (as the run left it), sent (as before
    # the run).
    (mine,) = [p for p in run_files(scene) if p != path]
    assert mine.name.endswith(f"-{digest}.json") and f"\nRun file: {mine}\n" in out
    doc = read_run_file(mine)
    assert (doc["actor"], doc["digest"], doc[lineapply.RESTORED_FROM], doc["scope"]["devices"]) == (
        ACTOR, digest, str(path), [D1])
    (write,) = doc["writes"]
    assert (write["op"], write["device"], write["outcome"], write["back"]) == (PHONE_WRITE, D1, DONE, 20.0)
    assert write["before"] == original["after"] and write["sent"] == original["before"] == write["after"]
    # The log: the write's line and the restore's, with the command line's actor; never a label or a copy name.
    assert (f"line services: {ACTOR}: phone {D1}: done: restored from {path.name}: +1 -1 ~1; restarts, back after 20 s"
            in caplog.text)
    assert (f"line services: {ACTOR}: restore of {D1} from {path.name}: services +0 ~0 -0; 1 phones written"
            in caplog.text)
    for name in (NAME, "Elodie", SELF_CARE, "Annuaires", "Fournisseurs", "VisualVoiceMail", "Bureau"):
        assert name not in caplog.text


def test_confirmed_apply_and_restore_runs_are_recorded_in_the_run_history_and_nothing_else_is(tmp_path, capsys,
                                                                                                monkeypatch):
    """System > Directory Sync Jobs > Job Scheduler's Job Results list the command line's runs, with the OS user
    who ran them: an apply or a restore that sent its writes, not one that only showed its list or whose
    digest differed. A row that cannot be stored is a warning: the run's exit code stays."""
    scene = Scene(tmp_path, office())
    assert scene.apply() == 0 and scene.apply(confirm="0123456789ab") == 2  # its list; a digest that differs
    with scene.store() as db:
        assert db.line_runs() == []
    capsys.readouterr()
    scene, _, path = d1_applied(tmp_path / "2", capsys)
    with scene.store() as db:
        (applied,) = db.line_runs()
    assert (applied.kind, applied.result, applied.who, applied.run_file) == ("apply", "Success", USER, path.name)
    assert (applied.processed, applied.failed) == (2, 0) and applied.total >= 2  # the add, then SEP…01's write
    assert applied.at == pytest.approx(NOW, abs=60)
    assert restore(scene, run_file=str(path)) == 0
    digest = restore_digest_of(capsys.readouterr().out)
    real = Store.add_line_run
    monkeypatch.setattr(Store, "add_line_run", locked)
    assert restore(scene, run_file=str(path), confirm=digest) == 0  # its exit code: a warning only
    out, err = capsys.readouterr()
    assert "WARNING: the run's result could not be stored for System > Directory Sync Jobs" in err
    monkeypatch.setattr(Store, "add_line_run", real)
    with scene.store() as db:
        assert len(db.line_runs()) == 1
    # Once more, from the restore's own run file: recorded, newest first.
    (mine,) = [p for p in run_files(scene) if p != path]
    assert restore(scene, run_file=str(mine)) == 0
    again = restore_digest_of(capsys.readouterr().out)
    assert restore(scene, run_file=str(mine), confirm=again) == 0
    with scene.store() as db:
        restored, first = db.line_runs()
    assert (restored.kind, restored.result, restored.processed, restored.total, restored.who) == (
        "restore", "Success", 1, 1, USER)
    assert restored.run_file.endswith(f"-{again}.json") and first == applied


def test_a_phone_already_as_before_is_held_and_a_restores_own_run_file_puts_the_run_back(tmp_path, capsys):
    scene, before, path = d1_applied(tmp_path, capsys)
    after = d1_rows(scene.fake)
    assert restore(scene, run_file=str(path)) == 0
    digest = restore_digest_of(capsys.readouterr().out)
    assert restore(scene, run_file=str(path), confirm=digest) == 0 and d1_rows(scene.fake) == before
    capsys.readouterr()
    # Again: SEP…01 has its list before that write already. Nothing to send: held (1), nothing written.
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(path)) == 0
    out = capsys.readouterr().out
    assert (f"Held: {D1}: its list is already the one before that write: nothing sent\nNothing to send now.\n") in out
    assert "To send it:" not in out
    assert restore(scene, run_file=str(path), confirm=digest) == 1
    out = capsys.readouterr().out
    assert f"Held: {D1}: its list is already the one before that write: nothing sent\n" in out
    assert "No run file: nothing was written.\n" in out and scene.sent() == []
    # The restore's own run file gives the run's list back: a restore can be undone the same way.
    (mine,) = [p for p in run_files(scene) if p != path]
    assert restore(scene, run_file=mine.name) == 0  # a name alone: in the run files' folder
    again = restore_digest_of(capsys.readouterr().out)
    assert again != digest
    assert restore(scene, run_file=mine.name, confirm=again) == 0 and d1_rows(scene.fake) == after


def test_restore_sends_nothing_when_cucm_changed_since_that_write(tmp_path, capsys):
    scene, _, path = d1_applied(tmp_path, capsys)
    target = lineapply.restore_target(read_run_file(path), D1, path)
    digest = lineapply.restore_digest(target)
    next(r for r in scene.fake.rows_of(D1) if r["service"] == U5)["subname"] = "Autre nom"  # Self Care, since
    writes = scene.writes()
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(path)) == 0
    out = capsys.readouterr().out
    assert (f"Held: {D1}: CUCM changed since that write: its list is neither the run file's after list nor its "
            "before list: nothing sent\nNothing to send now.\n") in out
    assert restore(scene, run_file=str(path), confirm=digest) == 1 and scene.sent() == []
    assert scene.writes() == writes and run_files(scene) == [path]  # no row for a write never sent, nor a run file


def test_restore_never_undoes_a_later_write_from_the_file_of_a_write_cucm_refused(tmp_path, capsys):
    """apply's write of SEP…01 got a SOAP fault: CUCM did not take it. A later apply wrote the same list.
    CUCM now has that run file's sent list, but from the later write: restore from the faulted write's
    file refuses (2) and sends nothing; from the later write's file, it puts SEP…01 back."""
    scene = Scene(tmp_path, office())
    before = d1_rows(scene.fake)
    scene.fake.inject("updatePhone", "fault", target=D1)
    status, _, _, _ = confirmed(scene, capsys, device=[D1])
    assert status == 1 and d1_rows(scene.fake) == before
    (faulted,) = run_files(scene)
    (write,) = [w for w in read_run_file(faulted)["writes"] if w["op"] == PHONE_WRITE]
    assert write["outcome"] == "fault" and write["after"] is None
    status, _, _, _ = confirmed(scene, capsys, device=[D1])
    assert status == 0 and d1_rows(scene.fake) != before
    (later,) = [p for p in run_files(scene) if p != faulted]
    (again,) = [w for w in read_run_file(later)["writes"] if w["op"] == PHONE_WRITE]
    assert again["sent"] == write["sent"] and again["before"] == write["before"]  # the same write, taken this time
    writes = scene.writes()
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(faulted)) == 2
    err = capsys.readouterr().err
    assert (f"the run file's write of {D1} was not taken by CUCM (fault): it left the phone as it was, so there is "
            "nothing to put back") in err and err.rstrip().endswith("nothing sent")
    assert scene.fake.posts == [] and scene.writes() == writes
    assert restore(scene, run_file=str(later)) == 0
    assert restore(scene, run_file=str(later), confirm=restore_digest_of(capsys.readouterr().out)) == 0
    assert d1_rows(scene.fake) == before and scene.sent() == ["updatePhone"]


def test_restore_refuses_a_device_left_out_and_reads_nothing(tmp_path, capsys):
    """A phone left out on System > Phone Settings since a run wrote it: restore refuses it (2),
    with or without --confirm, before it takes the lock or reads anything; once it is no longer
    left out, its list goes back."""
    scene, before, path = d1_applied(tmp_path, capsys)
    digest = lineapply.restore_digest(lineapply.restore_target(read_run_file(path), D1, path))
    writes = scene.writes()
    left_out(scene, D1)
    scene.fake.posts.clear()
    for confirm in (None, digest):
        assert restore(scene, run_file=str(path), device=D1.lower(), confirm=confirm) == 2
        out, err = capsys.readouterr()
        assert out == "" and err == (f"error: {D1} is left out on System > Phone Settings (Devices Left Out of "
                                     "Directory Sync): Cisco PDM never writes it: nothing sent\n")
    assert scene.fake.posts == [] and scene.writes() == writes and run_files(scene) == [path]
    left_out(scene)
    assert restore(scene, run_file=str(path), confirm=digest) == 0 and d1_rows(scene.fake) == before


def test_restore_holds_a_list_whose_service_is_gone_or_a_phone_held_as_any_write_is(tmp_path, capsys):
    """The whole apply also removed +33140000900's service (U6): its entry cannot come back. And
    a phone with an Extension Mobility login, or a service parameter row, is held as before any
    write (3.5 step 1)."""
    scene = Scene(tmp_path, office())
    before = d1_rows(scene.fake)
    assert confirmed(scene, capsys)[0] == 0 and U6 not in scene.fake.services
    (path,) = run_files(scene)
    digest = lineapply.restore_digest(lineapply.restore_target(read_run_file(path), D1, path))
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(path), confirm=digest) == 1 and scene.sent() == []
    assert f"Held: {D1}: service {U6[:8]} is not among the services read\n" in capsys.readouterr().out
    scene.fake.service(own_row(U6, Y))  # back, with a new copy for SEP…01 to take
    scene.fake.devices[D1]["logins"] = 1
    assert restore(scene, run_file=str(path), confirm=digest) == 1 and scene.sent() == []
    assert f"Held: {D1}: an Extension Mobility login is active\n" in capsys.readouterr().out
    scene.fake.devices[D1]["logins"] = 0
    scene.fake.rows_of(D1)[0]["parameters"] = 1
    assert restore(scene, run_file=str(path), confirm=digest) == 1 and scene.sent() == []
    assert f"Held: {D1}: 1 service parameter row (an update would delete it)\n" in capsys.readouterr().out
    scene.fake.rows_of(D1)[0]["parameters"] = 0
    assert restore(scene, run_file=str(path), confirm=digest) == 0 and d1_rows(scene.fake) == before


@pytest.mark.parametrize("after_post", [True, False])
def test_restore_from_a_run_file_a_crash_left_compares_with_its_sent_list(tmp_path, capsys, monkeypatch, after_post):
    """The command line killed during SEP…01's updatePhone: its record in the run file is in flight,
    with its before and sent lists and no after list. CUCM stored it (after_post): restore takes
    the sent list for what CUCM must have, and puts the list before back. It never got there: SEP…01
    is as before, and nothing is sent."""
    scene = Scene(tmp_path, office())
    before = d1_rows(scene.fake)
    assert scene.apply(device=[D1]) == 0
    digest = digest_of(capsys.readouterr().out)
    real = AxlClient.update_phone_services

    async def killed(self, name, entries):
        if after_post:
            await real(self, name, entries)
        raise Crash()

    with monkeypatch.context() as m:
        m.setattr(AxlClient, "update_phone_services", killed)
        with pytest.raises(Crash):
            scene.apply(device=[D1], confirm=digest)
    capsys.readouterr()
    assert not is_taken(lock_path(scene.cfg.database.path))  # let go, even so
    (path,) = run_files(scene)
    (write,) = [w for w in read_run_file(path)["writes"] if w["op"] == PHONE_WRITE]
    assert (write["outcome"], write["after"]) == (lineapply.IN_FLIGHT, None) and write["sent"] and write["before"]
    assert scene.writes()[-1] == (ACTOR, PHONE_WRITE, D1, store.LINE_IN_FLIGHT)
    assert (d1_rows(scene.fake) == before) is not after_post
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(path)) == 0
    out = capsys.readouterr().out
    assert f"{D1}  Cisco 8845 SIP: its write in {path.name} (in flight, " in out
    if not after_post:
        assert f"Held: {D1}: its list is already the one before that write: nothing sent\n" in out
        assert scene.sent() == []
        return
    assert "CUCM has it as that write left it (the run file's sent list)." in out
    assert restore(scene, run_file=str(path), confirm=restore_digest_of(out)) == 0
    assert d1_rows(scene.fake) == before and scene.sent() == ["updatePhone"]


def test_restore_of_a_phone_not_back_stops_with_2_and_a_soap_fault_gives_1(tmp_path, capsys):
    scene, _, path = d1_applied(tmp_path, capsys)
    target = lineapply.restore_target(read_run_file(path), D1, path)
    digest = lineapply.restore_digest(target)
    scene.fake.inject("updatePhone", "fault", target=D1, text=f"Could not update '{NAME}' now")
    assert restore(scene, run_file=str(path), confirm=digest) == 1
    out = capsys.readouterr().out
    assert f"  phone {D1}: fault: refused by CUCM: Could not update (" in out
    assert scene.writes()[-1] == (ACTOR, PHONE_WRITE, D1, "fault")
    scene.ris.phone(D1, "never")  # registered now (its restart for the run is forgotten), then never again
    scene.ris.restarted.clear()
    assert restore(scene, run_file=str(path), confirm=digest) == 2
    out = capsys.readouterr().out
    assert f"Stopped: {D1} not registered again within 3 minutes: check it before any other run\n" in out
    assert "      before:\n" in out and "      sent:\n" in out and "      after:\n" in out


@pytest.mark.parametrize("arrange, refusal", [
    (started, "the directory sync job is started: Stop the job on System > Directory Sync Jobs, or with "
              "cisco-pdm directory-sync stop, first: nothing sent"),
    (in_flight, f"the job's write {D1} of {linejob.utc_text(WALL)} is not settled (a restart of Cisco PDM cut it)"),
    (no_health, "the local service does not answer /health (is cisco-pdm running?)"),
    (health(**{cli.HEALTH_PAUSED: ["inventory"]}), "the service's CUCM jobs are paused or stopped (inventory)"),
    (health(line_settings="000000000000"), "saved settings not applied yet: Restart Cisco PDM to Apply first"),
    (no_cucm, "CUCM is not set up yet: set it on Cisco Apps Administration (System > CUCM Settings); the service then "
              "gives it to these commands: nothing sent"),
])
def test_restore_refuses_as_apply_does_and_reads_nothing(tmp_path, capsys, arrange, refusal):
    scene, _, path = d1_applied(tmp_path, capsys)
    arrange(scene)
    writes = scene.writes()
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(path)) == 2
    out, err = capsys.readouterr()
    assert err.startswith("error: ") and refusal in err and err.rstrip().endswith("nothing sent") and out == ""
    assert scene.fake.posts == [] and scene.writes() == writes
    assert not is_taken(lock_path(scene.cfg.database.path))


def test_restore_refuses_while_the_lock_is_taken_and_takes_it_before_it_reads_the_jobs_state(tmp_path, capsys,
                                                                                             monkeypatch):
    scene, _, path = d1_applied(tmp_path, capsys)
    lock = lock_path(scene.cfg.database.path)
    scene.fake.posts.clear()
    with FileLock(lock):
        assert restore(scene, run_file=str(path)) == 2
    assert "(its lock, line-services.lock, is taken): try again once it ended: nothing sent" in capsys.readouterr().err
    assert scene.fake.posts == []
    real, seen = Store.line_job, []

    def line_job(self):
        seen.append(is_taken(lock))
        return real(self)

    monkeypatch.setattr(Store, "line_job", line_job)
    assert restore(scene, run_file=str(path)) == 0 and seen and all(seen)
    assert not is_taken(lock)


def test_an_error_not_foreseen_in_a_restore_stops_with_2_and_logs_its_first_words_only(tmp_path, capsys, caplog,
                                                                                        monkeypatch):
    caplog.set_level(logging.INFO, logger="ciscopdm")
    scene, _, path = d1_applied(tmp_path, capsys)
    digest = lineapply.restore_digest(lineapply.restore_target(read_run_file(path), D1, path))

    async def boom(self, target, column, device_prefixes=(), excluded=()):
        raise RuntimeError(f"boom {NAME!r} in the restore")

    monkeypatch.setattr(lineapply.Run, "restore", boom)
    assert restore(scene, run_file=str(path), confirm=digest) == 2
    out = capsys.readouterr().out
    assert f"The restore stopped on an error not foreseen: RuntimeError: boom '{NAME}' in the restore\n" in out
    assert "Stopped: an error not foreseen (RuntimeError: boom)\n" in out
    assert "No run file: nothing was written.\n" in out
    assert "the restore stopped on an error not foreseen (RuntimeError: boom): see its run file" in caplog.text
    assert NAME not in caplog.text


def write_json(path, doc):
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def entry_record(uuid_, name="Annuaires", url=MENU, **kw):
    return {"uuid": uuid_, "service_name": name, "name": name, "url": url, "button": 0, "label": "", "ascii": ""} | kw


def phone_record(**kw):
    return {"op": PHONE_WRITE, "device": D1, "pkid": device_pkid(D1), "model": "Cisco 8845", "protocol": "SIP",
            "outcome": DONE, "before": [entry_record(U1)], "sent": [entry_record(U2)], "after": [entry_record(U2)]} | kw


def run_doc(*writes):
    return {"format": lineapply.RUN_FILE_FORMAT, "actor": ACTOR, "writes": list(writes)}


@pytest.mark.parametrize("content, refusal", [
    (None, "cannot be read"),  # no such file
    ("{not json", "cannot be read"),
    ({"format": 99, "writes": []}, "not a run file of the directory sync of format 1"),
    (run_doc(), f"the run file has no write of {D1}"),
    (run_doc(phone_record(), phone_record()),
     f"the run file has 2 writes of {D1}, not one (a run writes a phone once)"),
    (run_doc(phone_record(before=[])), f"{D1} listed nothing before that write, and an empty <services> is never sent"),
    (run_doc(phone_record(before=None)), f"the run file's write of {D1} has no before list"),
    (run_doc(phone_record(after=None, sent=None)),
     f"the run file's write of {D1} has neither an after nor a sent list"),
    (run_doc(phone_record(pkid="SEP000000000001")), "has no pkid, model or protocol of the usual form"),
    (run_doc(phone_record(model="")), "has no pkid, model or protocol of the usual form"),
    (run_doc(phone_record(before=[entry_record(U1, button="0")])),
     f"entry 1 of the run file's before list of {D1} has no button of the usual form"),
    (run_doc(phone_record(after=[entry_record("{" + U2.upper() + "}")])),
     f"entry 1 of the run file's after list of {D1} has no uuid of the usual form"),
    (run_doc(phone_record(sent="all")), f"the run file's sent list of {D1} is not a list of entries"),
    # A write CUCM did not take left the phone as it was: a phone with its sent list got it from a later write.
    *((run_doc(phone_record(outcome=outcome, after=None)),
       f"the run file's write of {D1} was not taken by CUCM ({outcome}): it left the phone as it was")
      for outcome in ("fault", "refused", "not sent")),
])
def test_a_run_file_that_cannot_give_the_phones_list_back_refuses_and_reads_nothing(tmp_path, capsys, content,
                                                                                    refusal):
    scene = Scene(tmp_path, office())
    path = tmp_path / "run.json"
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    elif content is not None:
        write_json(path, content)
    assert restore(scene, run_file=str(path)) == 2
    err = capsys.readouterr().err
    assert refusal in err and err.rstrip().endswith("nothing sent")
    assert scene.fake.posts == [] and scene.writes() == []


def test_a_digest_other_than_the_lists_sends_nothing_and_reads_nothing(tmp_path, capsys):
    scene, _, path = d1_applied(tmp_path, capsys)
    writes = scene.writes()
    scene.fake.posts.clear()
    assert restore(scene, run_file=str(path), confirm="0123456789ab") == 2
    digest = lineapply.restore_digest(lineapply.restore_target(read_run_file(path), D1, path))
    err = capsys.readouterr().err
    assert (f"error: the list {D1} gets back from {path.name} is not the one shown (digest 0123456789ab): run it "
            "without --confirm to see it and its digest: nothing sent") in err
    assert digest not in err  # the digest approves a list you have seen: it comes only with that list
    assert restore(scene, run_file=str(path), confirm="ABCDEF012345") == 2  # as printed: lower case
    assert "a digest is 12 hex characters" in capsys.readouterr().err
    assert scene.fake.posts == [] and scene.writes() == writes


# ----- plan: the job's part, the URL change and the other host -------------------------------------


def test_plan_shows_the_jobs_state_its_holds_its_removals_waiting_and_the_phones_it_wrote(tmp_path, capsys):
    scene = Scene(tmp_path, office())
    with scene.store() as db:
        db.start_line_job("admin", "test install", now=NOW - 7200)
        db.add_line_hold(store.LINE_HOLD_LIMIT, linejob.limit_reason(2), device=D3, now=NOW - 3600)
        for at in (NOW - 5000, NOW - 1000):
            row = db.record_line_write(linejob.JOB, PHONE_WRITE, device=D3, now=at)
            db.settle_line_write(row, DONE)
        db.record_line_write(ACTOR, PHONE_WRITE, device=D1, now=NOW - 30)  # not the job's: not listed
        db.record_line_write(linejob.JOB, PHONE_WRITE, device=D2, in_flight=True, now=NOW - 60)
        waiting = LineHold(linejob.REMOVAL_WAITING, f"unsubscribe from {Y} (service {U6[:8]}): seen in 2 of 3 passes",
                           NOW - 900, device=D1, number=Y, service=U6)
        db.set_line_last_pass(LinePass(at=NOW - 300, seconds=12.0, written=1, held=3, waiting=2,
                                       run_file="20261118T1118Z-job.json", items=(waiting,)))
        db.line_pass_ended(NOW + 300, now=NOW - 290)
    assert scene.plan() == 0
    out = capsys.readouterr().out
    job = out[out.index("\nDirectory sync job: "):]
    t = linejob.utc_text
    assert job.startswith(f"\nDirectory sync job: Started (since {t(NOW - 7200)}); last pass 5 min ago: 1 written, 3 "
                          "held, 2 removals waiting (run file 20261118T1118Z-job.json); next in 5 min; a write in "
                          f"flight: {D2} since {t(NOW - 60)} (cut by a restart of Cisco PDM?): Cisco PDM settles it "
                          "when it starts, whatever the job's state (if it could not then: at its next start, or the "
                          "job's first pass once started)\n")
    assert (f"Held by the job until the next Start: 1\n  {D3}: written 2 times in 24 hours (the limit on System > "
            f"Phone Settings): something undoes Cisco PDM's writes (Self Care, a change in CUCM, a directory renamed "
            f"again, or a bug) (since "
            f"{t(NOW - 3600)})\n") in job
    assert (f"Removals waiting at its last pass ({t(NOW - 300)}): 2\n  {D1}: unsubscribe from {Y} (service "
            f"{U6[:8]}): seen in 2 of 3 passes\n  and 1 more\n") in job
    assert job.endswith(f"Phones the job wrote in 24 hours: 2\n  {D2}  1 write, the last at {t(NOW - 60)} (in flight)\n"
                        f"  {D3}  2 writes, the last at {t(NOW - 1000)}\n")


def test_plan_counts_the_url_changes_and_the_services_on_another_host(tmp_path, capsys):
    moved = own_row(U5, X, "Bureau") | {"url": "http://old.example/pdm/phone/dir?d=33140000101&name=#DEVICENAME#"}
    rows = [line(D1, "2101", X), line(D2, "2101", X)]
    run_plan(tmp_path, PlanAxl(rows, [moved], [own_sub(U5, D1, X, "Bureau"), own_sub(U5, D2, X, "Bureau")]))
    out = capsys.readouterr().out
    assert ("               URL change: 1 service, 2 phones would restart (each subscription keeps its copy of the old "
            "URL); held while they have subscribers\n") in out
    assert (f"               WARNING: 1 service points to another host: another Cisco PDM, or a changed base URL? "
            f"({X}: {U5}); the job holds their numbers\n") in out


# ----- check ---------------------------------------------------------------------------------------


def test_check_counts_every_write_every_restart_and_every_hold_with_no_cap_and_no_first_of_a_model(tmp_path):
    fake = office()
    fake.devices[D2.upper()]["model"] = "Cisco 7975"  # a model not tried: counted all the same
    fake.phone(D3, X).subscribe(U1, D3, parameters=1)
    scene = Scene(tmp_path, fake)

    async def go():
        ctx = scene.ctx()
        try:
            plan, _ = await cli.line_services_plan(scene.cfg, ctx)
            return await cli.line_writes_line(scene.cfg, ctx, plan, await load_services(ctx.axl))
        finally:
            await ctx.aclose()

    assert asyncio.run(go()) == "4 writes, 2 phones would restart, 1 held (see \"cisco-pdm directory-sync plan\")"


def test_checks_job_line_shows_the_last_pass_and_a_brake_as_a_warning(tmp_path):
    t = linejob.utc_text
    with closing(Store(tmp_path / "db")) as db:
        installed = db.line_job().changed_at
        assert cli.job_check_line(db, WALL) == f"Directory sync job: Stopped by install at {t(installed)}"
        db.start_line_job("admin", "test install", now=WALL - 600)
        db.set_line_last_pass(LinePass(at=WALL - 240, seconds=30.0, written=2, held=1,
                                       run_file="20261118T1102Z-job.json"))
        db.line_pass_ended(WALL + 360, now=WALL - 200)
        assert cli.job_check_line(db, WALL) == (
            f"Directory sync job: Started (since {t(WALL - 600)}); last pass 4 min ago: 2 written, 1 held (run file "
            "20261118T1102Z-job.json); next in 6 min")
        db.set_line_error("the pass's reads failed (CucmError: HTTP 503)", now=WALL - 100)
        assert cli.job_check_line(db, WALL).endswith(
            f"; last error at {t(WALL - 100)}: the pass's reads failed (CucmError: HTTP 503)")
        db.stop_line_job(LINE_BY_PDM, REASON, now=WALL)
        assert cli.job_check_line(db, WALL).startswith(
            f"Directory sync WARNING: job: Stopped by Cisco PDM at {t(WALL)}: {REASON}")


def test_checks_job_line_shows_a_pass_asked_by_activate_selected_while_the_job_is_stopped(tmp_path):
    """A stopped job whose pass asked by Activate Selected writes is not just "Stopped"."""
    t = linejob.utc_text
    with closing(Store(tmp_path / "db")) as db:
        installed = db.line_job().changed_at
        db.activate_line_job("admin", now=WALL - 60)
        assert cli.job_check_line(db, WALL) == (
            f"Directory sync job: Stopped by install at {t(installed)}; a pass asked by Activate Selected at "
            f"{t(WALL - 60)}, not begun yet")
        db.line_pass_began(WALL - 30)
        assert cli.job_check_line(db, WALL) == (
            f"Directory sync job: Stopped by install at {t(installed)}; a pass asked by Activate Selected runs "
            f"since {t(WALL - 30)}")
        db.end_line_once(WALL - 60)
        db.line_pass_ended(None, WALL)
        assert cli.job_check_line(db, WALL) == f"Directory sync job: Stopped by install at {t(installed)}"


def test_check_without_cucm_still_gives_the_jobs_line_before_the_database(tmp_path, capsys):
    cfg, ctx = make(tmp_path)
    ctx.fake.set_cucm(publisher="", api_user="", password="")
    assert run(cli.cmd_check, cfg, ctx, login=False) == 1
    lines = capsys.readouterr().out.splitlines()
    at = lines.index(f"CUCM           not checked: {cli.NO_CUCM}")
    assert lines[at + 1].startswith("Directory sync job: Stopped by install at ") and lines[-1].startswith("Database ")


# ----- the log, and the labels -------------------------------------------------------------------------


def test_apply_restore_and_stop_log_at_info_whatever_verbose_says_and_to_syslog(tmp_path, monkeypatch, caplog,
                                                                                 line_loggers):
    handlers = []

    class Syslog(logging.Handler):
        def __init__(self, address):
            super().__init__()
            self.address, self.lines = address, []
            handlers.append(self)

        def emit(self, record):
            self.lines.append(self.format(record))

    async def command(cfg, args):
        logging.getLogger("ciscopdm.cucm.lineapply").info("line services: an engine line")
        cli.LINE_LOG.info("line services: a command line")
        return 0

    socket_path = tmp_path / "log"
    socket_path.touch()
    monkeypatch.setattr(cli, "SYSLOG_SOCKET", str(socket_path))
    monkeypatch.setattr(cli.logging.handlers, "SysLogHandler", Syslog)
    monkeypatch.setattr(cli, "_run", command)
    monkeypatch.setattr(cli, "effective_config", lambda path: make(tmp_path)[0])
    assert cli.main(["directory-sync", "plan"]) == 0
    assert "an engine line" not in caplog.text and handlers == []  # plan logs nothing at INFO
    assert cli.main(["directory-sync", "stop"]) == 0  # no --verbose
    assert "line services: an engine line" in caplog.text and "line services: a command line" in caplog.text
    (syslog,) = handlers
    assert syslog.address == str(socket_path) and syslog.ident == "cisco-pdm-cli: "
    assert syslog.lines == ["INFO line services: an engine line", "INFO line services: a command line"]


def test_a_line_label_set_from_the_command_line_holds_no_control_character(tmp_path, capsys):
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_directory_label, cfg, ctx, number=X, label="Bu\x00reau\x1b[31m 20A​\x7f") == 0
    assert capsys.readouterr().out == f"{X}: label set to 'Bureau[31m 20A'\n"
    with closing(Store(cfg.database.path)) as db:
        label = db.labels()[X]
        db.set_label(Z, "\x07\x1b")  # nothing left: no name
        assert db.labels()[Z] is None
        db.set_label(Y, "Accueil\tet\nstandard")
        assert db.labels()[Y] == "Accueiletstandard"  # as an additional directory's
    assert label == "Bureau[31m 20A"
    wanted = wanted_service(X, label, URL)
    lineapply._sendable(wanted.name, wanted.ascii_name, wanted.description, wanted.url)  # the engine takes it
