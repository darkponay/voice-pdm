"""The settings pages (System > CUCM Settings, Phone Settings, Configuration Site Access): every
setting of config.PAGE_SETTINGS with its value and its origin (“database” or “default”), checked
as at start, CUCM's connection tested live and the admin groups read live before anything is
saved, only what changed written, “Revert to the Default Value”, a page saved over newer settings
refused (409), and “Restart Cisco PDM to Apply”. CUCM's password is write-only: every response and
log record is searched for it."""

from __future__ import annotations

import html
import logging
import re
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from ciscopdm import cli
from ciscopdm.config import PAGE_SETTINGS
from ciscopdm.server import State, create_app
from ciscopdm.store import Store
from ciscopdm.web import certs, settings
from ciscopdm.web.sessions import API_USER_FAILURES
from ciscopdm.web.views import COOKIE, AdminViews
from tests.test_setup_web import (
    API_USER,
    BASE,
    CA,
    LEAF,
    LEAF_SHA256,
    ORIGIN,
    OTHER_PASSWORD,
    PASSWORD,
    PUBLISHER,
    SUPER,
    FakeCucm,
    der,
    status_box,
    text_of,
    under_a_field,
    words,
)
from tests.test_web import FakeAxlLogin, FakeUds, set_admins

OLD = "2026-01-01T00:00:00+00:00"  # "a while ago": before the service started


class RowsAxl:
    """The service's own AXL client as the admin reads use it (FakeCucm's rows, by group)."""

    def __init__(self, cucm: FakeCucm):
        self.cucm = cucm
        self.queries = []

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.queries.append(query)
        return self.cucm.rows_for(query)

    async def aclose(self):
        pass


# What the setup wizard saved (with CUCM's password): the other settings have their default.
SET_UP = {"cucm.publisher": PUBLISHER, "cucm.api_user": API_USER, "phones.language": "fr",
          "web.phone_base_url": "http://svc.example.test/pdm"}
SETUP_BY = "setup (192.0.2.1)"


def config_file(tmp_path):
    """The bootstrap file, as the installer writes it."""
    path = tmp_path / "config.toml"
    path.write_text(f"""
[web]
admin_base_url = "{BASE}"
listen_socket = "/run/cisco-pdm/http.sock"
[database]
path = "{(tmp_path / 'cisco-pdm.db').as_posix()}"
""", encoding="utf-8")
    return path


def without(*keys):
    """SET_UP without these settings."""
    return {k: v for k, v in SET_UP.items() if k not in keys}


@pytest.fixture
def site(tmp_path, monkeypatch, caplog):
    """Cisco PDM, configured by the setup wizard (its settings and CUCM's password in the
    database), and gbernard logged in. Every response is kept, and searched for the passwords
    at the end."""
    caplog.set_level(logging.DEBUG)
    path = config_file(tmp_path)
    store = Store(tmp_path / "cisco-pdm.db")
    store.set_settings(SET_UP, by=SETUP_BY, secrets={"cucm_password": PASSWORD})
    with store._write(bump=False) as db:
        db.execute("UPDATE secret SET set_at = ?", (OLD,))
        db.execute("UPDATE setting SET set_at = ?", (OLD,))
    cfg = cli.effective_config(path)
    state = State(cfg, store=store)
    cucm = FakeCucm().install(monkeypatch)
    state.axl = RowsAxl(cucm)
    set_admins(state)
    restarts = []
    state.on_restart = lambda: restarts.append(True)

    async def no_wait(seconds):
        pass

    admin = AdminViews(state, FakeUds(), FakeAxlLogin(), sleep=no_wait)
    client = TestClient(create_app(state, run_jobs=False, admin=admin), base_url="https://testserver",
                        headers={"X-Cisco-Pdm-Https": "1", "X-Forwarded-For": "192.0.2.10"}, follow_redirects=False)
    seen = []
    real = client.request

    def request(*args, **kwargs):
        response = real(*args, **kwargs)
        seen.append(response)
        return response

    monkeypatch.setattr(client, "request", request)
    assert client.post("/ui/login", data={"username": "gbernard", "password": "secret"}, headers=ORIGIN
                       ).status_code == 303
    yield SimpleNamespace(client=client, state=state, store=store, admin=admin, cucm=cucm, restarts=restarts,
                          path=path)
    assert seen
    for response in seen:
        shown = response.text + "".join(f"{k}: {v}\n" for k, v in response.headers.items())
        assert PASSWORD not in shown and OTHER_PASSWORD not in shown, response.request.url
    records = [r for when in ("setup", "call", "teardown") for r in caplog.get_records(when)]
    for record in records:
        logged = record.getMessage() + repr(record.args) + (record.exc_text or "")
        assert PASSWORD not in logged and OTHER_PASSWORD not in logged, f"a password in a log of {record.name}"
    store.close()


