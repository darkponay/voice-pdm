"""The settings pages (System > CUCM Refresh Settings, Phone Settings): every setting of
config.PAGE_SETTINGS with its value and its suggested value, checked as at start, new RisPort70 nodes tested
live before anything is saved, only what changed written, a value equal to its default taken out of the
database, “Set to Default” (which saves nothing), a page saved over newer settings refused (409), “Settings to
Apply”, and “Restart Cisco PDM to Apply”, which keeps the login. CUCM's settings, the administrators and the
time zone are cisco-apps'. Every response and log record is searched for CUCM's password."""

from __future__ import annotations

import asyncio
import dataclasses
import html
import logging
import re
from types import SimpleNamespace

import pytest
from ciscoapps_client import forms, texts
from ciscoapps_client.reading import read
from ciscoapps_client.testing import FakeCiscoApps
from starlette.testclient import TestClient

from ciscopdm import cli
from ciscopdm.config import PAGE_SETTINGS, ConfigError
from ciscopdm.cucm import soap
from ciscopdm.server import State
from ciscopdm.store import Store
from ciscopdm.web import fields, settings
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
    """What the Status box says, its lines one after the other."""
    return " ".join(text for _kind, text in read(response).status)


def under_a_field(response, message):
    return any(message in problem for problem in read(response).problems.values())


def waiting(response):
    """“Settings to Apply”: [(setting, value in use, saved value)], or None without this group."""
    group = read(response).groups.get("Settings to Apply")
    return None if group is None else [tuple(td.text for td in tr.all("td")) for tr in group.all("tr") if tr.all("td")]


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


def form_of(response, form="pageform"):
    """What a browser would send with “Save”: the fields of the page's form as shown, {name: text} (a list for a name that
    is sent several times, as a check box with the field that says that it was there)."""
    data: dict[str, object] = {}
    for name, value in read(response).form(form)[2]:
        if name not in data:
            data[name] = value
        else:
            data[name] = [*([data[name]] if isinstance(data[name], str) else data[name]), value]
    return data


def save(t, page, **changes):
    """“Save” on a settings page, as shown now, with `changes`."""
    shown = t.client.get(f"/ui/settings/{page}")
    assert shown.status_code == 200
    return t.client.post(f"/ui/settings/{page}/save", data={**form_of(shown), **changes}, headers=ORIGIN)


# ----- the menu and the pages ----------------------------------------------------------------------


def test_the_system_menu_offers_the_two_settings_pages(site):
    menus = read(site.client.get("/ui/n/")).menus
    assert list(menus) == ["System", "Directory", "Help"]
    for path, label in (("/settings/cucm", "CUCM Refresh Settings"), ("/settings/phones", "Phone Settings"),
                        ("/stalwart/servers", "Stalwart Servers")):
        assert (label, BASE + path) in menus["System"], label


def test_what_cisco_apps_sets_has_no_page_here(site):
    """CUCM's address and account, the administrators, the time zone: one page for every application."""
    for path in ("/ui/settings/access", "/ui/admins", "/ui/setup"):
        assert site.client.get(path).status_code == 404, path
    page = site.client.get("/ui/settings/cucm").text
    assert 'type="password"' not in page and "CUCM Publisher" not in page
    # Where they are: the page's topic of the online help.
    assert "Cisco Apps Administration" in words(site.client.get("/ui/help/cucm-refresh"))


def test_every_setting_is_on_one_page():
    keys = [k for page in settings.PAGES.values() for k in page.keys]
    assert sorted(keys) == sorted(PAGE_SETTINGS) and len(keys) == len(set(keys))


def suggested(response, name):
    """The “Suggested Value” beside the field with this name."""
    field = read(response).root.first(id=name)
    row = field.parent
    while row.tag != "tr":
        row = row.parent
    return row.all("td")[-1].text


