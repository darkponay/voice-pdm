"""The settings pages (System > CUCM Refresh Settings, Phone Settings): every setting of
config.PAGE_SETTINGS with its value and its origin (“database” or “default”), checked as at start, new
RisPort70 nodes tested live before anything is saved, only what changed written, “Revert to the Default
Value”, a page saved over newer settings refused (409), and “Restart Cisco PDM to Apply”, which keeps
the login. CUCM's settings, the administrators and the time zone are cisco-apps'. Every response and
log record is searched for CUCM's password."""

from __future__ import annotations

import asyncio
import dataclasses
import html
import logging
import re
from types import SimpleNamespace

import pytest
from ciscoapps_client.testing import FakeCiscoApps
from starlette.testclient import TestClient

from ciscopdm import cli
from ciscopdm.config import PAGE_SETTINGS
from ciscopdm.cucm import soap
from ciscopdm.server import State
from ciscopdm.store import Store
from ciscopdm.web import settings
from ciscopdm.web.views import AdminViews
from tests.conftest import SHARED
from tests.test_web import BASE, LOGIN, ORIGIN, browser, login

OLD = "2026-01-01T00:00:00+00:00"  # "a while ago": before the service started


ADDRESSES = settings.addresses  # the real one: the pages' tests ask no DNS server


async def no_address(name):
    return set()


class Cucm:
    """The service's own AXL and RisPort70 clients, as the nodes' test uses them."""

    def __init__(self):
        self.servers = [{"name": "cucm-pub"}, {"name": "CUCM-SUB1"}, {"name": "192.0.2.12"}]
        self.requests = []
        self.fail = None

    async def sql(self, query):
        self.requests.append(query)
        if self.fail:
            raise self.fail
        return self.servers

    async def probe(self, nodes):
        self.requests.append(tuple(nodes))
        if nodes == ["cucm-sub1.example.net"]:
            return
        raise soap.CucmError(f"{nodes[0]}: certificate verify failed")

    async def aclose(self):
        pass


SET_UP = {"phones.language": "fr", "web.phone_base_url": "http://svc.example.test/pdm"}
SETUP_BY = "axladmin"


def text_of(response):
    return re.sub(r"\s+", " ", html.unescape(response.text))


def words(response):
    """A page's text as it reads (no tags)."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(response.text)))


def status_box(response):
    text = text_of(response)
    start = text.index("<legend>Status</legend>")
    return text[start:text.index("</fieldset>", start)]


def under_a_field(response, message):
    return re.search(r'<ul class="problems"><li>[^<]*' + re.escape(message), text_of(response)) is not None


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
    """Cisco PDM, CUCM set up in cisco-apps, some settings saved a while ago, and gbernard logged in. Every
    response is kept, and searched for CUCM's password at the end."""
    caplog.set_level(logging.DEBUG)
    path = config_file(tmp_path)
    store = Store(tmp_path / "cisco-pdm.db")
    store.set_settings(SET_UP, by=SETUP_BY)
    store.keep_shared_settings(SHARED.dump())
    with store._write(bump=False) as db:
        db.execute("UPDATE setting SET set_at = ?", (OLD,))
    fake = FakeCiscoApps("cisco-pdm", password=True)
    monkeypatch.setattr(settings, "addresses", no_address)
    cucm = Cucm()
    state = State(cli.effective_config(path), store=store, apps=fake.client(), axl=cucm, ris=cucm)
    restarts = []
    state.on_restart = lambda: restarts.append(True)
    admin = AdminViews(state)
    client = browser(state, admin, fake)
    seen = []
    real = client.request

    def request(*args, **kwargs):
        response = real(*args, **kwargs)
        seen.append(response)
        return response

    monkeypatch.setattr(client, "request", request)
    login(client)
    yield SimpleNamespace(client=client, state=state, store=store, admin=admin, cucm=cucm, restarts=restarts, path=path)
    assert seen and SHARED.password
    for response in seen:
        shown = response.text + "".join(f"{k}: {v}\n" for k, v in response.headers.items())
        assert SHARED.password not in shown, response.request.url
    records = [r for when in ("setup", "call", "teardown") for r in caplog.get_records(when)]
    for record in records:
        logged = record.getMessage() + repr(record.args) + (record.exc_text or "")
        assert SHARED.password not in logged, f"a password in a log of {record.name}"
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