def form_of(response):
    """What a browser would send with “Save”: the page form's fields as shown."""
    page = response.text
    start = page.index('<form method="post" action="')
    start = page.index('id="pageform"', start)
    inner = page[start:page.index("</form>", start)]
    data: dict[str, object] = {}
    for tag in re.findall(r"<input [^>]*>", inner) + re.findall(r'<input [^>]*form="pageform"[^>]*>', page):
        name = re.search(r'name="([^"]+)"', tag)
        if name is None or 'type="checkbox"' in tag and " checked" not in tag:
            continue
        value = re.search(r'value="([^"]*)"', tag)
        data[name.group(1)] = html.unescape(value.group(1)) if value else ""
    for name, options in re.findall(r'<select id="[^"]+" name="([^"]+)" form="pageform"[^>]*>(.*?)</select>', page,
                                    re.S):
        chosen = re.search(r'<option value="([^"]*)" selected>', options)
        data[name] = chosen.group(1) if chosen else re.search(r'<option value="([^"]*)"', options).group(1)
    for name, text in re.findall(r'<textarea id="[^"]+" name="([^"]+)"[^>]*form="pageform"[^>]*>(.*?)</textarea>',
                                 page, re.S):
        data[name] = html.unescape(text)
    data.pop("action", None)
    return data


def save(t, page, **changes):
    """“Save” on a settings page, as shown now, with `changes`."""
    shown = t.client.get(f"/ui/settings/{page}")
    assert shown.status_code == 200
    return t.client.post(f"/ui/settings/{page}/save", data={**form_of(shown), **changes}, headers=ORIGIN)


def menu_of(text):
    return text[text.index('<nav class="menubar"'): text.index("</nav>")]


# ----- the menu and the pages ----------------------------------------------------------------------


def test_the_system_menu_offers_the_three_settings_pages(site):
    page = site.client.get("/ui/n/").text
    menu = menu_of(page)
    assert len(re.findall(r'class="navbutton"', menu)) == 3  # System, Directory, Help
    system = menu[menu.index(">System<"):]
    for path, label in (("/settings/cucm", "CUCM Settings"), ("/settings/phones", "Phone Settings"),
                        ("/settings/access", "Configuration Site Access"), ("/admins", "Administrators"),
                        ("/stalwart/servers", "Stalwart Servers")):
        assert f'<a href="{BASE}{path}">{label}</a>' in system, label
    for target, path in (("settings_cucm", "/settings/cucm"), ("settings_phones", "/settings/phones"),
                         ("settings_access", "/settings/access")):
        assert site.client.get(f"/ui/go?to={target}").headers["location"] == BASE + path


def test_every_setting_is_on_one_page():
    keys = [k for page in settings.PAGES.values() for k in page.keys]
    assert sorted(keys) == sorted(PAGE_SETTINGS) and len(keys) == len(set(keys))


def test_each_page_shows_its_settings_values_and_origins(site):
    cucm = site.client.get("/ui/settings/cucm")
    text = words(cucm)
    assert cucm.status_code == 200 and "CUCM Publisher" in text and "RisPort70 Nodes" in text
    assert f'value="{PUBLISHER}"' in cucm.text
    assert re.search(r"CUCM Publisher .*?Value: database \(set \S+ \S+ \S+ by setup \(192\.0\.2\.1\)\)", text)
    assert re.search(r"AXL Version .*?Value: default", text) and 'value="15.0"' in cucm.text
    assert "Password: set in the database on 2026-01-01" in text and "by setup (192.0.2.1)" in text
    assert "Settings to Apply" not in text  # nothing saved since the start
    phones = words(site.client.get("/ui/settings/phones"))
    assert "Cisco PDM Address for Phones" in phones and "Default Screen Language" in phones
    access = site.client.get("/ui/settings/access")
    assert "Administration Groups" in words(access) and SUPER in access.text
    site.store.set_settings({"phones.language": "en"}, by="dlee")
    again = site.client.get("/ui/settings/phones")
    text = words(again)
    assert re.search(r"Default Screen Language .*?Value: database \(set \S+ \S+ \S+ by dlee\)", text)
    assert "in use until the restart: French" in text  # the running service still has the old value
    assert "Revert to the Default Value (the default: English)" in text
    assert re.search(r'<option value="en" selected>', again.text)
    assert "Saved, not yet applied: Default Screen Language" in text  # and the restart button
    assert 'action="https://testserver/ui/settings/restart"' in again.text


def test_no_value_is_taken_from_the_file(site):
    """The settings come from the database or their default only: no page offers to take
    the file's values, and its old route is gone."""
    for page in ("cucm", "phones", "access"):
        shown = site.client.get(f"/ui/settings/{page}")
        assert "Take Over" not in words(shown) and "from the File" not in words(shown)
        assert site.client.post(f"/ui/settings/{page}/file", data=form_of(shown),
                                headers=ORIGIN).status_code in (404, 405)
    assert set(site.store.setting_info()) == set(SET_UP) and site.restarts == []


# ----- “Save” ---------------------------------------------------------------------------


