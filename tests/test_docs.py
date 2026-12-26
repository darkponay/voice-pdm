"""The documentation says what the code does: docs/directory-sync.md, and "The directory sync" in
docs/troubleshoot.md (the commands, their refusal texts, the check lines, the /health keys, the run
files, the control log lines, what becomes of a name with a control character), the settings table of
docs/reference.md, the help pages' fields, and wording that no longer holds (the admin site's
Publish is not Cisco PDM's only write to CUCM any more; a one-attempt write is never resent).
The texts are compared with the code's own, whitespace aside, so that neither drifts alone."""

from __future__ import annotations

import argparse
import dataclasses
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from ciscopdm import cli, config
from ciscopdm.cucm import lineapply, linejob, soap
from ciscopdm.cucm.axl import PhoneEntry
from ciscopdm.cucm.lineapply import RunFile
from ciscopdm.cucm.lineservices import wanted_service
from ciscopdm.store import LINE_BY_INSTALL, LINE_BY_PDM, LINE_STARTED, LINE_STOPPED, LineInFlight, LineJob, LinePass
from ciscopdm.store import Store
from ciscopdm.web.fields import FIELDS
from ciscopdm.web.settings import PAGES
from tests.test_web import login, page, web  # noqa: F401 - web: a pytest fixture

ROOT = Path(__file__).resolve().parents[1]
DOCS = {path.name: path.read_text(encoding="utf-8") for path in (ROOT / "README.md", *(ROOT / "docs").glob("*.md"))}
SYNC, REFERENCE = DOCS["directory-sync.md"], DOCS["reference.md"]
HELP = ROOT / "src" / "ciscopdm" / "web" / "templates" / "help"
HELP_OF_PAGE = {"cucm": "cucm-refresh", "phones": "phone-settings"}


def flat(text: str) -> str:
    """A text with its line breaks and runs of spaces as single spaces."""
    return " ".join(text.split())


FLAT = " ".join(flat(text) for text in DOCS.values())


def section(document: str, title: str) -> str:
    """A document's section under `## title`, to the next `## `."""
    text = DOCS[document]
    start = text.index(f"\n## {title}\n")
    end = text.find("\n## ", start + 1)
    return text[start:end if end >= 0 else len(text)]


LINE_SERVICES = flat(SYNC) + " " + flat(section("troubleshoot.md", "The directory sync"))


def at(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC).timestamp()


@pytest.fixture
def drawn(web):  # noqa: F811
    """A help topic as its reader sees it (the fields' descriptions come from web/fields.py): (its text, {a field's label: its
    description})"""
    client, *_ = web
    login(client)

    def read(topic: str) -> tuple[str, dict[str, str]]:
        main = page(client, f"/ui/help/{topic}").root.first("main")
        rows = [tr.all("td") for tr in main.all("tr")]
        return main.text, {cells[0].text.rstrip("*").rstrip(":"): cells[1].text for cells in rows if len(cells) == 2}

    return read


def job(**changes) -> LineJob:
    fields = dict(state=LINE_STOPPED, changed_at=at("2026-11-30 10:00:00"), changed_by=LINE_BY_INSTALL,
                  reason=None, started_at=None, installation=None, heartbeat=None, next_pass_at=None,
                  running_since=None, in_flight=None, crash_at=None, last_pass=None, error_at=None, error=None)
    return LineJob(**{**fields, **changes})


# ----- the settings table and the help pages' fields -------------------------------------------


def test_the_reference_lists_every_page_setting_in_its_pages_row():
    rows = {m.group(1): m.group(2) for m in re.finditer(r'^\s*\| "System > ([^"]+)" \| (.*) \|\r?$', REFERENCE, re.M)}
    for page in PAGES.values():
        row = rows[page.title]
        assert [key for key in page.keys if f"`{key}`" not in row] == [], page.title
    assert "`phones.line_writes_per_day` (the directory sync job" in rows["Phone Settings"]
    assert "`phones.line_sync_minutes` (the directory sync job's interval)" in rows["Phone Settings"]