def test_each_page_shows_its_settings_their_values_and_the_suggested_ones(site):
    cucm = site.client.get("/ui/settings/cucm")
    page = read(cucm)
    assert (page.title, page.status) == ("CUCM Refresh Settings", [("info", "Status: Ready")])
    assert list(page.groups) == ["Phone and Line Information", "Registration Settings"]
    assert page.toolbar == page.bottom == ["Save", "Set to Default"]
    assert page.values["RisPort70 Nodes"] == "" and page.values["A User's Phones"] == "Either one"
    assert suggested(cucm, "cucm-inventory-refresh-seconds") == page.values["Phone and Line Refresh (seconds)"]
    shown = site.client.get("/ui/settings/phones")
    page = read(shown)
    assert (page.title, page.status) == ("Phone Settings", [("info", "Status: Ready")])
    assert list(page.groups) == [
        "Phone Service Information", "Screen Settings", "Dialing Settings", "Access Settings", "Directory Sync Settings",
        "Mobile and Remote Access Settings"]
    assert page.values["Cisco PDM Address for Phones"] == "http://svc.example.test/pdm"
    assert page.values["Default Screen Language"] == "French" and suggested(shown, "phones-language") == "English"
    assert waiting(shown) is None and page.toolbar == ["Save", "Set to Default"]  # nothing saved since the start
    site.store.set_settings({"phones.language": "en"}, by="dlee")
    again = site.client.get("/ui/settings/phones")
    page = read(again)
    assert page.values["Default Screen Language"] == "English"
    # The running service still has the old value: both are listed once, with the button that applies the new one.
    assert waiting(again) == [("Default Screen Language", "French", "English")]
    assert page.status == [("info", texts.READY), ("warning", settings.NOT_APPLIED)]
    assert page.toolbar == page.bottom == ["Save", "Set to Default", "Restart Cisco PDM to Apply"]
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
    # (What was saved equal to its default leaves the database: here, nothing is.)
    assert unchanged.status_code == 303 and site.store.settings() == SET_UP
    assert read(site.client.get("/ui/settings/phones")).status == [("info", texts.NO_CHANGE)]
    saved = save(site, "phones", **{"phones-language": "de", "phones-dial-format": "prefix"})
    assert saved.status_code == 303 and saved.headers["location"] == BASE + "/settings/phones"
    assert site.store.settings() == {**SET_UP, "phones.language": "de", "phones.dial_format": "prefix"}
    assert {k: v[1] for k, v in site.store.setting_info().items()} == {
        **{k: SETUP_BY for k in SET_UP}, "phones.language": "gbernard", "phones.dial_format": "gbernard"}
    page = site.client.get("/ui/settings/phones")
    assert read(page).status == [("info", texts.UPDATED), ("warning", settings.NOT_APPLIED)]
    assert waiting(page) == [
        ("Dial Format", "+33123456789 (CUCM routes + numbers)", "Outside prefix, then the national number"),
        ("Default Screen Language", "French", "German")]
    assert site.cucm.requests == []  # nothing that needs CUCM
    assert any("gbernard saved “Phone Settings”: phones.language = 'de'" in r.getMessage()  # logs: English
               for r in caplog.records)
    assert site.state.cfg.phones.language == "fr"  # the running service: until the restart


def test_line_service_writes_per_phone_is_set_on_phone_settings(site):
    """phones.line_writes_per_day: shown after Device Name Prefixes with its default, 1 to 24 only,
    saved, and waiting for “Restart Cisco PDM to Apply” (the running job keeps its value)."""
    page = site.client.get("/ui/settings/phones")
    labels = list(read(page).values)
    assert (labels.index("Device Name Prefixes") < labels.index("Directory Sync Writes per Phone (24 Hours)")
            < labels.index("Phones Through MRA"))
    assert read(page).values["Directory Sync Writes per Phone (24 Hours)"] == "2"
    assert suggested(page, "phones-line-writes-per-day") == "2"
    for typed in ("0", "25", "twice", "-1", "2.5"):
        refused = save(site, "phones", **{"phones-line-writes-per-day": typed})
        assert refused.status_code == 400 and under_a_field(
            refused, texts.out_of_range("Directory Sync Writes per Phone (24 Hours)", 1, 24) if typed in ("0", "25", "-1")
            else texts.not_a_number("Directory Sync Writes per Phone (24 Hours)")), typed
        assert "Update failed" in status_box(refused)
    assert site.store.settings() == SET_UP
    saved = save(site, "phones", **{"phones-line-writes-per-day": " 24 "})
    assert saved.status_code == 303 and site.store.settings() == {**SET_UP, "phones.line_writes_per_day": 24}
    assert site.store.setting_info()["phones.line_writes_per_day"][1] == "gbernard"
    page = site.client.get("/ui/settings/phones")
    assert (texts.UPDATED in status_box(page)
            and waiting(page) == [("Directory Sync Writes per Phone (24 Hours)", "2", "24")])
    assert 'action="https://testserver/ui/settings/restart"' in page.text
    assert site.state.cfg.phones.line_writes_per_day == 2  # the running service: until the restart
    assert cli.effective_config(site.path).phones.line_writes_per_day == 24  # what the restart starts with
    assert save(site, "phones", **{"phones-line-writes-per-day": "1"}).status_code == 303
    assert site.store.settings()["phones.line_writes_per_day"] == 1
    # Its entry in the page's help, with the page's range and default.
    topic = described(site, "Directory Sync Writes per Phone (24 Hours)")
    assert topic.startswith("How many times in 24 hours the directory sync job may write one phone's services.")
    assert "Beyond it, the phone is left alone until the next Start Processing on Directory Sync Jobs" in topic
    assert "Default: 2 Minimum: 1 Maximum: 24" in topic
    assert restart(site, "phones").status_code == 200 and site.restarts == [True]