def test_only_what_changed_is_saved_and_applies_at_the_restart(site, caplog):
    unchanged = save(site, "phones")
    assert unchanged.status_code == 303 and site.store.settings() == SET_UP
    box = status_box(site.client.get("/ui/settings/phones"))
    assert "Update successful" in box and "Nothing changed." in box
    saved = save(site, "phones", **{"phones-language": "en", "phones-dial-format": "prefix"})
    assert saved.status_code == 303 and saved.headers["location"] == BASE + "/settings/phones"
    assert site.store.settings() == {**SET_UP, "phones.language": "en", "phones.dial_format": "prefix"}
    assert {k: v[1] for k, v in site.store.setting_info().items()} == {
        **{k: SETUP_BY for k in SET_UP}, "phones.language": "gbernard", "phones.dial_format": "gbernard"}
    page = site.client.get("/ui/settings/phones")
    assert "Settings saved (2): they will apply when Cisco PDM restarts" in status_box(page)
    assert "Saved, not yet applied: Dial Format, Default Screen Language" in words(page)
    assert site.cucm.requests == []  # nothing that needs CUCM
    assert any("gbernard saved “Phone Settings”: phones.language = 'en'" in r.getMessage()  # logs: English
               for r in caplog.records)
    assert site.state.cfg.phones.language == "fr"  # the running service: until the restart


def test_line_service_writes_per_phone_is_set_on_phone_settings(site):
    """phones.line_writes_per_day: shown after Device Name Prefixes with its default, 1 to 24 only,
    saved, and waiting for “Restart Cisco PDM to Apply” (the running job keeps its value)."""
    page = site.client.get("/ui/settings/phones")
    text = words(page)
    assert ("Device Name Prefixes SEP Value: default " in text
            and "Directory Sync Writes per Phone (24 Hours) Value: default How many times in 24 hours the directory "
                "sync job may write one phone's services." in text)
    assert text.index("Device Name Prefixes") < text.index("Directory Sync Writes") < text.index("Phones Through MRA")
    assert ("Beyond it, the phone is left alone until the next Start Processing on System > Directory Sync Jobs. "
            "From 1 to 24.") in text
    assert re.search(r'<input id="phones-line-writes-per-day" name="phones-line-writes-per-day" type="text" value="2"',
                     page.text)
    for typed in ("0", "25", "twice", "-1", "2.5"):
        refused = save(site, "phones", **{"phones-line-writes-per-day": typed})
        assert refused.status_code == 400 and under_a_field(refused, "A number from 1 to 24."), typed
        assert "Nothing was saved." in status_box(refused)
    assert site.store.settings() == SET_UP
    saved = save(site, "phones", **{"phones-line-writes-per-day": " 24 "})
    assert saved.status_code == 303 and site.store.settings() == {**SET_UP, "phones.line_writes_per_day": 24}
    assert site.store.setting_info()["phones.line_writes_per_day"][1] == "gbernard"
    page = site.client.get("/ui/settings/phones")
    text = words(page)
    assert "Settings saved (1): they will apply when Cisco PDM restarts" in status_box(page)
    assert "Saved, not yet applied: Directory Sync Writes per Phone (24 Hours)" in text
    assert re.search(r"Directory Sync Writes per Phone \(24 Hours\) Value: database \(set \S+ \S+ \S+ by gbernard\); "
                     r"in use until the restart: 2 Revert to the Default Value \(the default: 2\)", text)
    assert 'action="https://testserver/ui/settings/restart"' in page.text
    assert site.state.cfg.phones.line_writes_per_day == 2  # the running service: until the restart
    assert cli.effective_config(site.path).phones.line_writes_per_day == 24  # what the restart starts with
    assert save(site, "phones", **{"phones-line-writes-per-day": "1"}).status_code == 303
    assert site.store.settings()["phones.line_writes_per_day"] == 1
    # Its entry in the page's help, with the page's range and default.
    topic = site.client.get("/ui/help/phone-settings")
    assert "<dt>Directory Sync Writes per Phone (24 Hours)</dt>" in topic.text
    assert ("Directory Sync Writes per Phone (24 Hours) How many times in 24 hours the directory sync job may write "
            "one phone's services (from 1 to 24, 2 by default)." in words(topic))
    assert restart(site, "phones").status_code == 200 and site.restarts == [True]