def test_each_settings_pages_help_has_an_entry_for_each_of_its_fields(drawn):
    for name, settings in PAGES.items():
        _text, entries = drawn(HELP_OF_PAGE[name])
        assert list(entries) == [FIELDS[k].label for k in settings.keys], name
        assert [k for k in settings.keys if len(FIELDS[k].help) < 20] == [], name  # it says something


def test_the_line_service_writes_setting_is_documented_with_its_default_and_range(drawn):
    label = FIELDS["phones.line_writes_per_day"].label
    assert label == "Directory Sync Writes per Phone (24 Hours)"
    default = next(f.default for f in dataclasses.fields(config.PhonesConfig) if f.name == "line_writes_per_day")
    top = config.MAX_LINE_WRITES_PER_DAY
    assert (default, top) == (2, 24)
    assert flat(f'"{label}" (`phones.line_writes_per_day`, "System > Phone Settings", {default} by default, from 1 '
                f"to {top}") in LINE_SERVICES
    for topic in ("phone-settings", "line-services"):
        assert label in drawn(topic)[0], topic
    entry = drawn("phone-settings")[1][label]
    assert f"Default: {default}" in entry and "Minimum: 1" in entry and f"Maximum: {top}" in entry


def test_the_directory_sync_interval_is_documented_with_its_default_its_range_and_the_spacings_that_stay(drawn):
    label = FIELDS["phones.line_sync_minutes"].label
    assert label == "Directory Sync Interval (Minutes)"
    default = next(f.default for f in dataclasses.fields(config.PhonesConfig) if f.name == "line_sync_minutes")
    assert (default, config.MAX_LINE_SYNC_MINUTES) == (10, 60)
    assert flat(f'"{label}" (`phones.line_sync_minutes`, "System > Phone Settings", {default} by default, from 1 '
                f'to {config.MAX_LINE_SYNC_MINUTES}, applied by "Restart Cisco PDM to Apply")') in LINE_SERVICES
    assert flat("the safety spacings below stay the same whatever it is (the 3 passes of a removal at least 10 "
                "minutes apart, 60 minutes between two writes of a phone, a pass's 15 minutes, the 24-hour "
                "heartbeat, 3 unregistered phones every 10 minutes at most, a brake the database could not store "
                "tried again within 10 minutes)") in LINE_SERVICES
    assert flat("at least 10 minutes apart whatever the interval") in LINE_SERVICES
    assert flat("Unregistered phones go 3 a pass, and 3 every 10 minutes at most whatever the "
                "interval") in LINE_SERVICES
    assert (linejob.SIGHTING_SECONDS, linejob.WRITE_SPACING_SECONDS, linejob.PASS_MAX_SECONDS,
            linejob.HEARTBEAT_MAX_SECONDS, linejob.BLIND_WINDOW_SECONDS, linejob.BRAKE_RETRY_SECONDS,
            lineapply.UNVERIFIED_PER_PASS) == (600, 3600, 900, 86400, 600, 600, 3)  # the figures those texts give
    phones = drawn("phone-settings")[1][label]
    assert f"Default: {default}" in phones and "Minimum: 1" in phones
    assert f"Maximum: {config.MAX_LINE_SYNC_MINUTES}" in phones
    jobs = flat((HELP / "line-services.html").read_text(encoding="utf-8"))
    assert f"({label} on" in jobs and "at least 10 minutes apart whatever the interval" in jobs
    assert "3 a pass at most, and 3 every 10 minutes at most whatever the interval" in jobs
    assert "phones that are not registered are written 3 every 10 minutes at most" in phones
    # The user took Phone and Line Refresh for it: its entry says it is not.
    cucm = drawn("cucm-refresh")[1][FIELDS["cucm.inventory_refresh_seconds"].label]
    assert f"It does not set when the directory sync job runs: its passes read CUCM afresh at their own interval, " \
           f"{label} on" in cucm
    # No text of the docs gives the old fixed period any more.
    for old in ("**Every 10 minutes,**", "outside the 10 minutes", "10-minute period", "a pass runs every 10 minutes",
                "within about 10 minutes"):
        assert old not in LINE_SERVICES and old not in jobs, old