def test_the_directory_sync_interval_is_set_on_phone_settings(site):
    """phones.line_sync_minutes: shown after Device Name Prefixes, before the two other directory sync
    settings, with its default, 1 to 60 only, saved, and waiting for “Restart Cisco PDM to Apply”
    (the running job keeps its interval). Its help entry says the safety spacings stay."""
    page = site.client.get("/ui/settings/phones")
    labels = list(read(page).values)
    assert (labels.index("Device Name Prefixes") < labels.index("Directory Sync Interval (Minutes)")
            < labels.index("Directory Sync Writes per Phone (24 Hours)") < labels.index("Devices Left Out of Directory Sync"))
    assert read(page).values["Directory Sync Interval (Minutes)"] == "10"
    assert suggested(page, "phones-line-sync-minutes") == "10"
    for typed in ("0", "61", "ten", "-1", "1.5", "600"):
        refused = save(site, "phones", **{"phones-line-sync-minutes": typed})
        assert refused.status_code == 400 and under_a_field(
            refused, texts.out_of_range("Directory Sync Interval (Minutes)", 1, 60) if typed in ("0", "61", "600", "-1")
            else texts.not_a_number("Directory Sync Interval (Minutes)")), typed
        assert "Update failed" in status_box(refused)
    assert site.store.settings() == SET_UP
    job = site.state.line_services()  # the running job: its interval as the service started
    saved = save(site, "phones", **{"phones-line-sync-minutes": " 1 "})
    assert saved.status_code == 303 and site.store.settings() == {**SET_UP, "phones.line_sync_minutes": 1}
    assert site.store.setting_info()["phones.line_sync_minutes"][1] == "gbernard"
    assert waiting(site.client.get("/ui/settings/phones")) == [("Directory Sync Interval (Minutes)", "10", "1")]
    assert site.state.cfg.phones.line_sync_minutes == 10 and job.interval == 600  # until the restart
    assert cli.effective_config(site.path).phones.line_sync_minutes == 1  # what the restart starts with
    assert save(site, "phones", **{"phones-line-sync-minutes": "60"}).status_code == 303
    assert site.store.settings()["phones.line_sync_minutes"] == 60
    # Its entry in the page's help: the range, the default, and the safety spacings that stay.
    topic = described(site, "Directory Sync Interval (Minutes)")
    assert topic.startswith("The time between two passes of the directory sync job, from the end of one pass to the start "
                            "of the next.") and "Default: 10 Minimum: 1 Maximum: 60" in topic
    for spacing in ("A removal is written only once 3 passes at least 10 minutes apart planned it",
                    "two writes of a phone are at least 60 minutes apart", "a pass ends after 15 minutes",
                    "more than 24 hours old stops"):
        assert spacing in topic, spacing
    assert "apply when Cisco PDM restarts" in words(site.client.get("/ui/help/settings-pages"))
    assert restart(site, "phones").status_code == 200 and site.restarts == [True]