def test_the_directory_sync_interval_is_set_on_phone_settings(site):
    """phones.line_sync_minutes: shown after Device Name Prefixes, before the two other directory sync
    settings, with its default, 1 to 60 only, saved, and waiting for “Restart Cisco PDM to Apply”
    (the running job keeps its interval). Its help entry says the safety spacings stay."""
    page = site.client.get("/ui/settings/phones")
    text = words(page)
    assert ("Directory Sync Interval (Minutes) Value: default The time between two passes of the directory sync "
            "job (System > Directory Sync Jobs), from the end of one pass to the start of the next. Its safety "
            "spacings stay the same whatever it is: a removal waits for 3 passes at least 10 minutes apart, and two "
            "writes of a phone are at least 60 minutes apart. From 1 to 60." in text)
    assert (text.index("Device Name Prefixes") < text.index("Directory Sync Interval")
            < text.index("Directory Sync Writes") < text.index("Devices Left Out of Directory Sync"))
    assert re.search(r'<input id="phones-line-sync-minutes" name="phones-line-sync-minutes" type="text" value="10"',
                     page.text)
    for typed in ("0", "61", "ten", "-1", "1.5", "600"):
        refused = save(site, "phones", **{"phones-line-sync-minutes": typed})
        assert refused.status_code == 400 and under_a_field(refused, "A number of minutes from 1 to 60."), typed
        assert "Nothing was saved." in status_box(refused)
    assert site.store.settings() == SET_UP
    job = site.state.line_services()  # the running job: its interval as the service started
    saved = save(site, "phones", **{"phones-line-sync-minutes": " 1 "})
    assert saved.status_code == 303 and site.store.settings() == {**SET_UP, "phones.line_sync_minutes": 1}
    assert site.store.setting_info()["phones.line_sync_minutes"][1] == "gbernard"
    page = site.client.get("/ui/settings/phones")
    text = words(page)
    assert "Saved, not yet applied: Directory Sync Interval (Minutes)" in text
    assert re.search(r"Directory Sync Interval \(Minutes\) Value: database \(set \S+ \S+ \S+ by gbernard\); in use "
                     r"until the restart: 10 Revert to the Default Value \(the default: 10\)", text)
    assert site.state.cfg.phones.line_sync_minutes == 10 and job.interval == 600  # until the restart
    assert cli.effective_config(site.path).phones.line_sync_minutes == 1  # what the restart starts with
    assert save(site, "phones", **{"phones-line-sync-minutes": "60"}).status_code == 303
    assert site.store.settings()["phones.line_sync_minutes"] == 60
    # Its entry in the page's help: the range, the default, and the safety spacings that stay.
    topic = words(site.client.get("/ui/help/phone-settings"))
    assert "<dt>Directory Sync Interval (Minutes)</dt>" in site.client.get("/ui/help/phone-settings").text
    assert ("Directory Sync Interval (Minutes) The time between two passes of the directory sync job, from the end "
            "of one pass to the start of the next (from 1 to 60, 10 by default)" in topic)
    for spacing in ("A removal is written only once 3 passes at least 10 minutes apart planned it",
                    "two writes of a phone are at least 60 minutes apart", "a pass ends after 15 minutes",
                    "more than 24 hours old stops", "A new value applies after Restart Cisco PDM to Apply."):
        assert spacing in topic, spacing
    assert restart(site, "phones").status_code == 200 and site.restarts == [True]


def test_devices_left_out_of_line_services_are_set_on_phone_settings(site):
    """phones.line_services_excluded: shown after Directory Sync Writes per Phone, empty by default,
    typed one per line or separated by commas, saved in upper case and once each, a name that is
    not a CUCM device name refused with that name under the field, and applied by “Restart Cisco
    PDM to Apply” (the running service keeps its list)."""
    page = site.client.get("/ui/settings/phones")
    text = words(page)
    assert text.index("Directory Sync Writes") < text.index("Devices Left Out of Directory Sync") < text.index(
        "Phones Through MRA")
    assert ("Devices Left Out of Directory Sync Value: default The CUCM device names that the directory sync never "
            "writes, one per line or separated by commas: their subscriptions stay as they are, so a line "
            "directory's service one of them is subscribed to is not removed. Empty: none." in text)
    assert re.search(r'<textarea id="phones-line-services-excluded" name="phones-line-services-excluded" rows="3" '
                     r'cols="20"[^>]*></textarea>', page.text)
    message = "Device names of 1 to 50 characters, in letters, digits, “.”, “_” and “-” only."
    # A name with a letter outside A-Z is refused as typed, even one that upper() turns into A-Z
    # ("ſ" into "S", "ı" into "I"): it is never saved as another name.
    for typed, bad in (("SEP00CC00000001\nSEP#1", "SEP#1"), ("a" * 51, "A" * 51), ("SEPé1, SEP2", "SEPé1"),
                       ("sep1, ſep00cc00000001", "ſep00cc00000001"), ("ıd", "ıd")):
        refused = save(site, "phones", **{"phones-line-services-excluded": typed})
        assert refused.status_code == 400 and under_a_field(refused, f"“{bad}”: {message}"), typed
        assert "Nothing was saved." in status_box(refused)
    assert site.store.settings() == SET_UP
    saved = save(site, "phones", **{"phones-line-services-excluded": "sep00cc00000001, SEP500000000001\r\n"
                                                                     "SEP00CC00000001;sep500000000002\n\n"})
    assert saved.status_code == 303
    assert site.store.settings() == {**SET_UP, "phones.line_services_excluded": [
        "SEP00CC00000001", "SEP500000000001", "SEP500000000002"]}
    page = site.client.get("/ui/settings/phones")
    text = words(page)
    assert "Saved, not yet applied: Devices Left Out of Directory Sync" in text
    assert re.search(r"Devices Left Out of Directory Sync SEP00CC00000001 SEP500000000001 SEP500000000002 Value: "
                     r"database \(set \S+ \S+ \S+ by gbernard\); in use until the restart: \(empty\) Revert to the "
                     r"Default Value \(the default: \(empty\)\)", text)
    assert "SEP00CC00000001\nSEP500000000001\nSEP500000000002</textarea>" in page.text
    assert site.state.cfg.phones.line_services_excluded == ()  # the running service: until the restart
    assert cli.effective_config(site.path).phones.line_services_excluded == (
        "SEP00CC00000001", "SEP500000000001", "SEP500000000002")  # what the restart starts with
    # Saved again as shown: nothing changed.
    assert save(site, "phones").status_code == 303 and "Nothing changed." in status_box(
        site.client.get("/ui/settings/phones"))
    # Its entry in the page's help.
    topic = site.client.get("/ui/help/phone-settings")
    assert "<dt>Devices Left Out of Directory Sync</dt>" in topic.text
    assert ("Devices Left Out of Directory Sync The CUCM device names that the directory sync never writes, one "
            "per line or separated by commas" in words(topic))
    assert ("a line directory's service that a device listed here is subscribed to is not removed while it is "
            "listed") in words(topic)
    assert restart(site, "phones").status_code == 200 and site.restarts == [True]