def test_the_submit_date_time_and_the_last_user_of_the_job_not_executed_yet_are_documented():
    """As the pages give them (web/linejob.py): Submit Date Time when the job was submitted (queued), not when it
    ran, for each kind of run; no Last User for the job not executed yet; CUCM's long time format."""
    jobs = flat((HELP / "line-services.html").read_text(encoding="utf-8"))
    for text in (LINE_SERVICES, jobs):
        for words in ("when it was submitted", "not when it ran", "when it was scheduled", "when it was asked",
                      "when the command started", "when Cisco PDM started", "30 November 2026 17:16:43 CET",
                      "11/30/2026 17:16:43"):
            assert words in text, words
        assert "who last started, stopped or activated the job" not in text
    assert "empty for the job not executed yet, until it ran" in LINE_SERVICES
    assert "The job not executed yet has no Last User until it ran" in jobs


def test_the_devices_left_out_setting_is_documented_in_the_reference_and_both_help_topics(drawn):
    label = FIELDS["phones.line_services_excluded"].label
    assert label == "Devices Left Out of Directory Sync"
    rows = {m.group(1): m.group(2) for m in re.finditer(r'^\s*\| "System > ([^"]+)" \| (.*) \|\r?$', REFERENCE, re.M)}
    assert ("`phones.line_services_excluded` (the devices the directory sync never writes"
            in rows["Phone Settings"])
    phone_settings = drawn("phone-settings")[1][label]
    assert ("a line directory's service that a device listed here is subscribed to is not removed while it is "
            "listed") in phone_settings
    line_services = flat((HELP / "line-services.html").read_text(encoding="utf-8"))
    assert (f"The devices in {label} (on <a href=\"{{{{ help_url }}}}/phone-settings\">Phone Settings</a>) are never "
            "written, by the job or from the command line") in line_services
    assert flat(f"or \"{label}\", differ from the running service's") in LINE_SERVICES  # apply refuses until applied


# ----- the commands ------------------------------------------------------------------------------


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    found = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return found.choices


SYNTAX = (
    "cisco-pdm directory-sync plan [--number N]... [--device D]... [--all]",
    "cisco-pdm directory-sync apply [--number N]... [--device D]... [--confirm DIGEST]",
    "cisco-pdm directory-sync restore --from FILE --device D [--confirm DIGEST]",
    "cisco-pdm directory-sync stop",
)


def test_every_line_services_command_is_documented_with_its_syntax():
    actions = _subcommands(_subcommands(cli._parser())["directory-sync"])
    assert sorted(actions) == ["apply", "plan", "restore", "stop"]
    assert [s.split()[2] for s in SYNTAX] == ["plan", "apply", "restore", "stop"]
    for syntax in SYNTAX:
        assert syntax in cli.__doc__, syntax  # `cisco-pdm --help`'s summary and the documents agree
        assert syntax in section("directory-sync.md", "The commands"), syntax  # its own section
        assert syntax in section("use.md", "Commands"), syntax  # and the list of every command


def test_the_documents_quote_the_refusals_as_the_commands_and_the_page_give_them():
    paused, _ = cli.health_refusal(None, {cli.HEALTH_PAUSED: ["inventory"]}, apply=True)
    before, after = paused.split("(inventory)")
    no_health, _ = cli.health_refusal(None, None, apply=True)
    record = LineInFlight(1, "phone", at("2026-11-30 10:00:00"), device="SEP00AA00000001")
    flying = cli._in_flight_refusal(record)
    texts = [
        cli.LOCK_TAKEN, cli.JOB_STARTED, cli.NOT_APPLIED, no_health, before, after,
        "the job's write ", flying[flying.index(" is not settled"):],
        f"do not run any cisco-pdm command that contacts CUCM for the next {soap.AUTH_RETRY_SECONDS // 60} minutes",
        f"): {cli.NOTHING_SENT}. The list now:",
        linejob.START_NO_CUCM, linejob.START_NO_BASE_URL, linejob.START_PAUSED,
        linejob.START_CLI, linejob.CRASHED_TWICE, linejob.MOVED,
        linejob.RUN_NO_CUCM, linejob.RUN_NO_BASE_URL, linejob.RUN_PAUSED, linejob.RUN_CLI,
        linejob.RUN_BRAKED, linejob.RUN_REASON, linejob.RUN_NOT_STORED, linejob.RUN_ASKED,
        "the pass in progress ends after SEP...: no other pass was run",
    ]
    assert [t for t in texts if flat(t) not in LINE_SERVICES] == []
    assert "CUCM or Cisco PDM changed since the list was shown (digest " in LINE_SERVICES


