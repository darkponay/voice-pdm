"""System > Directory Sync Jobs (web/linejob.py), as CUCM's Bulk Administration > Job Scheduler (measured
on CUCM 15): Find and List Jobs (the runs as jobs: the one not executed
yet, then the last 20, each Job Id a link; Select All, Activate Selected, Stop or Start
Processing) and one run's page, Job Scheduler (Job Details, Job Results with its row; for the run not
executed yet, Held Items, Phones Written in 24 Hours, Last Error). Start Processing and Stop
Processing in one click, with their refusals; Activate Selected = the run not executed yet now,
enabled or on hold, with its refusals; the guards; the ccmadmin icons. Nothing is sent anywhere:
CUCM is PhoneAxl, the job's loop does not run, and no label, copy name or service name ever shows."""

import asyncio
import dataclasses
import html
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta, timezone

import pytest

from ciscopdm import store
from ciscopdm.cucm import lineapply, linejob, soap
from ciscopdm.cucm.axl import PhoneEntry
from ciscopdm.cucm.lineapply import PROFILE, Hold, lock_path
from ciscopdm.cucm.linejob import JOB, LIMIT, Sightings
from ciscopdm.cucm.services import line_service_url
from ciscopdm.filelock import FileLock
from ciscopdm.store import LINE_BY_INSTALL, LINE_BY_PDM, LinePass
from ciscopdm.web import linejob as page_module
from ciscopdm.web import theme
from tests.test_help import THIS_PAGE, menus
from tests.test_lineapply import PhoneAxl, X, Y, on, plan_of
from tests.test_lineservices import U5, U6, U7, U8, own_row, own_sub
from tests.test_services import build_services
from tests.test_web import (  # noqa: F401 - web: a pytest fixture
    BASE,
    ORIGIN,
    SUPER,
    csrf_of,
    login,
    new_form,
    no_inline_script,
    set_admins,
    web,
)

PAGE = "/ui/line-services"
JOB_PAGE = "/ui/line-services/job"
NEXT_PAGE = f"{JOB_PAGE}?id=1"  # the run not executed yet, with no run stored yet
LOCATION = f"{BASE}/line-services"  # where the actions lead back
ADMIN = "gbernard"  # the logged-in admin (tests/test_web.py)
NAME = "Élodie Cœur"  # a directory's label: a person's name, in service names and copy names
COPY = "Copie Self Care"  # a phone's own copy name (Self Care)
PRIVATE = (NAME, "Élodie", "Cœur", COPY)
REASON = "SEP000000000001 not registered again within 3 minutes: check it before any other run"
SEP = [f"SEP{i:012d}" for i in range(100)]
DAY = 86400
# CUCM's times: Find and List Jobs and Server Date and Time in CUCM's order and 24-hour time ("30 November
# 2026 17:16:43 CET"), the job's page ("11/30/2026 17:16:43").
LONG = r"\d{1,2} (?:January|February|March|April|May|June|July|August|September|October|November|December) " \
       r"\d{4} \d\d:\d\d:\d\d \S+"
SHORT = r"\d\d/\d\d/\d{4} \d\d:\d\d:\d\d"


def text(response):
    return html.unescape(response.text)


def post(client, admin, **data):
    return client.post(PAGE, data={"csrf": csrf_of(admin), "form": new_form(admin), **data}, headers=ORIGIN)


def page(client, path=PAGE):
    return text(client.get(path))


def status_box(page_text):
    box = page_text[page_text.index('<fieldset class="status">'):]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", box[:box.index("</fieldset>")]))


def toolbar(page_text):
    if '<div class="toolbar">' not in page_text:
        return ""
    return page_text[page_text.index('<div class="toolbar">'):page_text.index("</main>")].split("<main")[0]


def fieldset(page_text, legend):
    """A fieldset's content, its markup out, as one line."""
    part = page_text[page_text.index(f"<legend>{legend}</legend>"):]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", part[:part.index("</fieldset>")])).strip()


def lines_of(page_text, legend):
    """A Cisco PDM fieldset's lines (Held Items, Phones Written in 24 Hours)."""
    part = page_text[page_text.index(f"<legend>{legend}</legend>"):]
    part = part[part.index('<div class="job-lines">') + len('<div class="job-lines">'):]
    return part[:part.index("</div>")].split("<br>")


def job_rows(page_text):
    """Find and List Jobs' rows: each its cells, the check box's markup first."""
    body = page_text[page_text.index("<tbody>"):page_text.index("</tbody>")]
    return [[re.sub(r"\s+", " ", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)]
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, flags=re.S)]


def job_row(page_text):
    """Find and List Jobs' first row: the run not executed yet."""
    return job_rows(page_text)[0]


def details_of(page_text):
    """Job Details' labels and values, in order."""
    part = page_text[page_text.index("<legend>Job Details</legend>"):]
    return re.findall(r"<tr><td>([^<]*)</td><td>([^<]*)</td></tr>", part[:part.index("</fieldset>")])


def results(page_text):
    """Job Results' rows, each its six cells."""
    grid = page_text[page_text.index('<table class="job-grid">'):]
    grid = grid[:grid.index("</table>")]
    return [re.findall(r"<td[^>]*>([^<]*)</td>", row) for row in re.findall(r"<tr class=\"stripe-[a-z]+\">(.*?)</tr>",
                                                                            grid, flags=re.S)]


def no_private_name(page_text):
    return not [name for name in PRIVATE if name.casefold() in page_text.casefold()]


class Ris:
    """The service's RisPort client here: never asked (no pass runs in these tests)."""

    async def aclose(self):
        pass


def runnable(state, fake=None):
    """A service whose job can run: AXL on PhoneAxl, a RisPort client, a Cisco PDM Address for Phones."""
    fake = fake or PhoneAxl()
    state.axl, state.ris = fake.client, Ris()
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web,
                                                                       phone_base_url="http://pdm.example.net/pdm"))
    return fake


def run(coro):
    return asyncio.run(coro)


# ----- Find and List Jobs: CUCM's parts, as measured -----


def test_the_system_menu_has_line_services_after_phone_settings_its_two_pages_and_their_help_topic(web):  # noqa: F811
    client, *_ = web
    login(client)
    shown = client.get(PAGE).text
    assert "<h2>Find and List Jobs</h2>" in shown
    system = menus(shown)[0][1]
    assert [item for _, item in system].index("Directory Sync Jobs") == [item for _, item in system].index(
        "Phone Settings") + 1
    assert (f"{BASE}/line-services", "Directory Sync Jobs") in system
    assert THIS_PAGE.search(shown).group(1) == "line-services"
    job = client.get(NEXT_PAGE).text
    assert "<h2>Directory Sync Jobs</h2>" in job and THIS_PAGE.search(job).group(1) == "line-services"
    assert "<title>Find and List Jobs</title>" in shown and "<title>Directory Sync Jobs</title>" in job
    topic = text(client.get("/ui/help/line-services"))
    assert "<h2>Directory Sync Jobs</h2>" in topic and "Job Scheduler" in topic and "Control Center" not in topic
    for words in ("Start Processing", "Stop Processing", "Activate Selected", "Job Results",
                  "Total Number Of Records", "Job End Time", "InComplete", "the job not executed yet"):
        assert words in topic, words
    contents = text(client.get("/ui/help/"))
    system_menu = contents[contents.index("<h3>System Menu</h3>"):contents.index("<h3>Directory Menu</h3>")]
    assert system_menu.index("Phone Settings") < system_menu.index("Directory Sync Jobs") < system_menu.index(
        "Configuration Site Access")