def test_devices_left_out_of_line_services_are_set_on_phone_settings(site):
    """phones.line_services_excluded: shown after Directory Sync Writes per Phone, empty by default,
    typed one per line or separated by commas, saved in upper case and once each, a name that is
    not a CUCM device name refused with that name under the field, and applied by “Restart Cisco
    PDM to Apply” (the running service keeps its list)."""
    page = read(site.client.get("/ui/settings/phones"))
    labels = list(page.values)
    assert (labels.index("Directory Sync Writes per Phone (24 Hours)") < labels.index("Devices Left Out of Directory Sync")
            < labels.index("Phones Through MRA"))
    assert page.values["Devices Left Out of Directory Sync"] == ""
    area = page.root.first("textarea", id="phones-line-services-excluded")
    assert area is not None and "(one per line)" in area.parent.text
    message = "Device names of 1 to 50 characters, in letters, digits, “.”, “_” and “-” only."
    # A name with a letter outside A-Z is refused as typed, even one that upper() turns into A-Z
    # ("ſ" into "S", "ı" into "I"): it is never saved as another name.
    for typed, bad in (("SEP00CC00000001\nSEP#1", "SEP#1"), ("a" * 51, "A" * 51), ("SEPé1, SEP2", "SEPé1"),
                       ("sep1, ſep00cc00000001", "ſep00cc00000001"), ("ıd", "ıd")):
        refused = save(site, "phones", **{"phones-line-services-excluded": typed})
        assert refused.status_code == 400 and under_a_field(refused, f"“{bad}”: {message}"), typed
        assert "Update failed" in status_box(refused)
    assert site.store.settings() == SET_UP
    saved = save(site, "phones", **{"phones-line-services-excluded": "sep00cc00000001, SEP500000000001\r\n"
                                                                     "SEP00CC00000001;sep500000000002\n\n"})
    assert saved.status_code == 303
    assert site.store.settings() == {**SET_UP, "phones.line_services_excluded": [
        "SEP00CC00000001", "SEP500000000001", "SEP500000000002"]}
    page = site.client.get("/ui/settings/phones")
    assert waiting(page) == [("Devices Left Out of Directory Sync", "(empty)",
                              "SEP00CC00000001, SEP500000000001, SEP500000000002")]
    assert "SEP00CC00000001\nSEP500000000001\nSEP500000000002</textarea>" in page.text
    assert site.state.cfg.phones.line_services_excluded == ()  # the running service: until the restart
    assert cli.effective_config(site.path).phones.line_services_excluded == (
        "SEP00CC00000001", "SEP500000000001", "SEP500000000002")  # what the restart starts with
    # Saved again as shown: nothing changed.
    assert save(site, "phones").status_code == 303 and texts.NO_CHANGE in status_box(
        site.client.get("/ui/settings/phones"))
    # Its entry in the page's help.
    topic = described(site, "Devices Left Out of Directory Sync")
    assert topic.startswith("The CUCM device names that the directory sync never writes, one per line or separated by commas")
    assert ("a line directory's service that a device listed here is subscribed to is not removed while it is "
            "listed") in topic
    assert restart(site, "phones").status_code == 200 and site.restarts == [True]


def test_values_are_checked_as_at_start_with_a_message_under_the_field(site):
    for page, changes, message in (
        ("phones", {"general-default-region": "UK"}, "Type a known two-letter country code"),
        ("phones", {"web-phone-base-url": "server/pdm"}, "An http:// (or https://) address"),
        ("phones", {"web-phone-base-url": ""}, texts.required("Cisco PDM Address for Phones")),
        ("phones", {"phones-device-prefixes": "SEP-1"}, "in letters and digits only"),
        ("phones", {"phones-expressway-ips": "10.0.0.1, nope"}, "One IP address per line."),
        ("phones", {"phones-mra-policy": "maybe"}, "Choose one of the values offered."),
        ("cucm", {"cucm-inventory-refresh-seconds": "10"}, "60 seconds at least."),
        ("cucm", {"cucm-registration-max-age-seconds": "100"}, "at least twice"),
        ("cucm", {"cucm-device-ownership": "nobody"}, "Choose one of the values offered."),
    ):
        response = save(site, page, **changes)
        assert response.status_code == 400 and under_a_field(response, message), (changes, status_box(response))
        assert "Update failed" in status_box(response)
    # Valid each on its own, not together:
    response = save(site, "cucm", **{"cucm-registration-refresh-seconds": "600",
                                     "cucm-registration-max-age-seconds": "1000"})
    assert response.status_code == 400 and under_a_field(response, "at least twice the registration refresh")
    assert site.store.settings() == SET_UP and site.cucm.requests == []