def test_the_digests_and_the_run_files_are_named_as_the_documents_show_them(tmp_path):
    when = datetime(2026, 11, 30, 10, 4, 12, tzinfo=UTC)
    command_line = RunFile(tmp_path, actor="command line (jdoe)", digest="1a2b3c4d5e6f", now=lambda: when)
    pass_file = RunFile(tmp_path, actor=linejob.JOB, now=lambda: when)
    assert f"line-services-runs/{command_line.path.name}" in LINE_SERVICES
    assert f"(run file {pass_file.path.name})" in LINE_SERVICES
    assert "Digest 1a2b3c4d5e6f" in LINE_SERVICES
    assert "cisco-pdm directory-sync apply --confirm 1a2b3c4d5e6f" in LINE_SERVICES


def test_a_tab_inside_a_directory_name_is_removed_as_the_documents_say(tmp_path):
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        store.set_label("+33199002627", "Bureau\t20A")
        assert store.labels()["+33199002627"] == "Bureau20A"
    finally:
        store.close()
    assert "a tab inside a name is removed (`Bureau<tab>20A` is saved as `Bureau20A`)" in LINE_SERVICES


def test_an_older_name_with_a_control_character_goes_as_the_documents_say():
    base = "http://pdm.example.net/pdm"
    # A tab or a line break goes to CUCM as a space: the service's name and the phones' copies.
    for text in ("Bureau\t20A", "Bureau\n20A"):
        assert wanted_service("+33199002627", text, base).name == "Bureau 20A"
    assert "a tab or a line break goes to CUCM as a space" in LINE_SERVICES
    # Any other one is never sent: a service write stops the run (the engine's bug stop, which
    # brakes the job), and a phone's list with it is held.
    wanted = wanted_service("+33199002627", "Bureau\x0120A", base)
    assert "\x01" in wanted.name
    with pytest.raises(ValueError):
        lineapply._sendable(wanted.name)
    entry = PhoneEntry(uuid="803576ce-1111-2222-3333-444455556666", service_name="+33199002627", name=wanted.name,
                       url=wanted.url, button=0)
    assert lineapply.body_problem([entry]) == "entry 1 has a control character"
    assert flat("any other control character is never sent to CUCM: a service write that would carry it stops a "
                "command-line run and brakes the job (below), and a phone's list that would carry it is held") in \
        LINE_SERVICES
    assert flat("or a service name with a control character (above)") in LINE_SERVICES


LOG_LINES = (  # as docs/directory-sync.md quotes them, and the format string the code logs them with
    ("line services: started by <user>", "server.py", '"line services: started by %s"'),
    ("line services: stopped by <user>", "server.py", '"line services: stopped by %s"'),
    ("line services: a pass asked now by <user>", "server.py", '"line services: a pass asked now by %s%s"'),
    ("line services: stopped from the command line by <user>", "cli.py",
     '"line services: stopped from the command line by %s"'),
    ("line services: stopped by install: <why>: an admin starts it again on System > Directory Sync Jobs",
     "server.py", '"line services: stopped by %s: %s: an admin starts it again on System > Directory Sync Jobs"'),
    ("line services: stopped by Cisco PDM: <reason>", "cucm/linejob.py", '"line services: stopped by Cisco PDM: %s"'),
)


def test_the_control_log_lines_are_the_ones_the_documents_quote():
    for quoted, module, code in LOG_LINES:
        assert flat(quoted) in LINE_SERVICES, quoted
        assert code in (ROOT / "src" / "ciscopdm" / module).read_text(encoding="utf-8"), code


# ----- check and /health -------------------------------------------------------------------------