def test_values_are_checked_as_at_start_with_a_message_under_the_field(site):
    for page, changes, message in (
        ("phones", {"general-default-region": "UK"}, "Type a known two-letter country code"),
        ("phones", {"web-phone-base-url": ""}, "An http:// (or https://) address"),
        ("phones", {"phones-device-prefixes": "SEP-1"}, "in letters and digits only"),
        ("phones", {"phones-expressway-ips": "10.0.0.1, nope"}, "One IP address per line."),
        ("phones", {"phones-mra-policy": "maybe"}, "Choose one of the values offered."),
        ("access", {"web-timezone": "Mars/Olympus"}, "An IANA time zone like Europe/Paris"),
        ("access", {"web-admin-refresh-seconds": "400"}, "A number of seconds from 30 to 300."),
        ("cucm", {"cucm-inventory-refresh-seconds": "10"}, "A number of seconds, 60 at least."),
        ("cucm", {"cucm-registration-max-age-seconds": "100"}, "at least twice"),
        ("cucm", {"cucm-device-ownership": "nobody"}, "Choose one of the values offered."),
    ):
        response = save(site, page, **changes)
        assert response.status_code == 400 and under_a_field(response, message), (changes, status_box(response))
        assert "Nothing was saved." in status_box(response)
    # Valid each on its own, not together:
    response = save(site, "cucm", **{"cucm-registration-refresh-seconds": "600",
                                     "cucm-registration-max-age-seconds": "1000"})
    assert response.status_code == 400 and under_a_field(response, "at least twice the registration refresh")
    assert site.store.settings() == SET_UP and site.cucm.requests == []


def test_a_setting_goes_back_to_its_default(site):
    site.store.set_settings({"phones.language": "de", "cucm.device_ownership": "owner"}, by="dlee")
    response = save(site, "phones", revert="phones.language")
    assert response.status_code == 303
    # The other page's setting stays.
    assert site.store.settings() == {**without("phones.language"), "cucm.device_ownership": "owner"}
    text = words(site.client.get("/ui/settings/phones"))
    assert re.search(r"Default Screen Language .*?Value: default ; in use until the restart: French", text)
    reverted = save(site, "cucm", revert="cucm.device_ownership")
    assert reverted.status_code == 303 and site.store.settings() == without("phones.language")
    assert site.cucm.requests == []


def test_a_page_saved_over_newer_settings_is_refused_with_the_fresh_values(site):
    shown = site.client.get("/ui/settings/phones")
    site.store.set_settings({"phones.outside_prefix": "9"}, by="dlee")  # another admin, meanwhile
    response = site.client.post("/ui/settings/phones/save", data={**form_of(shown), "phones-language": "en"},
                                headers=ORIGIN)
    assert response.status_code == 409
    assert "These settings were changed meanwhile by dlee: nothing was saved." in \
        status_box(response)
    assert re.search(r'id="phones-outside-prefix" name="phones-outside-prefix" type="text" value="9"', response.text)
    assert site.store.settings() == {**SET_UP, "phones.outside_prefix": "9"}
    assert save(site, "phones", **{"phones-language": "en"}).status_code == 303  # from the fresh page
    assert site.store.settings() == {**SET_UP, "phones.outside_prefix": "9", "phones.language": "en"}