def test_find_and_list_jobs_has_the_job_not_executed_yet_cucms_toolbar_status_box_and_buttons(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    shown = page(client)
    # The toolbar: Select All, Activate Selected, Start Processing (on hold); no Clear All, no Delete Selected.
    bar = toolbar(shown)
    assert re.findall(r'ci24 ci-([a-z-]+)"></span>([^<]+)</button>', bar) == [
        ("selectall", "Select All"), ("activate", "Activate Selected"),
        ("start-processing", "Start Processing")]
    assert "Delete" not in bar and "Stop Processing" not in bar and "Clear All" not in bar
    assert 'form="selectform" name="select" value="all"' in bar and 'form="jobform" name="action" value="start"' in bar
    # The Status box: the records found, then the server's date and time in bold, CUCM's icon on each.
    box = shown[shown.index('<fieldset class="status">'):]
    box = box[:box.index("</fieldset>")]
    assert re.search(r'ci-info"></span></td><td>1 record found</td>', box)
    assert re.search(rf'ci-info"></span></td><td>Server Date and Time: <b>{LONG}</b></td>', box)
    # The Find and List box: "Jobs (1 - 1 of 1)", no filter row, no Rows per Page; its columns, one row.
    assert re.search(r'<span class="tt-title">Jobs</span>\s*<span class="tt-item">\(1 - 1 of 1\)</span>', shown)
    assert "filterarea" not in shown and "Rows per Page" not in shown
    head = shown[shown.index("<thead>"):shown.index("</thead>")]
    assert re.findall(r"<th[^>]*>([^<]*)</th>", head) == ["Job Id", "Scheduled Date Time", "Submit Date Time",
                                                          "Description", "Status", "Last User"]
    assert '<th class="check"><span class="visually-hidden">Selected</span></th>' in head
    (row,) = job_rows(shown)  # no run yet: the one not executed yet, on hold
    assert row[0] == '<input type="checkbox" name="job" value="1" form="jobform" aria-label="Job 1">'
    assert row[1:] == [f'<a href="{BASE}/line-services/job?id=1">1</a>', "", "", "Directory sync pass", "Hold",
                       ""]  # as installed: on hold, nothing queued; no Last User until it ran
    # The buttons under it, as CUCM's.
    bar = fieldset(shown, "Status") and shown[shown.index('<fieldset class="buttonbar">'):]
    assert re.findall(r">([A-Za-z ]+)</button>", bar[:bar.index("</fieldset>")]) == [
        "Select All", "Activate Selected", "Start Processing"]
    # The forms: Select All a GET; the actions a POST with its tokens. No script.
    assert f'<form method="get" action="{BASE}/line-services" id="selectform"></form>' in shown
    form = shown[shown.index(f'<form method="post" action="{BASE}/line-services" id="jobform">'):]
    form = form[:form.index("</form>")]
    assert sorted(re.findall(r'<input type="hidden" name="(\w+)"', form)) == ["csrf", "form"]
    assert no_inline_script(shown)
    assert "Start24T" not in shown and "Control Center" not in shown and "Activation Status" not in shown


def test_select_all_shows_every_job_checked_with_no_script(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    for i in range(3):
        state.store.add_line_run("pass", time.time() - 600 + i * 60, "Success", total=1)
    assert [row[0].count(" checked") for row in job_rows(page(client))] == [0, 0, 0, 0]
    boxes = [row[0] for row in job_rows(text(client.get(PAGE, params={"select": "all"})))]
    assert [re.search(r'value="(\d+)"', box).group(1) for box in boxes] == ["4", "3", "2", "1"]
    assert all(box.endswith(" checked>") for box in boxes)
    assert "Clear All" not in page(client)


def test_an_enabled_job_shows_stop_processing_pending_its_next_run_and_no_last_user_until_it_ran(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    now = time.time()
    state.store.start_line_job("axladmin", "here", now=now - 3600)
    state.store.line_pass_ended(now + 480)
    shown = page(client)
    bar = toolbar(shown)
    assert "Stop Processing" in bar and "ci-stop-processing" in bar and "Start Processing" not in bar
    assert 'name="action" value="stop"' in bar
    row = job_row(shown)
    # Scheduled: when it is due; submitted: when it was scheduled (no pass ended since the Start: the Start).
    assert row[2:4] == [admin._long_time(now + 480), admin._long_time(now - 3600)]
    assert re.fullmatch(LONG, row[2]) and row[2] != row[3]
    assert row[5:] == ["Pending", ""]  # nobody ran it yet: no Last User, whoever started processing
    assert "Stop Processing</button>" in shown[shown.index('<fieldset class="buttonbar">'):]
    # A pass runs: Processing; a Stop came: Stop Requested, and the Status box says when it ends.
    job = state.line_services()
    job.running = True
    state.store.line_pass_began(now)
    shown = page(client)
    assert job_row(shown)[3:] == [admin._long_time(now - 3600), "Directory sync pass", "Processing", ""]
    assert re.search(r"A pass is running since [-\d ]*\d\d:\d\d\.", status_box(shown))
    state.store.stop_line_job(ADMIN)
    job.halted, job.writing = True, "SEP000000000042"
    shown = page(client)
    assert job_row(shown)[5:] == ["Stop Requested", ""] and job_row(shown)[3] == admin._long_time(now - 3600)
    assert "The pass in progress ends after SEP000000000042 (a phone already written finishes)." in status_box(shown)
    assert "Start Processing" in toolbar(shown)


def test_the_pages_need_a_session_an_admin_and_https_and_a_get_changes_nothing(web):  # noqa: F811
    client, state, *_ = web
    for path in (PAGE, NEXT_PAGE):
        assert client.get(path).headers["location"] == f"{BASE}/login"
        assert client.get(path, headers={"X-Cisco-Pdm-Https": ""}).status_code == 403
    login(client)
    for path in (PAGE, NEXT_PAGE, f"{PAGE}?select=all"):
        assert client.get(path).status_code == 200
    found = state.store.line_job()
    assert (found.state, found.changed_by, found.run_once_at) == (store.LINE_STOPPED, LINE_BY_INSTALL, None)
    assert state.line_job is None or not state.line_job.wake.is_set()


# ----- The runs as jobs: the list, and each run's page -----


def add_runs(state, now):
    """22 passes of the job, then a pass an admin activated, a command-line apply and restore, and a
    write a restart cut, settled: 26 runs, ids 1 to 26, the newest last."""
    for i in range(22):
        state.store.add_line_run("pass", now - 3000 + i * 60, "Success", processed=0, failed=0, total=37,
                                 run_file=None, ended=now - 2990 + i * 60)
    state.store.add_line_run("pass", now - 900, "Incomplete", processed=50, failed=1, total=88, who=ADMIN,
                             run_file="20261130T100412Z-job.json", ended=now - 840)
    state.store.add_line_run("apply", now - 600, "Stopped", processed=1, failed=1, total=3, who="root",
                             run_file="20261130T101000Z-1a2b3c4d5e6f.json", ended=now - 580)
    state.store.add_line_run("restore", now - 300, "Success", processed=1, failed=0, total=1, who="root",
                             run_file="20261130T102000Z-6f5e4d3c2b1a.json", ended=now - 290)
    state.store.add_line_run("settle", now - 60, "Success", processed=1, failed=0, total=1,
                             run_file="20261130T103000Z-job.json", ended=now - 50)


def test_find_and_list_jobs_lists_the_job_not_executed_yet_then_the_last_20_runs_each_a_link(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    now = time.time()
    add_runs(state, now)
    shown = page(client)  # on hold: the next run is Hold, with the id the next run gets
    rows = job_rows(shown)
    assert len(rows) == 21 and re.search(r'<span class="tt-item">\(1 - 21 of 21\)</span>', shown)
    assert re.search(r'ci-info"></span></td><td>21 records found</td>', shown)
    assert [re.search(r'value="(\d+)"', row[0]).group(1) for row in rows] == [str(i) for i in range(27, 6, -1)]
    assert [row[1] for row in rows] == [f'<a href="{BASE}/line-services/job?id={i}">{i}</a>' for i in range(27, 6, -1)]
    assert rows[0][2:] == ["", "", "Directory sync pass", "Hold", ""]
    assert [row[4:] for row in rows[1:6]] == [
        ["Directory sync: a write cut by a restart, settled", "Completed", LINE_BY_PDM],
        ["Directory sync: command line restore", "Completed", "command line (root)"],
        ["Directory sync: command line apply", "InComplete", "command line (root)"],
        ["Directory sync pass", "InComplete", ADMIN],
        ["Directory sync pass", "Completed", LINE_BY_PDM]]
    # Stored with no submit time (as before migration 18): submitted when launched, for the page.
    assert all(re.fullmatch(LONG, row[2]) and row[2] == row[3] for row in rows[1:])
    assert "20261130T" not in shown  # run files: only a run's page names its own, never linked
    # Enabled: the next pass first, Pending, and who started processing; while a pass runs: Processing.
    state.store.start_line_job(ADMIN, "here")
    state.store.line_pass_ended(now + 600)
    rows = job_rows(page(client))
    assert len(rows) == 21 and rows[0][1] == f'<a href="{BASE}/line-services/job?id=27">27</a>'
    assert re.fullmatch(LONG, rows[0][2]) and rows[0][4:] == ["Directory sync pass", "Pending", ""]
    # Submitted at the Start: the last pass (Job 23) ended before it.
    assert rows[0][3] == admin._long_time(state.store.line_job().started_at)
    job = state.line_services()
    job.running = True
    state.store.line_pass_began(now)
    assert job_row(page(client))[5] == "Processing"
    # The pass ended: it is listed, with its id; the next one gets the next id.
    job.running = False
    state.store.add_line_run("pass", now, "Success", total=2, ended=now + 30, submitted=now - 1)
    state.store.line_pass_ended(now + 630)
    rows = job_rows(page(client))
    assert [re.search(r'value="(\d+)"', row[0]).group(1) for row in rows[:3]] == ["28", "27", "26"]
    assert rows[0][5:] == ["Pending", ""] and rows[1][4:] == ["Directory sync pass", "Completed", LINE_BY_PDM]
    # The next pass was scheduled when that one ended; that one keeps the submit time it had.
    assert rows[0][2:4] == [admin._long_time(now + 630), admin._long_time(now + 30)]
    assert rows[1][2:4] == [admin._long_time(now), admin._long_time(now - 1)]


def test_the_page_of_the_job_not_executed_yet_has_its_details_an_empty_grid_and_what_it_will_meet(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    runnable(state)
    now = time.time()
    state.store.start_line_job("axladmin", "here", now=now - 7200)
    state.store.set_line_last_pass(LinePass(at=now - 120, seconds=30.0, written=2, held=3, left=4))
    state.store.line_pass_ended(now + 480)
    shown = page(client, NEXT_PAGE)
    related = shown[shown.index('<form method="get" action="https://testserver/ui/go" class="jumpmenu">'):]
    assert '<option value="jobs" selected>Back To Find/List</option>' in related[:related.index("</form>")]
    assert client.get("/ui/go", params={"to": "jobs"}).headers["location"] == LOCATION
    assert toolbar(shown) == "" and "Delete" not in shown  # a run cannot be deleted
    assert re.fullmatch(rf"Status Status: Ready Server Date and Time: {LONG}", status_box(shown).strip())
    details = details_of(shown)
    assert [label for label, _ in details] == ["Job id", "Job Status", "Scheduled Date Time", "Submit Date Time",
                                               "Job Description", "Frequency", "Job End Time", "Last Modified By"]
    values = dict(details)
    assert (values["Job id"], values["Job Status"], values["Job Description"], values["Frequency"],
            values["Job End Time"], values["Last Modified By"]) == ("1", "Pending", "Directory sync pass",
                                                                    "Every 10 minutes", "", "")
    assert (values["Scheduled Date Time"], values["Submit Date Time"]) == (admin._short_time(now + 480),
                                                                           admin._short_time(now - 7200))
    assert re.fullmatch(SHORT, values["Scheduled Date Time"]) and re.fullmatch(SHORT, values["Submit Date Time"])
    grid = shown[shown.index('<table class="job-grid">'):]
    assert re.findall(r"<th>([^<]*)</th>", grid[:grid.index("</table>")]) == [
        "Job Launched Date Time", "Job Result Status", "Number Of Records Processed", "Number Of Records Failed",
        "Total Number Of Records", "Log File Name"]
    assert results(shown) == []  # not executed yet: CUCM's empty grid
    for legend in ("Held Items", "Phones Written in 24 Hours", "Last Error"):
        assert f"<legend>{legend}</legend>" in shown
    assert fieldset(shown, "Last Error") == "Last Error None." and lines_of(shown, "Phones Written in 24 Hours") == [
        "None."]
    assert no_inline_script(shown)
    # On hold, a pass asked by Activate Selected: once, asked by the admin, when asked.
    state.store.stop_line_job(ADMIN)
    state.store.activate_line_job(ADMIN)
    values = dict(details_of(page(client, NEXT_PAGE)))
    assert (values["Job Status"], values["Frequency"], values["Last Modified By"]) == ("Pending", "Once", "")
    assert values["Scheduled Date Time"] == values["Submit Date Time"]  # asked now, for now


def test_an_executed_jobs_page_shows_its_details_and_its_one_result_row_and_nothing_more(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    now = time.time()
    add_runs(state, now)
    expected = {  # Job id: status, description, frequency, last modified by; its Job Results row
        22: ("Completed", "Directory sync pass", "Every 10 minutes", LINE_BY_PDM, ["Success", "0", "0", "37", ""]),
        23: ("InComplete", "Directory sync pass", "Once", ADMIN,
             ["Incomplete", "50", "1", "88", "20261130T100412Z-job.json"]),
        24: ("InComplete", "Directory sync: command line apply", "Once", "command line (root)",
             ["Stopped", "1", "1", "3", "20261130T101000Z-1a2b3c4d5e6f.json"]),
        25: ("Completed", "Directory sync: command line restore", "Once", "command line (root)",
             ["Success", "1", "0", "1", "20261130T102000Z-6f5e4d3c2b1a.json"]),
        26: ("Completed", "Directory sync: a write cut by a restart, settled", "Once", LINE_BY_PDM,
             ["Success", "1", "0", "1", "20261130T103000Z-job.json"]),
    }
    for job, (status, description, frequency, who, row) in expected.items():
        shown = page(client, f"{JOB_PAGE}?id={job}")
        values = dict(details_of(shown))
        assert (values["Job id"], values["Job Status"], values["Job Description"], values["Frequency"],
                values["Last Modified By"]) == (str(job), status, description, frequency, who), job
        for label in ("Scheduled Date Time", "Submit Date Time", "Job End Time"):
            assert re.fullmatch(SHORT, values[label]), (job, label)
        (found,) = results(shown)
        assert found[1:] == row and found[0] == values["Scheduled Date Time"] == values["Submit Date Time"]
        grid = shown[shown.index('<table class="job-grid">'):]
        assert "<a " not in grid[:grid.index("</table>")]  # a run file's name, never a link: run files hold names
        for legend in ("Held Items", "Phones Written in 24 Hours", "Last Error"):
            assert f"<legend>{legend}</legend>" not in shown, (job, legend)  # not stored per run
        assert '<option value="jobs" selected>Back To Find/List</option>' in shown
    box = status_box(page(client, f"{JOB_PAGE}?id=23"))
    assert ("Job 23 ended Incomplete: it left writes for the next run, or a write it sent was not done (Number Of "
            "Records Failed).") in box
    assert "Job 24 ended Stopped: it was stopped before its end (Stop Processing" in status_box(
        page(client, f"{JOB_PAGE}?id=24"))
    assert " ended " not in status_box(page(client, f"{JOB_PAGE}?id=25"))  # a Success: nothing to explain
    # A run stored before its end was kept (migration 17): no Job End Time.
    state.store._db.execute("UPDATE line_run SET ended = NULL WHERE id = 22")
    assert dict(details_of(page(client, f"{JOB_PAGE}?id=22")))["Job End Time"] == ""


def test_a_braked_or_failed_runs_page_says_why_from_the_jobs_state_while_it_holds_it(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    now = time.time()
    state.store.start_line_job(ADMIN, "here", now=now - 7200)
    state.store.set_line_error(linejob.error_words(soap.CucmError("listPhone: timed out")), now=now - 3590)
    state.store.add_line_run("pass", now - 3600, "Failed", run_file=None, ended=now - 3580)
    state.store.stop_line_job(LINE_BY_PDM, REASON, now=now - 590)
    state.store.add_line_run("pass", now - 600, "Braked", processed=1, failed=1, total=9,
                             run_file="20261130T100412Z-job.json", ended=now - 580)
    run(state.reload_line_state())
    box = status_box(page(client, f"{JOB_PAGE}?id=2"))
    assert f"Job 2 ended Braked: the job stopped itself during this run (a brake): {REASON}." in box
    assert job_rows(page(client))[1][5] == "InComplete"
    box = status_box(page(client, f"{JOB_PAGE}?id=1"))
    assert ("Job 1 ended Failed: it ended on an error before any write (its reads, or the database, failed): "
            "CucmError: listPhone: timed out.") in box
    # Started again: the brake is gone from the job's state; its reason is in the journal.
    state.store.start_line_job(ADMIN, "here")
    run(state.reload_line_state())
    box = status_box(page(client, f"{JOB_PAGE}?id=2"))
    assert ("Job 2 ended Braked: the job stopped itself during this run (a brake); its reason is in the journal "
            "(journalctl -u cisco-pdm).") in box and REASON not in box


@pytest.mark.parametrize("asked, why", [
    pytest.param("?id=99", page_module.UNKNOWN_JOB.format(job="99"), id="an id not given yet"),
    pytest.param("?id=1", page_module.UNKNOWN_JOB.format(job="1"), id="a run pruned"),
    pytest.param("?id=0", page_module.UNKNOWN_JOB.format(job="0"), id="zero"),
    pytest.param("?id=x1", page_module.NO_JOB, id="not a number"),
    pytest.param("?id=%3Cb%3E", page_module.NO_JOB, id="markup"),
    pytest.param("", page_module.NO_JOB, id="no id"),
])
def test_a_job_id_not_in_the_list_goes_back_to_the_list_with_why(web, asked, why):  # noqa: F811
    client, state, *_ = web
    login(client)
    for i in range(21):  # 21 runs: the first is pruned
        state.store.add_line_run("pass", time.time() - 3000 + i * 60, "Success", total=1)
    gone = client.get(f"{JOB_PAGE}{asked}")
    assert gone.status_code == 303 and gone.headers["location"] == LOCATION
    shown = page(client)
    assert why in status_box(shown)
    assert client.get(f"{JOB_PAGE}?id=2").status_code == 200 and client.get(f"{JOB_PAGE}?id=22").status_code == 200


def test_no_page_names_a_label_a_copy_name_or_a_service_name_whatever_the_holds_and_errors(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    for number in (X, Y):
        state.store.set_label(number, NAME)
    now = time.time()
    holds = stale_and_kept_extra_holds()
    state.store.set_line_last_pass(linejob.pass_summary(at=now - 60, seconds=12.0, report=None, holds=holds,
                                                         waiting=2))
    fault = linejob.fault_hold(lineapply.ItemResult(lineapply.WriteItem(lineapply.PHONE_WRITE, device=SEP[5]),
                                                    lineapply.FAULT, detail=f"duplicate value '{NAME}' here"))
    state.store.add_line_hold(**linejob.line_hold_fields(fault), now=now - 30)
    state.store.set_line_error(linejob.error_words(soap.CucmFault(f"Item not valid: '{COPY}'")), now=now - 10)
    state.store.stop_line_job(LINE_BY_PDM, linejob.fault_brake(state.store.line_holds() * 3), now=now - 5)
    state.store.add_line_run("pass", now - 60, "Braked", processed=1, failed=1, total=9,
                             run_file="20261130T100412Z-job.json")  # Job 1, braked during it: its page says why
    run(state.reload_line_state())
    for path in (PAGE, f"{JOB_PAGE}?id=1", f"{JOB_PAGE}?id=2"):
        assert no_private_name(page(client, path)), path
    assert "Job 1 ended Braked: the job stopped itself during this run (a brake): " in status_box(
        page(client, f"{JOB_PAGE}?id=1"))
    shown = page(client, f"{JOB_PAGE}?id=2")  # the job not executed yet: what it will meet
    held = " ".join(lines_of(shown, "Held Items"))
    assert "stale copy of service 88888888: Update Subscriptions on it in CUCM first" in held
    assert f"service {U6[:8]}: a second service of Cisco PDM's for {Y}, kept" in held
    assert f"its service {U7[:8]} points to another host" in held
    assert f"{SEP[5]}: its write got a SOAP fault (duplicate value)" in held
    assert "CucmFault: Item not valid" in fieldset(shown, "Last Error")


def stale_and_kept_extra_holds():
    """A stale copy, an extra service kept for its Service URL buttons, a number on another host and
    waiting removals, on services named after a label (tests/test_linejob.py's scene)."""
    other = line_service_url("http://other.example.net/pdm", X)
    services = build_services(
        [own_row(U5, Y, NAME), own_row(U6, Y, NAME), own_row(U7, X, NAME) | {"url": other}],
        [own_sub(U5, SEP[1], Y, NAME), own_sub(U5, SEP[2], Y, NAME), own_sub(U5, SEP[2], Y, NAME, button="2"),
         own_sub(U6, SEP[1], Y, NAME, button="3"), own_sub(U6, SEP[3], Y, NAME), own_sub(U7, SEP[4], X, NAME)], now=0)
    plan = plan_of([*on(SEP[1], Y), *on(SEP[2], Y), *on(SEP[4], X)], services, {Y: NAME, X: NAME})
    assert plan.kept_extras and plan.other_host
    stale = lineapply.stale_hold(SEP[1], PhoneEntry(U8, NAME, COPY, "http://old.example/x", 0), {U8: None})
    waiting = [w.hold for w in linejob.waiting_removals(plan, Sightings())]
    return [*linejob.kept_extra_holds(plan), *linejob.other_host_holds(plan), *waiting, stale]


def test_held_items_list_the_phone_held_after_n_writes_first_with_more_than_20_cucm_holds(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    now = time.time()
    profiles = [Hold(PROFILE, "a device profile: held (its Extension Mobility users' phones are not written)",
                     device=f"UDP{i:03d}") for i in range(30)]
    profiles.append(Hold(lineapply.LEFT_OUT, lineapply.LEFT_OUT_REASON, device=SEP[3]))
    state.store.set_line_last_pass(linejob.pass_summary(at=now - 60, seconds=5.0, report=None, holds=profiles,
                                                         waiting=0))
    limited = Hold(LIMIT, linejob.limit_reason(2), device=SEP[9])
    state.store.add_line_hold(**linejob.line_hold_fields(limited), now=now - 3600)
    lines = lines_of(page(client, NEXT_PAGE), "Held Items")
    assert lines[0] == ("Until the next Start: 1 (1 written 2 times in 24 hours); removals waiting: 0; this pass: 0; "
                        "CUCM's: 30 (30 device profile); left out on Phone Settings: 1")
    assert lines[1].startswith(f"{SEP[9]}: written 2 times in 24 hours (the limit on System > Phone Settings)")
    assert len(lines) == 1 + 20 + 1 and all(line.startswith("UDP") for line in lines[2:21])
    assert lines[2].startswith("UDP000: ") and lines[20].startswith("UDP018: ")  # by device within the kind
    assert lines[-1] == "and 12 more, counted by kind on the first line"


def test_phones_written_in_24_hours_are_the_jobs_newest_first_20_at_most(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    now = time.time()
    for i in range(25):
        row = state.store.record_line_write(JOB, lineapply.PHONE_WRITE, device=SEP[i], now=now - 3600 + i * 60)
        state.store.settle_line_write(row, lineapply.DONE)
    row = state.store.record_line_write(JOB, lineapply.PHONE_WRITE, device=SEP[0], now=now - 120)
    state.store.settle_line_write(row, lineapply.DONE)
    cli = state.store.record_line_write("command line (root)", lineapply.PHONE_WRITE, device=SEP[60], now=now - 60)
    state.store.settle_line_write(cli, lineapply.DONE)
    shown = page(client, NEXT_PAGE)
    lines = lines_of(shown, "Phones Written in 24 Hours")
    assert lines[0] == "25 phones" and len(lines) == 1 + 20 + 1 and lines[-1] == "and 5 more"
    assert lines[1].startswith(f"{SEP[0]}: 2 job writes, the last on ")
    assert lines[2].startswith(f"{SEP[24]}: 1 job write, the last on ") and lines[20].startswith(f"{SEP[6]}: ")
    assert SEP[60] not in shown  # a command-line write counts for the spacing only


# ----- The Status box (3.19) -----


def test_a_brake_shows_in_both_status_boxes_with_its_reason_and_the_other_pages_point_here(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    state.store.stop_line_job(LINE_BY_PDM, REASON, now=time.time() - 600)
    run(state.reload_line_state())
    for path in (PAGE, NEXT_PAGE):
        shown = page(client, path)
        assert re.search(rf'ci-warning"></span></td><td>Stopped by Cisco PDM on [^<]*: {re.escape(REASON)}\.</td>',
                         shown), path
        assert "See System > Directory Sync Jobs" not in shown  # the other pages' warning: here, said once
    other = text(client.get("/ui/n/"))
    assert "Directory sync stopped by Cisco PDM" in other
    assert f"{REASON}. See System > Directory Sync Jobs (Find and List Jobs), then Start Processing." in other


def test_an_admins_stop_or_a_stop_from_the_command_line_is_no_warning(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    state.store.start_line_job(ADMIN, "here")
    state.store.stop_line_job("command line (root)")
    shown = page(client)
    box = shown[shown.index('<fieldset class="status">'):]
    assert "ci-warning" not in box[:box.index("</fieldset>")]
    assert job_row(shown)[2:] == ["", "", "Directory sync pass", "Hold", ""]  # on hold: nothing queued


def test_a_stop_or_a_brake_this_process_could_not_store_shows_and_stop_processing_stores_it(web,  # noqa: F811
                                                                                           monkeypatch):
    client, state, _, admin = web
    login(client)
    state.store.start_line_job(ADMIN, "here")
    job = state.line_services()
    monkeypatch.setattr(state.store, "stop_line_job", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    run(job.brake(REASON))
    monkeypatch.undo()
    shown = page(client)
    assert f": {REASON}. In this process only: the database still says Started." in status_box(shown)
    assert "Stop Processing" in toolbar(shown) and job_row(shown)[5] == "Hold"
    post(client, admin, action="stop")
    assert not state.store.line_job().started


def test_the_status_box_tells_of_a_model_to_check_and_of_a_write_a_restart_cut(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    state.store.add_line_hold(store.LINE_HOLD_MODEL, "first phone written: SEP000000000005; check its screen, "
                              "then Start (the rest of the model waits until then)", model="Cisco 7925",
                              protocol="SCCP")
    state.store.start_line_job(ADMIN, "here")
    state.store.add_line_hold(store.LINE_HOLD_MODEL, "first phone written: SEP000000000005; check its screen, "
                              "then Start (the rest of the model waits until then)", model="Cisco 7925",
                              protocol="SCCP")
    state.store.record_line_write(JOB, lineapply.PHONE_WRITE, device=SEP[8], in_flight=True)
    for path in (PAGE, NEXT_PAGE):
        box = status_box(page(client, path))
        assert "Cisco 7925 SCCP: first phone written: SEP000000000005; check its screen, then Start" in box
        assert f"A write that a restart of Cisco PDM cut is not settled yet ({SEP[8]}, " in box
        assert f"{linejob.SETTLED_AT_START}." in box


def test_a_state_that_cannot_be_read_offers_stop_processing_and_lists_no_job(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    login(client)
    state.store.stop_line_job(LINE_BY_PDM, REASON)
    state.store.add_line_run("pass", time.time() - 60, "Braked", total=1)
    run(state.reload_line_state())

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(state.store, "line_job", broken)
    shown = page(client)
    box = status_box(shown)
    assert ("The job's state cannot be read from the database (OperationalError: database is locked): Start "
            "Processing and Activate Selected are refused; Stop Processing stops the job in this process.") in box
    assert box.count(REASON) == 1  # the brake last read, said once
    assert "Stop Processing" in toolbar(shown) and job_rows(shown) == []  # nothing read: nothing listed
    assert '<span class="tt-item">(0)</span>' in shown and "0 records found" in box
    for path in (f"{JOB_PAGE}?id=1", f"{JOB_PAGE}?id=2"):  # back to the list, which says why
        assert client.get(path).headers["location"] == LOCATION
        assert page_module.JOB_UNREADABLE in status_box(page(client))
    post(client, admin, action="activate", job="2")
    assert "Start Processing and Activate Selected are refused" in status_box(page(client))


# ----- The actions: the guards -----


@pytest.mark.parametrize("action", ["start", "stop", "activate"])
def test_the_actions_refuse_another_origin_a_wrong_csrf_token_and_a_form_used_twice(web, action):  # noqa: F811
    client, state, _, admin = web
    login(client)
    runnable(state)
    if action == "stop":
        state.store.start_line_job(ADMIN, "here")
    before = state.store.line_job()
    data = {"action": action, "job": "1"}
    other = client.post(PAGE, data={"csrf": csrf_of(admin), "form": new_form(admin), **data},
                        headers={"Origin": "https://evil.example"})
    assert other.status_code == 403
    forged = client.post(PAGE, data={"csrf": "x", "form": new_form(admin), **data}, headers=ORIGIN)
    assert forged.status_code == 403
    assert client.post(PAGE, data=data, headers=ORIGIN).status_code == 403
    token = new_form(admin)
    client.post(PAGE, data={"csrf": csrf_of(admin), "form": token, "action": "nothing"}, headers=ORIGIN)
    again = client.post(PAGE, data={"csrf": csrf_of(admin), "form": token, **data}, headers=ORIGIN)
    assert again.status_code == 303 and again.headers["location"] == LOCATION  # used: nothing done
    assert state.store.line_job() == before
    assert state.line_job is None or not (state.line_job.halted or state.line_job.wake.is_set())


@pytest.mark.parametrize("action", ["start", "stop", "activate"])
def test_the_actions_are_for_admins_only(web, action):  # noqa: F811
    client, state, _, admin = web
    runnable(state)
    if action == "stop":
        state.store.start_line_job(ADMIN, "here")
    before = state.store.line_job()
    # Without a session: to the login page, nothing done.
    assert client.post(PAGE, data={"action": action, "job": "1"}, headers=ORIGIN).headers["location"] == (
        f"{BASE}/login")
    login(client)
    csrf, token = csrf_of(admin), new_form(admin)
    set_admins(state, end=[])  # no longer an admin in CUCM
    refused = client.post(PAGE, data={"csrf": csrf, "form": token, "action": action, "job": "1"}, headers=ORIGIN)
    assert refused.headers["location"] == f"{BASE}/login?ended=1"
    assert state.store.line_job() == before
    assert state.line_job is None or not (state.line_job.halted or state.line_job.wake.is_set())


def test_a_user_id_named_as_cisco_pdm_names_itself_is_refused(web):  # noqa: F811
    client, state, _, admin = web
    runnable(state)
    admin.axl_login.passwords["install"] = "axl-secret"
    set_admins(state, app=[{"userid": "install", "groupname": SUPER}])
    assert login(client, "install", "axl-secret").status_code == 303
    for action in ("start", "stop", "activate"):
        assert post(client, admin, action=action, job="1").headers["location"] == LOCATION
        assert "Your user ID install is a name Cisco PDM gives itself on this page" in page(client)
    found = state.store.line_job()
    assert (found.state, found.changed_by, found.activated_by) == (store.LINE_STOPPED, LINE_BY_INSTALL, None)
    assert state.line_job is None or not state.line_job.halted


# ----- Start Processing and Stop Processing: one click each -----


def test_start_processing_starts_the_job_in_one_click_and_stop_processing_stops_it(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    runnable(state)
    state.store.add_line_hold(store.LINE_HOLD_LIMIT, linejob.limit_reason(2), device=SEP[50])
    done = post(client, admin, action="start")
    assert done.status_code == 303 and done.headers["location"] == LOCATION  # no confirmation page
    found = state.store.line_job()
    assert (found.state, found.changed_by, found.installation) == (store.LINE_STARTED, ADMIN,
                                                                   state.line_installation())
    assert state.store.line_holds() == [] and state.line_services().wake.is_set()
    shown = page(client)
    assert (f"Processing started by {ADMIN}: Cisco PDM syncs the line directories to CUCM by itself again, every 10 "
            "minutes; the first pass begins now.") in status_box(shown)
    assert job_row(shown)[5:] == ["Pending", ""] and "Stop Processing" in toolbar(shown)
    post(client, admin, action="start")  # a double submit, or a page shown before
    assert f"Processing is already started (by {ADMIN}, " in page(client)
    # Stop Processing: at once, in this process and in the database.
    job = state.line_services()
    job.running, job.writing = True, "SEP000000000007"
    assert post(client, admin, action="stop").headers["location"] == LOCATION
    found = state.store.line_job()
    assert (found.state, found.changed_by, found.braked) == (store.LINE_STOPPED, ADMIN, False) and job.halted
    box = status_box(page(client))
    assert f"Processing stopped by {ADMIN}: nothing more is written to CUCM until Start Processing." in box
    assert box.count("The pass in progress ends after SEP000000000007") == 1
    job.running = False
    post(client, admin, action="stop")
    assert "Processing is already stopped: nothing was changed." in page(client)
    assert state.store.line_job().changed_at == found.changed_at


def test_start_processing_is_refused_with_its_reason(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    post(client, admin, action="start")  # no AXL here
    assert "Cisco PDM has no AXL or RisPort access to CUCM: the job was not started." in page(client)
    runnable(state)
    job = state.line_services()
    job.running, job.writing = True, "SEP000000000003"
    post(client, admin, action="start")
    assert "The pass in progress ends after SEP000000000003: Start again in a moment." in page(client)
    job.running = False
    lock = FileLock(lock_path(state.store.path))
    lock.acquire()
    try:
        post(client, admin, action="start")
        assert "A command-line run is writing: the job was not started." in page(client)
    finally:
        lock.release()
    assert not state.store.line_job().started
    # A brake: Start Processing lifts it, in one click (it is shown in the Status box).
    state.store.stop_line_job(LINE_BY_PDM, REASON)
    run(state.reload_line_state())
    post(client, admin, action="start")
    found = state.store.line_job()
    assert found.started and not found.braked and state.line_brake() is None


# ----- Activate Selected: one pass now -----


def test_activate_selected_needs_the_job_checked(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    runnable(state)
    before = state.store.line_job()
    assert post(client, admin, action="activate").headers["location"] == LOCATION
    assert page_module.NOTHING_SELECTED in status_box(page(client))
    post(client, admin, action="activate", job=["x", "-1", ""])  # no Job Id: nothing checked
    assert page_module.NOTHING_SELECTED in status_box(page(client))
    assert state.store.line_job() == before and not state.line_services().wake.is_set()


def test_activate_selected_runs_the_job_not_executed_yet_only_never_an_executed_one(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    runnable(state)
    for i in range(2):  # Jobs 1 and 2 have run; the job not executed yet is Job 3
        state.store.add_line_run("pass", time.time() - 600 + i * 60, "Success", total=1)
    before = state.store.line_job()
    # Executed runs checked alone (or a list shown before a run ended: its first row has run since).
    assert post(client, admin, action="activate", job=["1", "2"]).headers["location"] == LOCATION
    assert ("Only the job not executed yet can be activated (Job 3, the first row): the jobs checked have run "
            "already. Nothing was run.") in status_box(page(client))
    assert state.store.line_job() == before and not state.line_services().wake.is_set()
    # The first row checked, with executed ones (Select All): that pass runs; the others are left as they are.
    post(client, admin, action="activate", job=["3", "2", "1"])
    found = state.store.line_job()
    assert (found.state, found.activated_by) == (store.LINE_STOPPED, ADMIN) and found.run_once_at is not None
    assert state.line_services().wake.is_set() and len(state.store.line_runs()) == 2
    shown = page(client)
    assert (f"Job 3 activated by {ADMIN}: one pass begins now; then the job stays on hold (Start Processing writes "
            "every 10 minutes).") in status_box(shown)
    assert job_row(shown)[1] == f'<a href="{BASE}/line-services/job?id=3">3</a>' and job_row(shown)[5] == "Pending"


def test_activate_selected_on_hold_asks_one_pass_and_the_job_stays_on_hold(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    runnable(state)
    state.store.start_line_job(ADMIN, "here")
    post(client, admin, action="stop")  # Stop Processing: halted in this process
    job = state.line_services()
    assert job.halted
    assert post(client, admin, action="activate", job="1").headers["location"] == LOCATION
    found = state.store.line_job()
    assert (found.state, found.activated_by) == (store.LINE_STOPPED, ADMIN) and found.run_once_at is not None
    assert job.wake.is_set() and not job.halted and job.asked_by == ADMIN  # the loop runs it at once
    shown = page(client)
    box = status_box(shown)
    assert (f"Job 1 activated by {ADMIN}: one pass begins now; then the job stays on hold (Start Processing writes "
            "every 10 minutes).") in box
    assert re.search(r"A pass asked by Activate Selected at [-\d ]*\d\d:\d\d begins in a moment\.", box)
    assert job_row(shown)[5] == "Pending" and "Stop Processing" in toolbar(shown)
    assert re.fullmatch(LONG, job_row(shown)[2])
    # Asked once: a second Activate Selected before it ended runs nothing more.
    job.wake.clear()
    post(client, admin, action="activate", job="1")
    assert ("A pass asked by Activate Selected has not ended yet: no other pass was run." in status_box(page(client)))
    assert not job.wake.is_set()
    # Stop Processing ends it before it ran: on hold, nothing asked.
    post(client, admin, action="stop")
    found = state.store.line_job()
    assert (found.run_once_at, found.changed_by) == (None, ADMIN) and job.halted
    assert job_row(page(client))[5] == "Hold"


def test_activate_selected_while_enabled_brings_the_next_pass_forward(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    runnable(state)
    post(client, admin, action="start")
    job = state.line_services()
    job.wake.clear()
    state.store._db.execute("UPDATE line_job SET started_at = started_at - 7200")  # started 2 hours ago
    started = state.store.line_job().started_at
    before = dict(details_of(page(client, NEXT_PAGE)))
    assert before["Frequency"] == "Every 10 minutes"  # the job's own pass, submitted by the Start
    assert (before["Submit Date Time"], before["Last Modified By"]) == (admin._short_time(started), "")
    post(client, admin, action="activate", job="1")
    found = state.store.line_job()
    assert found.started and found.run_once_at is None and found.activated_by == ADMIN and job.wake.is_set()
    assert f"Job 1 activated by {ADMIN}: the next pass begins now." in status_box(page(client))
    # The pass brought forward is run once, submitted when asked, as its row will say once it ran:
    # waiting, running, and ending after a Stop.
    values = dict(details_of(page(client, NEXT_PAGE)))
    assert (values["Job Status"], values["Frequency"], values["Last Modified By"]) == ("Pending", "Once", "")
    assert values["Submit Date Time"] == admin._short_time(found.activated_at) != before["Submit Date Time"]
    assert job_row(page(client))[5:] == ["Pending", ""]
    job.asked_by, job.running = None, True  # its turn began: the pass's note says who asked it
    job._note = linejob.PassNote(time.time(), who=ADMIN)
    state.store.line_pass_began(time.time())
    values = dict(details_of(page(client, NEXT_PAGE)))
    assert (values["Job Status"], values["Frequency"], values["Last Modified By"]) == ("Processing", "Once", "")
    assert values["Submit Date Time"] == admin._short_time(found.activated_at)
    post(client, admin, action="stop")
    values = dict(details_of(page(client, NEXT_PAGE)))
    assert (values["Job Status"], values["Frequency"], values["Last Modified By"]) == ("Stop Requested", "Once", "")
    job._note = linejob.PassNote(time.time())  # a pass of the job by itself: submitted when scheduled, at the Start
    values = dict(details_of(page(client, NEXT_PAGE)))
    assert (values["Frequency"], values["Submit Date Time"]) == ("Every 10 minutes", admin._short_time(started))


@pytest.mark.parametrize("arrange, refusal", [
    pytest.param(lambda s: None, linejob.RUN_NO_CUCM, id="no CUCM"),
    pytest.param(lambda s: (runnable(s), s.store.stop_line_job(LINE_BY_PDM, REASON)), linejob.RUN_BRAKED,
                 id="a brake stored"),
    pytest.param(lambda s: (runnable(s), s.store.stop_line_job(LINE_BY_INSTALL, linejob.MOVED)), linejob.RUN_REASON,
                 id="the installation check"),
    pytest.param(lambda s: (runnable(s), setattr(s.line_services(), "running", True)),
                 "the pass in progress ends in a moment: no other pass was run", id="a pass running"),
])
def test_activate_selected_is_refused_with_its_reason_and_runs_nothing(web, arrange, refusal):  # noqa: F811
    client, state, _, admin = web
    login(client)
    arrange(state)
    before = state.store.line_job()
    post(client, admin, action="activate", job="1")
    assert page_module._sentence(refusal) in status_box(page(client))
    found = state.store.line_job()
    assert (found.run_once_at, found.activated_by) == (before.run_once_at, before.activated_by) == (None, None)
    assert not state.line_services().wake.is_set()


def test_activate_selected_is_refused_while_a_brake_holds_here_or_a_command_line_run_writes(web,  # noqa: F811
                                                                                         monkeypatch):
    client, state, _, admin = web
    login(client)
    runnable(state)
    lock = FileLock(lock_path(state.store.path))
    lock.acquire()
    try:
        post(client, admin, action="activate", job="1")
        assert "A command-line run is writing: no pass was run." in status_box(page(client))
    finally:
        lock.release()
    job = state.line_services()
    monkeypatch.setattr(state.store, "stop_line_job", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    run(job.brake(REASON))  # this process's alone: it could not be stored
    monkeypatch.undo()
    job.wake.clear()
    post(client, admin, action="activate", job="1")
    assert page_module._sentence(linejob.RUN_BRAKED) in status_box(page(client))
    assert state.store.line_job().run_once_at is None and not job.wake.is_set() and job.halted


def test_in_setup_mode_both_pages_go_to_the_wizard(tmp_path):
    from starlette.testclient import TestClient

    from ciscopdm.server import create_app
    from tests.test_phone import make_state
    from tests.test_web import make_admin

    state = make_state(tmp_path, socket=True)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    state.setup_mode = True
    client = TestClient(create_app(state, run_jobs=False, admin=make_admin(state)), base_url="https://testserver",
                        headers={"X-Cisco-Pdm-Https": "1"}, follow_redirects=False)
    try:
        for path in (PAGE, NEXT_PAGE):
            assert client.get(path).headers["location"] == f"{BASE}/setup"
        assert client.post(PAGE, data={"action": "start"}, headers=ORIGIN).headers["location"] == f"{BASE}/setup"
    finally:
        state.store.close()


# ----- Submit Date Time as CUCM's, the Last User of the job not executed yet, the interval, the long times -----


def test_the_long_times_are_in_cucms_order_in_24_hour_time_with_the_month_in_english(web):  # noqa: F811
    """CUCM's Find and List Jobs writes "30 novembre 2026 17:16:43 CET" (measured): the same order and
    24-hour time, the month in English. A job's page keeps CUCM's "11/30/2026 17:16:43"."""
    client, state, _, admin = web
    admin._tz = timezone(timedelta(hours=1), "CET")
    at = datetime(2026, 11, 30, 16, 16, 43, tzinfo=UTC).timestamp()
    assert admin._long_time(at) == "30 November 2026 17:16:43 CET"
    assert admin._short_time(at) == "11/30/2026 17:16:43"
    assert admin._long_time(datetime(2026, 12, 1, 23, 5, 9, tzinfo=UTC).timestamp()) == "2 December 2026 00:05:09 CET"
    assert admin._long_time(datetime(2026, 1, 1, 11, 0, 0, tzinfo=UTC).timestamp()) == "1 January 2026 12:00:00 CET"
    assert admin._long_time(None) == ""
    admin._tz = timezone(timedelta(hours=2), "CEST")  # CUCM's measured row: "7 mai 2023 17:57:21 CEST"
    assert admin._long_time(datetime(2023, 5, 7, 15, 57, 21, tzinfo=UTC).timestamp()) == "7 May 2023 17:57:21 CEST"
    admin._tz = timezone(timedelta(hours=1), "CET")
    login(client)
    state.store.add_line_run("pass", at, "Success", total=1, ended=at + 10, submitted=at - 600)
    shown = page(client)
    assert re.search(r"Server Date and Time: <b>\d{1,2} [A-Z][a-z]+ \d{4} \d\d:\d\d:\d\d CET</b>", shown)
    assert job_rows(shown)[1][2:4] == ["30 November 2026 17:16:43 CET", "30 November 2026 17:06:43 CET"]
    assert not re.search(r"\d [AP]M ", status_box(shown) + " ".join(" ".join(row) for row in job_rows(shown)))
    values = dict(details_of(page(client, f"{JOB_PAGE}?id=1")))
    assert (values["Scheduled Date Time"], values["Submit Date Time"], values["Job End Time"]) == (
        "11/30/2026 17:16:43", "11/30/2026 17:06:43", "11/30/2026 17:16:53")
    assert results(page(client, f"{JOB_PAGE}?id=1"))[0][0] == "11/30/2026 17:16:43"  # launched: when it ran


def test_each_executed_job_shows_when_it_was_submitted_and_one_stored_before_its_launch(web):  # noqa: F811
    """An executed job's Submit Date Time is the one its run stored (a pass of the job by itself: when it
    was scheduled; one asked by Activate Selected: when it was asked; a command-line run: when the
    command started; a write settled: when Cisco PDM started), its Scheduled Date Time its launch; a
    run stored before migration 18 has no submit time: its launch shows."""
    client, state, _, admin = web
    login(client)
    now = time.time()
    runs = [  # kind, launched, submitted, who
        ("pass", now - 5000, None, None),  # stored before migration 18
        ("pass", now - 4000, now - 4600, None),  # scheduled at the end of the pass before
        ("pass", now - 3000, now - 3002, ADMIN),  # asked by Activate Selected
        ("apply", now - 2000, now - 2040, "root"),  # the command started 40 s before its writes
        ("settle", now - 1000, now - 1020, None),  # Cisco PDM started
    ]
    for kind, launched, submitted, who in runs:
        state.store.add_line_run(kind, launched, "Success", total=1, who=who, ended=launched + 5, submitted=submitted)
    rows = job_rows(page(client))
    assert [row[2:4] for row in rows[1:]] == [
        [admin._long_time(launched), admin._long_time(launched if submitted is None else submitted)]
        for _, launched, submitted, _ in reversed(runs)]
    assert [row[6] for row in rows] == ["", LINE_BY_PDM, "command line (root)", ADMIN, LINE_BY_PDM, LINE_BY_PDM]
    for job, (_, launched, submitted, _) in enumerate(runs, start=1):
        shown = page(client, f"{JOB_PAGE}?id={job}")
        values = dict(details_of(shown))
        assert (values["Scheduled Date Time"], values["Submit Date Time"]) == (
            admin._short_time(launched), admin._short_time(launched if submitted is None else submitted)), job
        assert results(shown)[0][0] == admin._short_time(launched)


def test_the_job_not_executed_yet_is_submitted_when_it_was_queued_and_has_no_last_user(web):  # noqa: F811
    """The row not executed yet, whatever its status, has no Last User until it ran (the user's choice).
    Submitted: a write a restart cut, being settled, when Cisco PDM started; on hold with no pass
    asked, nothing is queued: no time."""
    client, state, _, admin = web
    login(client)
    runnable(state)
    state.store.start_line_job(ADMIN, "here")
    state.store.stop_line_job("command line (root)")  # on hold, stopped from the command line
    assert job_row(page(client))[2:] == ["", "", "Directory sync pass", "Hold", ""]
    job = state.line_services()
    assert job.service_started == state.started_at  # when this service started
    job.service_started = time.time() - 30
    job.running = job.settling = True
    job.writing = SEP[3]
    row = job_row(page(client))
    assert row[3:] == [admin._long_time(job.service_started), "Directory sync: a write cut by a restart, settled",
                       "Processing", ""]
    values = dict(details_of(page(client, NEXT_PAGE)))
    assert (values["Submit Date Time"], values["Frequency"], values["Last Modified By"]) == (
        admin._short_time(job.service_started), "Once", "")


@pytest.mark.parametrize("minutes, frequency, every", [
    (1, "Every 1 minute", "every 1 minute"), (5, "Every 5 minutes", "every 5 minutes"),
    (60, "Every 60 minutes", "every 60 minutes")])
def test_the_frequency_and_the_texts_follow_the_directory_sync_interval(web, minutes, frequency,  # noqa: F811
                                                                         every):
    """phones.line_sync_minutes as the running service has it: the Frequency of the job's own passes
    (the next one and those executed), and what Start Processing and Activate Selected say."""
    client, state, _, admin = web
    login(client)
    runnable(state)
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, line_sync_minutes=minutes))
    state.store.add_line_run("pass", time.time() - 60, "Success", total=1)  # Job 1: a pass of the job by itself
    post(client, admin, action="start")
    assert (f"Processing started by {ADMIN}: Cisco PDM syncs the line directories to CUCM by itself again, {every}; "
            "the first pass begins now.") in status_box(page(client))
    assert state.line_services().interval == minutes * 60
    for job in (1, 2):
        assert dict(details_of(page(client, f"{JOB_PAGE}?id={job}")))["Frequency"] == frequency, job
    post(client, admin, action="stop")
    post(client, admin, action="activate", job="2")
    assert (f"Job 2 activated by {ADMIN}: one pass begins now; then the job stays on hold (Start Processing writes "
            f"{every}).") in status_box(page(client))
    assert page_module.frequency(minutes) == frequency and page_module.every(minutes) == every


# ----- The icons: ccmadmin's theme, public -----


def test_the_toolbars_icons_are_ccmadmins_public_theme_and_serviceabilitys_are_gone():
    # CUCM's images are cisco-apps' copies of the publisher's public files (ccmadmin's theme VtgBlaf for
    # these four), served by Apache: web/theme.py lists the ones the pages use.
    for name in ("RowSelectAll24.gif", "Unlock24.gif", "Play24.gif", "Stop24.gif"):
        assert name in theme.IMAGES
    for gone in ("Start24T.gif", "Start24TD.gif", "Stop24T.gif", "Stop24TD.gif", "Refresh24.gif", "Information16.gif"):
        assert gone not in theme.IMAGES
    css = (theme.__file__.rsplit("theme.py", 1)[0] + "static/cisco-pdm.css")
    with open(css, encoding="utf-8") as found:
        sheet = found.read()
    for cls, name in (("selectall", "RowSelectAll24"), ("activate", "Unlock24"),
                      ("start-processing", "Play24"), ("stop-processing", "Stop24")):
        assert f'.ci-{cls} {{ background-image: url("cucm/{name}.gif"); }}' in sheet
    assert ".cc-" not in sheet and "Start24T" not in sheet
    # Job Results' grid, as measured: th 9.6px bold on #b5bdd7, centered.
    assert "background: #b5bdd7;" in sheet and "font: bold 9.6px Verdana, Geneva, sans-serif;" in sheet