def test_the_system_menu_offers_the_two_settings_pages(site):
    page = site.client.get("/ui/n/").text
    menu = menu_of(page)
    assert len(re.findall(r'class="navbutton"', menu)) == 3  # System, Directory, Help
    system = menu[menu.index(">System<"):]
    for path, label in (("/settings/cucm", "CUCM Refresh Settings"), ("/settings/phones", "Phone Settings"),
                        ("/stalwart/servers", "Stalwart Servers")):
        assert f'<a href="{BASE}{path}">{label}</a>' in system, label


def test_what_cisco_apps_sets_has_no_page_here(site):
    """CUCM's address and account, the administrators, the time zone: one page for every application."""
    for path in ("/ui/settings/access", "/ui/admins", "/ui/setup"):
        assert site.client.get(path).status_code == 404, path
    page = site.client.get("/ui/settings/cucm").text
    assert 'type="password"' not in page and "CUCM Publisher" not in page
    assert "Cisco Apps Administration" in page  # where they are


def test_every_setting_is_on_one_page():
    keys = [k for page in settings.PAGES.values() for k in page.keys]
    assert sorted(keys) == sorted(PAGE_SETTINGS) and len(keys) == len(set(keys))


def test_each_page_shows_its_settings_values_and_origins(site):
    cucm = site.client.get("/ui/settings/cucm")
    text = words(cucm)
    assert cucm.status_code == 200 and "RisPort70 Nodes" in text and "Settings to Apply" not in text
    assert re.search(r"RisPort70 Nodes .*?Value: default", text)
    phones = site.client.get("/ui/settings/phones")
    text = words(phones)
    assert 'value="http://svc.example.test/pdm"' in phones.text
    assert re.search(r"Cisco PDM Address for Phones .*?Value: database \(set \S+ \S+ \S+ by axladmin\)", text)
    assert "Default Screen Language" in text and "Settings to Apply" not in text  # nothing saved since the start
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
    for page in ("cucm", "phones"):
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


def test_the_phones_address_goes_back_to_the_config_pages_host(site):
    """Its default is the host of the config page: a new install needs nothing typed."""
    shown = site.client.get("/ui/settings/phones")
    assert "Revert to the Default Value (the default: http://testserver/pdm)" in words(shown) or BASE in words(shown)
    reverted = site.client.post("/ui/settings/phones/save", data={**form_of(shown), "revert": "web.phone_base_url"},
                                headers=ORIGIN)
    assert reverted.status_code == 303 and site.store.settings() == without("web.phone_base_url")
    assert cli.effective_config(site.path).web.phone_base_url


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
    assert anonymous.get("/ui/settings/cucm").headers["location"] == LOGIN
    assert anonymous.post("/ui/settings/restart", data={}, headers=ORIGIN).headers["location"] == LOGIN
    assert site.restarts == []


# ----- “RisPort70 Nodes”: they get CUCM's password, so they are tested before they are saved -------------


def test_only_servers_of_the_cluster_are_nodes():
    def foreign(*nodes, publisher="cucm-pub.example.net"):
        return settings.foreign_nodes(nodes, ["cucm-pub", "CUCM-SUB1", "sub2.other.example.net", "192.0.2.12"], publisher)

    assert foreign("cucm-pub.example.net", "cucm-sub1", "Cucm-Sub1.Example.Net", "SUB2.other.example.net", "192.0.2.12") == []
    assert foreign("cucm-sub1.evil.example", "evil.example.net", "192.0.2.13", "sub2.other.example.net.example.net") == [
        "cucm-sub1.evil.example", "evil.example.net", "192.0.2.13", "sub2.other.example.net.example.net"]
    assert foreign("cucm-sub1.example.net", publisher="cucm-pub") == ["cucm-sub1.example.net"]  # no domain known