def test_the_service_must_be_able_to_start_with_what_is_saved(site):
    response = save(site, "cucm", **{"cucm-publisher": ""})
    assert response.status_code == 400 and under_a_field(response, "Type the publisher's name (FQDN) or IP address")
    site.store.set_settings({"web.phone_base_url": "http://other.example.test/pdm"})
    # Its default is empty: going back to it would leave it empty.
    shown = site.client.get("/ui/settings/phones")
    assert "Revert to the Default Value (the default: (empty))" in words(shown)
    reverted = site.client.post("/ui/settings/phones/save", data={**form_of(shown), "revert": "web.phone_base_url"},
                                headers=ORIGIN)
    assert reverted.status_code == 400 and "Cisco PDM's address for phones must stay set" in \
        status_box(reverted)
    assert site.store.settings() == {**SET_UP, "web.phone_base_url": "http://other.example.test/pdm"}


def test_forms_need_a_session_their_origin_and_their_tokens(site):
    shown = site.client.get("/ui/settings/phones")
    data = {**form_of(shown), "phones-language": "en"}
    assert site.client.post("/ui/settings/phones/save", data=data,
                            headers={"Origin": "https://evil.example"}).status_code == 403
    assert site.client.post("/ui/settings/phones/save", data={**data, "csrf": "nope"},
                            headers=ORIGIN).status_code == 403
    assert site.client.post("/ui/settings/phones/save", data=data, headers=ORIGIN).status_code == 303
    resent = site.client.post("/ui/settings/phones/save", data=data, headers=ORIGIN)  # a double click
    assert resent.status_code == 303 and site.store.setting_info()["phones.language"][1] == "gbernard"
    anonymous = TestClient(site.client.app, base_url="https://testserver", headers={"X-Cisco-Pdm-Https": "1"},
                           follow_redirects=False)
    assert anonymous.get("/ui/settings/cucm").headers["location"] == BASE + "/login"
    assert anonymous.post("/ui/settings/restart", data={}, headers=ORIGIN).headers["location"] == BASE + "/login"
    assert site.restarts == []


# ----- “CUCM Settings”: tested live ---------------------------------------------------------


def test_a_new_cucm_address_needs_the_password_typed_and_is_tested_before_it_is_saved(site):
    moved = save(site, "cucm", **{"cucm-publisher": "cucm-new.example.test"})
    assert moved.status_code == 400 and under_a_field(moved, "type the password again")
    assert site.cucm.requests == []  # the stored password never goes to another host
    saved = save(site, "cucm", **{"cucm-publisher": "cucm-new.example.test", "password": PASSWORD})
    assert saved.status_code == 303, status_box(saved)
    assert [r[:2] for r in site.cucm.requests][:2] == [("axl", "getCCMVersion"), ("ris", "selectCmDeviceExt")]
    assert {r[3] for r in site.cucm.requests} == {"cucm-new.example.test"}
    assert any(r[1] == "executeSQLQuery" for r in site.cucm.requests)  # who would be an admin, read with it
    assert site.store.settings() == {**SET_UP, "cucm.publisher": "cucm-new.example.test"}
    assert site.store.secret("cucm_password") == PASSWORD and site.store.secret_info("cucm_password")[1] == "gbernard"
    page = site.client.get("/ui/settings/cucm")
    box = status_box(page)
    assert "Settings saved (1)" in box and settings.PASSWORD_SAVED in box
    assert "2 accounts will be able to log in to the configuration site." in box
    assert "AXL Account Password" in words(page).split("Saved, not yet applied:")[1]


def test_a_refused_password_saves_nothing_and_is_counted(site):
    for _ in range(API_USER_FAILURES):
        refused = save(site, "cucm", password=OTHER_PASSWORD)
        assert refused.status_code == 400 and "CUCM refuses the account cisco-pdm-api or its password" in \
            status_box(refused)
        assert under_a_field(refused, "CUCM refuses the account") and "Nothing was saved." in status_box(refused)
    blocked = save(site, "cucm", password=PASSWORD)
    assert blocked.status_code == 429 and "Too many refused passwords" in status_box(blocked)
    assert len(site.cucm.requests) == API_USER_FAILURES
    assert site.store.secret("cucm_password") == PASSWORD and site.store.secret_info("cucm_password")[1] == \
        "setup (192.0.2.1)"
    # The same count as the login page's: the account is also an admin login.
    assert site.admin.throttle.wait(API_USER, "192.0.2.99", limit=API_USER_FAILURES) > 0


def test_a_new_password_alone_is_tested_and_saved(site):
    site.cucm.accounts[API_USER] = OTHER_PASSWORD  # changed in CUCM
    response = save(site, "cucm", password=OTHER_PASSWORD)
    assert response.status_code == 303, status_box(response)
    assert site.store.secret("cucm_password") == OTHER_PASSWORD and site.store.settings() == SET_UP
    assert all(r[3] == PUBLISHER for r in site.cucm.requests)
    page = site.client.get("/ui/settings/cucm")
    assert "Saved, not yet applied: AXL Account Password" in words(page)
    assert "Password: set in the database on" in words(page) and "by gbernard" in words(page)