def press(t, page, word, **typed):
    """A button of a settings page, after typing."""
    return read(t.client.get(f"/ui/settings/{page}")).press(t.client, word, headers=ORIGIN, **typed)


def test_a_setting_goes_back_to_its_default(site):
    """“Set to Default” puts the suggested values on the page and saves nothing; “Save” then takes them out of the
    database: the default applies, a later version's too."""
    site.store.set_settings({"phones.language": "de", "phones.outside_prefix": "0", "cucm.device_ownership": "owner"},
                            by="dlee")
    before = site.store.settings()
    page = press(site, "phones", "Set to Default")
    assert page.status_code == 200 and page.status[0] == ("warning", texts.SUGGESTED)
    assert page.values["Default Screen Language"] == "English" and site.store.settings() == before
    done = page.press(site.client, "Save", headers=ORIGIN)
    assert done.status_code == 303
    # The other page's setting stays.
    assert site.store.settings() == {"cucm.device_ownership": "owner"}
    assert ("Default Screen Language", "French", "English") in waiting(site.client.get("/ui/settings/phones"))
    # A default that is typed leaves the database too.
    assert save(site, "cucm", **{"cucm-device-ownership": "both"}).status_code == 303
    assert site.store.settings() == {} and site.cucm.requests == []


def test_a_value_saved_equal_to_its_default_leaves_the_database_at_the_next_save(site):
    site.store.set_settings({"phones.line_writes_per_day": 2}, by="dlee")
    assert save(site, "phones").status_code == 303 and site.store.settings() == SET_UP


def test_set_to_default_keeps_what_is_typed_in_a_field_without_a_default(site, monkeypatch):
    """Every setting has a default today; one that has none stays as typed, even when it is wrong."""
    field = dataclasses.replace(fields.FIELDS["general.default_region"], default=forms.NO_DEFAULT)
    monkeypatch.setattr(fields, "with_defaults_of", lambda cfg: {**fields.FIELDS, field.key: field})
    page = press(site, "phones", "Set to Default", general_default_region="ZZ9", phones_line_writes_per_day="many")
    assert page.status_code == 200 and page.values["Country of National Numbers"] == "ZZ9"
    assert page.values["Directory Sync Writes per Phone (24 Hours)"] == "2" and page.problems == {}
    assert site.store.settings() == SET_UP


def test_check_subscriptions_ticked_unticked_or_not_sent(site):
    """The one setting that opens additional directories to more phones: the page says so beside it, and a form without
    the field changes nothing."""
    shown = site.client.get("/ui/settings/phones")
    assert fields.FIELDS[fields.CHECK_SUBSCRIPTIONS].note in words(shown)
    data = form_of(shown)
    del data["phones-check-subscriptions"]
    assert site.client.post("/ui/settings/phones/save", data=data, headers=ORIGIN).status_code == 303
    assert site.store.settings() == SET_UP and site.state.cfg.phones.check_subscriptions is True
    assert save(site, "phones", **{"phones-check-subscriptions": "0"}).status_code == 303
    assert site.store.settings() == {**SET_UP, "phones.check_subscriptions": False}
    assert waiting(site.client.get("/ui/settings/phones")) == [("Check Subscriptions", "True", "False")]
    assert save(site, "phones", **{"phones-check-subscriptions": ["0", "1"]}).status_code == 303
    assert site.store.settings() == SET_UP  # its default