def test_the_check_lines_are_the_ones_the_documents_show():
    # Every number has its service already (else the to-do would add some): 4 subscriptions to make.
    plan = SimpleNamespace(numbers=[f"+3319900{n:04d}" for n in range(12)], numbers_with_service=12,
                           add=[], update=[], remove=[], subscribe=[1, 2, 3, 4], unsubscribe=[], rewrite=[],
                           foreign={}, not_numbers=())
    assert f"Directory sync {cli.line_services_line(plan)}" in SYNC
    # The second line (cli.line_writes_line), with counts that add up: of the 4 subscriptions, one
    # phone held, the 3 others each written once.
    writes = re.search(r'\n {15}(\d+) writes?, (\d+) phones? would restart, (\d+) held '
                       r'\(see "cisco-pdm directory-sync plan"\)\n', SYNC)
    assert writes is not None and [int(n) for n in writes.groups()] == [3, 3, 1]
    now = at("2026-11-30 10:08:30")
    started = job(state=LINE_STARTED, changed_at=at("2026-11-30 10:00:00"), changed_by="axladmin",
                  started_at=at("2026-11-30 10:00:00"), next_pass_at=now + 360,
                  last_pass=LinePass(at=now - 270, seconds=40, written=2, held=1,
                                     run_file="20261130T100412Z-job.json"))
    text, warning = cli.line_job_text(started, now)
    assert not warning and f"Directory sync job: {text}" in SYNC
    braked = job(changed_at=at("2026-11-30 10:12:00"), changed_by=LINE_BY_PDM, reason="<reason>")
    text, warning = cli.line_job_text(braked, now)
    assert warning and f"WARNING: job: {text}" in LINE_SERVICES
    moved = job(reason=linejob.MOVED)
    text, _ = cli.line_job_text(moved, now)
    assert text.startswith("Stopped by install at ") and text.endswith(f": {linejob.MOVED}")
    assert "job: Stopped by install at ...: database moved" in LINE_SERVICES
    stopped = job(changed_by="command line (jdoe)")
    assert cli.line_job_text(stopped, now)[0].startswith("Stopped by command line (jdoe) at ")
    assert "job: Stopped by command line (jdoe) at ..." in LINE_SERVICES


def test_every_health_key_of_the_line_services_is_documented():
    now = at("2026-11-30 10:08:30")
    state = job(last_pass=LinePass(at=now - 60, seconds=30))
    entry = linejob.health_entry(state, None, now=now)
    keys = [*entry, *entry["last pass"]]
    assert [k for k in keys if f"`{k}`" not in LINE_SERVICES] == []
    assert entry["state"] == LINE_STOPPED and f'`"{LINE_STARTED}"` or `"{LINE_STOPPED}"`' in LINE_SERVICES
    assert '`line_settings`' in LINE_SERVICES and '`"line services"`' in LINE_SERVICES
    assert "journalctl -t cisco-pdm-cli" in LINE_SERVICES and f"`{cli.SYSLOG_IDENT}`" in LINE_SERVICES


# ----- wording that no longer holds --------------------------------------------------------------


def test_the_line_services_pages_are_documented_as_cucms_job_scheduler_not_control_center():
    help_text = flat((HELP / "line-services.html").read_text(encoding="utf-8"))
    for text in (FLAT, help_text):
        assert "Control Center" not in text and "Refresh Page" not in text and "Not Running" not in text
    for words in ("Find and List Jobs", "Job Scheduler", "Start Processing", "Stop Processing", "Activate Selected",
                  "Job Results", "Total Number Of Records", "Back To Find/List"):
        assert words in LINE_SERVICES, words
    assert "See System > Directory Sync Jobs (Find and List Jobs), then Start Processing." in LINE_SERVICES
    assert "Serviceability's public Start and Stop icons" not in FLAT


def test_publishing_is_no_longer_called_cisco_pdms_only_write():
    sources = [FLAT, (ROOT / "src" / "ciscopdm" / "web" / "views.py").read_text(encoding="utf-8"),
               (ROOT / "tests" / "test_publish.py").read_text(encoding="utf-8")]
    for text in sources:
        assert "only writes to CUCM" not in text and "Cisco PDM's only writes" not in text
    assert flat("Cisco PDM writes to CUCM in two places") in FLAT


def test_a_session_expired_is_not_said_to_be_resent_always():
    doc = flat(soap.CucmSessionExpired.__doc__)
    assert "retry without cookies" not in doc
    assert "resend=False" in doc and "settle with a read" in doc