def test_the_password_is_write_only(site, monkeypatch):
    page = site.client.get("/ui/settings/cucm")
    field = re.search(r'<input id="password"[^>]*>', page.text).group(0)
    assert 'type="password"' in field and "value=" not in field and 'autocomplete="new-password"' in field
    refused = save(site, "cucm", password=OTHER_PASSWORD, **{"cucm-axl-version": "x"})  # refused for another field
    assert refused.status_code == 400 and "The password typed was not kept" in text_of(refused)
    with site.store._write(bump=False) as db:
        db.execute("DELETE FROM secret")
    monkeypatch.setenv("CISCO_PDM_CUCM_PASSWORD", PASSWORD)  # what older versions read: never read
    assert "Password: not set" in words(site.client.get("/ui/settings/cucm"))
    needed = save(site, "cucm", **{"cucm-axl-version": "14.0"})
    assert needed.status_code == 400 and under_a_field(needed, settings.PASSWORD_NEEDED)


def test_settings_that_need_no_test_are_saved_without_asking_cucm(site):
    response = save(site, "cucm", **{"cucm-device-ownership": "owner", "cucm-inventory-refresh-seconds": "900"})
    assert response.status_code == 303 and site.cucm.requests == []
    assert site.store.settings() == {**SET_UP, "cucm.device_ownership": "owner", "cucm.inventory_refresh_seconds": 900}


@pytest.mark.parametrize("fail, field, message", [
    ({"axl": 403}, "cucm-api-user", "give the account the roles “Standard AXL API Users”"),
    ({"ris": 403}, "cucm-api-user", "refuses RisPort70"),
    ({"sql": "fault"}, "cucm-api-user", "refuses its reading of the groups"),
])
def test_a_cucm_test_that_fails_saves_nothing(site, fail, field, message):
    site.cucm.fail = fail
    response = save(site, "cucm", **{"cucm-axl-version": "14.0"})
    assert response.status_code == 400 and message in status_box(response) and under_a_field(response, message)
    assert site.store.settings() == SET_UP


def test_test_connection_saves_nothing(site):
    response = save(site, "cucm", action="test", **{"cucm-publisher": "cucm-new.example.test", "password": PASSWORD})
    assert response.status_code == 200, status_box(response)
    assert "Connection to CUCM successful" in status_box(response) and "Nothing was saved." in status_box(response)
    assert "Gabriel Bernard" in response.text  # who could log in, with these settings
    assert site.store.settings() == SET_UP and site.store.secret_info("cucm_password")[1] == SETUP_BY
    assert f'value="cucm-new.example.test"' in response.text  # what was typed, to save it now


def test_nobody_would_be_an_admin_with_that_cucm(site):
    site.cucm.app, site.cucm.end = [], []
    response = save(site, "cucm", **{"cucm-axl-version": "14.0"})
    assert response.status_code == 400 and settings.NOBODY in status_box(response)
    assert site.store.settings() == SET_UP


def test_the_admin_saving_is_warned_when_that_cucm_would_not_let_them_in(site):
    site.cucm.end = []  # gbernard is not an admin on that CUCM
    response = save(site, "cucm", **{"cucm-axl-version": "14.0"})
    assert response.status_code == 303
    assert settings.LOCKOUT_AFTER.format(user="gbernard") in status_box(site.client.get("/ui/settings/cucm"))
    assert site.store.settings() == {**SET_UP, "cucm.axl_version": "14.0"}


def test_the_certificate_presented_by_cucm_is_put_in_the_field(site, monkeypatch):
    async def presented(host, port=8443, timeout=10):
        assert host == "cucm-sub.example.test"
        return [certs.describe(der(LEAF)), certs.describe(der(CA))]

    monkeypatch.setattr(certs, "presented_chain", presented)
    response = save(site, "cucm", action="fetch", **{"cucm-publisher": "cucm-sub.example.test"})
    assert response.status_code == 200 and LEAF_SHA256 in response.text
    assert "Compare the SHA-256 fingerprint of the first line below" in status_box(response)
    assert "it is the only one Cisco PDM trusts" in status_box(response)
    field = re.search(r'<textarea id="cucm-ca-pem"[^>]*>(.*?)</textarea>', response.text, re.S).group(1)
    # CUCM's own certificate only (the one compared): not saved, not tested yet
    assert field.count("BEGIN CERTIFICATE") == 1 and site.store.settings() == SET_UP and site.cucm.requests == []
    saved = site.client.post("/ui/settings/cucm/save", data={**form_of(response), "password": PASSWORD},
                             headers=ORIGIN)
    assert saved.status_code == 303, status_box(saved)
    assert site.store.settings()["cucm.ca_pem"].count("BEGIN CERTIFICATE") == 1  # CUCM's own certificate only
    assert site.store.settings()["cucm.publisher"] == "cucm-sub.example.test"
    verify = site.cucm.built[0][2]["verify"]
    # CUCM's own certificate is trusted as itself: no CA in the store (the CA it sent is not trusted).
    assert verify.get_ca_certs() == [] and verify.cert_store_stats()["x509"] == 1