def test_a_page_saved_over_newer_settings_is_refused_with_the_fresh_values(site):
    shown = site.client.get("/ui/settings/phones")
    site.store.set_settings({"phones.outside_prefix": "9"}, by="dlee")  # another admin, meanwhile
    response = site.client.post("/ui/settings/phones/save", data={**form_of(shown), "phones-language": "en"},
                                headers=ORIGIN)
    assert response.status_code == 409
    # Not by whom: a value put back to its default leaves no name behind.
    assert read(response).status[0] == ("error", texts.changed_meanwhile("This configuration"))
    assert "dlee" not in status_box(response) and read(response).values["Outside Prefix"] == "9"
    assert site.store.settings() == {**SET_UP, "phones.outside_prefix": "9"}
    assert save(site, "phones", **{"phones-language": "es"}).status_code == 303  # from the fresh page
    assert site.store.settings() == {**SET_UP, "phones.outside_prefix": "9", "phones.language": "es"}


def test_the_phones_address_goes_back_to_the_config_pages_host(site):
    """Its default is the host of the config page: a new install needs nothing typed."""
    shown = site.client.get("/ui/settings/phones")
    default = suggested(shown, "web-phone-base-url")
    assert default.startswith("http") and default != SET_UP["web.phone_base_url"]
    assert save(site, "phones", **{"web-phone-base-url": default}).status_code == 303
    assert site.store.settings() == without("web.phone_base_url")
    assert cli.effective_config(site.path).web.phone_base_url == default


def test_forms_need_a_session_their_origin_and_their_tokens(site):
    shown = site.client.get("/ui/settings/phones")
    data = {**form_of(shown), "phones-language": "de"}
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
    assert site.store.settings() == SET_UP and "Update failed" in status_box(refused)


def test_a_node_that_does_not_answer_is_not_saved(site):
    refused = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net\n192.0.2.12"})
    assert refused.status_code == 400 and under_a_field(refused, "These nodes cannot be used (192.0.2.12: certificate")
    site.cucm.fail = soap.CucmAuthError("CUCM refused the API user's password: not sent again for 34 minutes")
    refused = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net"})
    assert refused.status_code == 400 and under_a_field(refused, "not sent again for 34 minutes")
    assert site.store.settings() == SET_UP


def test_nodes_wait_for_cucm_to_be_set_up(site):
    site.state.axl = site.state.ris = None
    refused = save(site, "cucm", **{"cucm-risport-nodes": "cucm-sub1.example.net"})
    assert refused.status_code == 400 and under_a_field(refused, settings.NODES_NO_CUCM)
    assert save(site, "cucm", **{"cucm-device-ownership": "owner"}).status_code == 303  # nothing to test


# ----- “Restart Cisco PDM to Apply” ------------------------------------------------------


def described(t, label):
    """What the help topic “Phone Settings” says of this field."""
    rows = [tr.all("td") for tr in read(t.client.get("/ui/help/phone-settings")).root.all("tr")]
    return next(cells[1].text for cells in rows if len(cells) == 2 and cells[0].text.rstrip("*") == f"{label}:")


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


def test_saved_settings_that_cannot_be_used_are_shown_before_a_save_replaces_them(site):
    both = {"cucm.registration_refresh_seconds": 600, "cucm.registration_max_age_seconds": 700}
    site.store.set_settings({"phones.language": "de"})
    waiting_page = read(site.client.get("/ui/settings/phones"))
    site.store.set_settings(both)
    # The other page is not concerned: it shows its own settings as they are saved, and says where to go.
    phones = read(site.client.get("/ui/settings/phones"))
    assert phones.values["Default Screen Language"] == "German" and texts.UNUSABLE_LEGEND not in phones.groups
    assert "correct them on “CUCM Refresh Settings”." in phones.status[-1][1]
    # Cisco PDM would not start with these settings: no restart is offered, nor done.
    assert "Settings to Apply" not in phones.groups and settings.RESTART.word not in phones.toolbar
    assert waiting_page.press(site.client, settings.RESTART.word, headers=ORIGIN).status_code == 303 and site.restarts == []
    assert ("error", settings.RESTART_REFUSED) in read(site.client.get("/ui/settings/phones")).status
    assert save(site, "phones", **{"phones-language": "es"}).status_code == 303
    assert site.store.settings() == {**SET_UP, **both, "phones.language": "es"}
    # Their own page puts the values that it shows in their place.
    lost = read(site.client.get("/ui/settings/cucm")).groups[texts.UNUSABLE_LEGEND]
    assert [[td.text for td in tr.all("td")] for tr in lost.all("tr") if tr.all("td")] == [
        ["Registration Refresh (seconds)", "60", "600"], ["Registration Validity (seconds)", "3600", "700"]]
    assert texts.UNUSABLE in lost.text
    assert save(site, "cucm").status_code == 303
    assert site.store.settings() == {**SET_UP, "phones.language": "es"}
    page = read(site.client.get("/ui/settings/cucm"))
    assert texts.UNUSABLE_LEGEND not in page.groups and "valid configuration" not in page.root.text
    assert "Settings to Apply" in page.groups