def test_a_node_may_have_the_name_of_a_server_known_by_its_address(site, monkeypatch):
    """CUCM's System > Server may hold addresses only, and a node needs its certificate's name."""
    known = {"cucm-sub1.example.net": {"192.0.2.12"}, "192.0.2.12": {"192.0.2.12"}, "evil.example.org": {"192.0.2.66"}}

    async def addresses(name):
        return known.get(name, set())

    monkeypatch.setattr(settings, "addresses", addresses)
    assert asyncio.run(settings.at_other_addresses(
        ["cucm-sub1.example.net", "evil.example.org", "unknown.example.org"], ["192.0.2.12", "", "cucm-pub"],
    )) == ["evil.example.org", "unknown.example.org"]
    site.cucm.servers = [{"name": "192.0.2.10"}, {"name": "192.0.2.12"}]
    site.state.shared = dataclasses.replace(SHARED, publisher="192.0.2.10")
    refused = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net\nevil.example.org"})
    assert under_a_field(refused, "evil.example.org: not a server of this CUCM cluster")
    assert site.cucm.requests == [settings.SERVERS_SQL]  # neither node asked
    assert save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net"}).status_code == 303
    assert site.cucm.requests[1:] == [settings.SERVERS_SQL, ("cucm-sub1.example.net",)]


def test_the_addresses_of_a_name():
    assert asyncio.run(ADDRESSES("192.0.2.12")) == {"192.0.2.12"}
    assert asyncio.run(ADDRESSES("x" * 300)) == set()


def test_a_node_is_tested_then_saved(site):
    saved = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net"})
    assert saved.status_code == 303 and site.store.settings() == {**SET_UP, "cucm.risport_nodes": ["cucm-sub1.example.net"]}
    assert site.cucm.requests == [settings.SERVERS_SQL, ("cucm-sub1.example.net",)]
    site.cucm.requests.clear()  # not changed again: not tested again
    assert save(site, "cucm", **{"cucm-device-ownership": "owner"}).status_code == 303 and site.cucm.requests == []


def test_cucms_password_is_never_sent_to_a_host_that_is_not_in_the_cluster(site):
    refused = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net\nevil.example.org"})
    assert refused.status_code == 400 and under_a_field(refused, "evil.example.org: not a server of this CUCM cluster")
    assert site.cucm.requests == [settings.SERVERS_SQL]  # neither node asked
    assert site.store.settings() == SET_UP and "Nothing was saved." in status_box(refused)


def test_a_node_that_does_not_answer_is_not_saved(site):
    refused = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net\n192.0.2.12"})
    assert refused.status_code == 400 and under_a_field(refused, "These nodes cannot be used (192.0.2.12: certificate")
    site.cucm.fail = soap.CucmAuthError("CUCM refused the API user's password: not sent again for 34 minutes")
    refused = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net"})
    assert refused.status_code == 400 and "not sent again for 34 minutes" in status_box(refused)
    assert site.store.settings() == SET_UP


def test_nodes_wait_for_cucm_to_be_set_up(site):
    site.state.axl = site.state.ris = None
    refused = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net"})
    assert refused.status_code == 400 and settings.NODES_NO_CUCM in status_box(refused)
    assert save(site, "cucm", **{"cucm-device-ownership": "owner"}).status_code == 303  # nothing to test


# ----- “Restart Cisco PDM to Apply” ------------------------------------------------------


def restart(t, page):
    shown = t.client.get(f"/ui/settings/{page}")
    token = re.search(r'action="https://testserver/ui/settings/restart".*?name="form" value="([^"]+)"', shown.text,
                      re.S).group(1)
    csrf = re.search(r'name="csrf" value="([^"]+)"', shown.text).group(1)
    return t.client.post("/ui/settings/restart", data={"csrf": csrf, "form": token, "back": f"/settings/{page}"},
                         headers=ORIGIN)


def test_the_restart_applies_the_settings_and_keeps_the_login(site, caplog):
    assert save(site, "phones", **{"phones-language": "en"}).status_code == 303
    response = restart(site, "phones")
    assert response.status_code == 200 and site.restarts == [True]
    text = words(response)
    assert "Cisco PDM is restarting to apply the saved settings" in text
    assert "set-cookie" not in response.headers and "Every session is closed" not in text
    assert f'{BASE}/settings/phones' in response.text  # back to the page, once it runs again
    assert site.client.get("/ui/n/").status_code == 200  # the login is cisco-apps'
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