# ----- “Configuration Site Access”: the groups read live ------------------------------------


def test_admin_groups_are_read_in_cucm_before_they_are_saved(site):
    nobody = save(site, "access", **{"web-admin-groups": "Empty Group"})
    assert nobody.status_code == 400 and settings.NOBODY in status_box(nobody)
    assert "No account: nobody could log in." in text_of(nobody)
    empty = save(site, "access", **{"web-admin-groups": "", "web-admin-users": ""})
    assert empty.status_code == 400 and "nobody could log in" in status_box(empty)
    site.cucm.end.append({"mapid": "3", "userid": "dlee", "displayname": "D. Lee",
                          "groupname": "Cisco PDM Admins"})
    both = save(site, "access", **{"web-admin-groups": f"{SUPER}\nCisco PDM Admins"})
    assert both.status_code == 303
    assert site.store.settings() == {**SET_UP, "web.admin_groups": [SUPER, "Cisco PDM Admins"]}
    assert "3 accounts will be able to log in" in status_box(site.client.get("/ui/settings/access"))
    assert any("'standard ccm super users', 'cisco pdm admins'" in q for q in site.state.axl.queries)  # read as typed


def test_an_admin_who_would_lose_access_is_warned_first(site):
    site.cucm.end.append({"mapid": "3", "userid": "dlee", "displayname": "D. Lee",
                          "groupname": "Cisco PDM Admins"})
    warned = save(site, "access", **{"web-admin-groups": "Cisco PDM Admins"})
    assert warned.status_code == 200 and site.store.settings() == SET_UP
    assert settings.LOCKOUT.format(user="gbernard") in status_box(warned) and "D. Lee" in warned.text
    assert 'name="confirm_lockout" value="1"' in warned.text
    confirmed = site.client.post("/ui/settings/access/save", data=form_of(warned), headers=ORIGIN)
    assert confirmed.status_code == 303
    assert site.store.settings() == {**SET_UP, "web.admin_groups": ["Cisco PDM Admins"]}


def test_admin_groups_cannot_be_read_without_axl(site):
    site.state.axl = None
    response = save(site, "access", **{"web-admin-users": "dlee"})
    assert response.status_code == 400 and settings.NO_AXL in status_box(response)
    assert site.store.settings() == SET_UP
    other = save(site, "access", **{"web-admin-refresh-seconds": "120"})  # no admin change: nothing to read
    assert other.status_code == 303 and site.store.settings() == {**SET_UP, "web.admin_refresh_seconds": 120}


# ----- “Restart Cisco PDM to Apply” ------------------------------------------------------


def restart(t, page):
    shown = t.client.get(f"/ui/settings/{page}")
    token = re.search(r'action="https://testserver/ui/settings/restart".*?name="form" value="([^"]+)"', shown.text,
                      re.S).group(1)
    csrf = re.search(r'name="csrf" value="([^"]+)"', shown.text).group(1)
    return t.client.post("/ui/settings/restart", data={"csrf": csrf, "form": token, "back": f"/settings/{page}"},
                         headers=ORIGIN)


def test_the_restart_applies_the_settings_and_logs_everyone_out(site, caplog):
    assert save(site, "phones", **{"phones-language": "en"}).status_code == 303
    response = restart(site, "phones")
    assert response.status_code == 200 and site.restarts == [True]
    text = words(response)
    assert "Cisco PDM is restarting to apply the saved settings" in text
    assert "Every session is closed, yours too" in text
    assert f'{COOKIE}=""' in response.headers["set-cookie"]
    assert site.client.get("/ui/n/").headers["location"] == BASE + "/login"
    assert any("gbernard asked for a restart" in r.getMessage() for r in caplog.records)


def test_a_restart_that_cannot_happen_here_says_how(site):
    site.state.on_restart = None
    assert save(site, "phones", **{"phones-language": "en"}).status_code == 303
    response = restart(site, "phones")
    assert response.status_code == 303 and response.headers["location"] == BASE + "/settings/phones"
    assert "systemctl restart cisco-pdm" in status_box(site.client.get("/ui/settings/phones"))
    assert site.client.get("/ui/n/").status_code == 200  # still logged in


def test_the_page_says_when_the_saved_settings_cannot_be_read(site):
    site.store.set_settings({"cucm.registration_refresh_seconds": 600, "cucm.registration_max_age_seconds": 700})
    page = site.client.get("/ui/settings/cucm")
    assert page.status_code == 200 and "do not give a valid configuration" in status_box(page)
    assert "at least twice the registration refresh" in status_box(page)  # the page's words, not config.py's
    assert "registration_max_age_seconds" not in status_box(page)