@pytest.mark.parametrize(("key", "text", "page"), [
    ("phones.check_subscriptions", "0", "phones"), ("cucm.registration_refresh_seconds", "60.0", "cucm"),
    ("phones.language", "none of them", "phones"), ("phones.device_prefixes", "SEP", "phones")])
def test_a_setting_that_cisco_pdm_refuses_at_its_start_is_always_replaced(site, key, text, page):
    with site.store._write(bump=False) as db:  # by hand: no page saves this
        db.execute("INSERT INTO setting (key, value, set_at, set_by) VALUES (?, ?, '', NULL) "
                   "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, text))
    with pytest.raises(ConfigError):
        cli.effective_config(site.state.cfg.path)
    typed = {"phones-check-subscriptions": "0"} if "subscriptions" in key else {}
    assert texts.UNUSABLE_LEGEND in read(site.client.get(f"/ui/settings/{page}")).groups
    assert save(site, page, **typed).status_code == 303
    assert not read(site.client.get(f"/ui/settings/{page}")).groups.get(texts.UNUSABLE_LEGEND)
    assert cli.effective_config(site.state.cfg.path)


def test_a_null_is_a_setting_that_is_not_set(site):
    with site.store._write(bump=False) as db:
        db.execute("UPDATE setting SET value = 'null' WHERE key = 'phones.language'")
    assert site.store.settings() == without("phones.language") and cli.effective_config(site.state.cfg.path)


def test_a_repaired_page_shows_what_it_saved(site):
    """Even while the other page is still wrong: its next Save must not put the values in service back."""
    site.store.set_settings({"phones.language": "auto", "cucm.registration_refresh_seconds": 600,
                             "cucm.registration_max_age_seconds": 700})
    assert save(site, "cucm", **{"cucm-registration-refresh-seconds": "120",
                                 "cucm-registration-max-age-seconds": "1200"}).status_code == 303
    page = read(site.client.get("/ui/settings/cucm"))
    assert page.values["Registration Refresh (seconds)"] == "120" and "“Phone Settings”" in page.status[-1][1]


def test_a_saved_value_equal_to_its_default_leaves_the_database_at_the_next_save(site):
    site.store.set_settings({"phones.language": "en", "phones.outside_prefix": "9"})
    assert save(site, "phones", **{"phones-outside-prefix": "8"}).status_code == 303
    assert site.store.settings() == {**without("phones.language"), "phones.outside_prefix": "8"}


def test_a_saved_value_that_is_none_of_the_setting_is_shown_as_it_is(site):
    site.store.set_settings({"phones.language": "auto", "cucm.registration_refresh_seconds": {"a": 1}})
    for page, saved in (("phones", "auto"), ("cucm", "{'a': 1}")):
        assert saved in read(site.client.get(f"/ui/settings/{page}")).groups[texts.UNUSABLE_LEGEND].text
    # Each page repairs its own, even while those of the other page cannot be used either.
    assert save(site, "cucm").status_code == 303 and site.store.settings() == {**SET_UP, "phones.language": "auto"}
    assert save(site, "phones").status_code == 303 and site.store.settings() == SET_UP


def test_a_page_that_is_still_wrong_is_refused_even_if_the_other_one_is_wrong_too(site):
    wrong = {"phones.language": "auto", "cucm.registration_refresh_seconds": {"a": 1}}
    site.store.set_settings(wrong)
    refused = save(site, "cucm", **{"cucm-registration-refresh-seconds": "600", "cucm-registration-max-age-seconds": "700"})
    assert refused.status_code == 400 and site.store.settings() == {**SET_UP, **wrong}
    assert "at least twice" in read(refused).root.text  # this page's mistake, not the other page's

