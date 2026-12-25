"""What cisco-apps shares with Cisco PDM (shared.py, server.State.take_settings): CUCM's settings and the time zone,
kept in the database; a new password or certificate goes to the running clients, another CUCM restarts the service."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import sqlite3
import ssl

import httpx
import pytest
from ciscoapps_client import Settings, Unavailable
from ciscoapps_client.testing import FakeCiscoApps

from ciscopdm import config, shared
from ciscopdm.cucm import linejob, soap
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.risport import RisClient
from ciscopdm.server import State
from ciscopdm.store import Store
from tests.conftest import SHARED
from tests.test_axl import SQL_RESPONSE
from tests.test_cli import EXAMPLE, EXAMPLE_SETTINGS

NODES = ["cucm-sub1.example.net"]


def new(**changes) -> Settings:
    return dataclasses.replace(SHARED, version=SHARED.version + 1, **changes)


class Server:
    """CUCM's servers: they accept one password, and note who asked what."""

    def __init__(self, password=SHARED.password):
        self.password, self.asked = password, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        user, password = base64.b64decode(request.headers["Authorization"].split()[1]).decode().split(":", 1)
        self.asked.append((request.url.host, request.url.path, user, password))
        if password != self.password:
            return httpx.Response(401)
        return httpx.Response(200, content=SQL_RESPONSE)


@pytest.fixture
def service(tmp_path):
    """make(kept settings) → a State on them (its two clients on the fake CUCM), as serve() builds it."""
    made = []
    server = Server()

    def make(kept: Settings, nodes=(), **state):
        store = Store(tmp_path / "db")
        if kept != Settings():
            store.keep_shared_settings(kept.dump())
        if nodes:
            store.set_settings({"cucm.risport_nodes": list(nodes)}, by="axladmin")
        cfg = config.load(EXAMPLE, {**EXAMPLE_SETTINGS, **store.settings()})
        axl = ris = None
        if shared.usable(kept):
            guard, transport = soap.AuthGuard(), httpx.MockTransport(server)
            axl = AxlClient(kept.publisher, kept.api_user, kept.password, transport=transport, retry_delay=0, guard=guard)
            ris = RisClient(cfg.cucm.risport_nodes or (kept.publisher,), kept.api_user, kept.password,
                            transport=transport, guard=guard)
        fake = FakeCiscoApps("cisco-pdm", password=True)
        s = State(cfg, store=store, apps=fake.client(), axl=axl, ris=ris, **state)
        s.server, s.restarts = server, []
        s.on_restart = lambda: s.restarts.append(True)
        made.append(s)
        return s

    yield make
    for s in made:
        s.store.close()


def test_the_settings_kept_are_the_last_ones_given(tmp_path):
    store = Store(tmp_path / "db")
    try:
        assert shared.kept_settings(store) == Settings() and not shared.usable(shared.kept_settings(store))
        store.keep_shared_settings(SHARED.dump())
        assert shared.kept_settings(store) == SHARED and shared.usable(SHARED)
        for unreadable in ("", "{", "[]", '"x"', "{}"):
            store.keep_shared_settings(unreadable)
            assert not shared.usable(shared.kept_settings(store)), unreadable
    finally:
        store.close()
    assert SHARED.password not in repr(SHARED)  # nor in a log


def test_the_clients_are_cisco_apps_account_on_the_publisher_or_the_nodes_set():
    async def go(cfg, settings):
        axl, ris = shared.cucm_clients(cfg, settings)
        if axl is not None:
            await axl.aclose()
            await ris.aclose()
        return axl, ris

    axl, ris = asyncio.run(go(config.load(EXAMPLE), SHARED))
    assert axl.url == f"https://{SHARED.publisher}:8443/axl/" and tuple(ris.nodes) == (SHARED.publisher,)
    _, ris = asyncio.run(go(config.load(EXAMPLE, {"cucm.risport_nodes": NODES}), SHARED))
    assert tuple(ris.nodes) == tuple(NODES)
    for missing in ("publisher", "api_user", "password"):
        assert asyncio.run(go(config.load(EXAMPLE), new(**{missing: ""}))) == (None, None), missing


def test_the_first_settings_restart_the_service_once(service):
    s = service(Settings())
    asyncio.run(s.take_settings(SHARED))
    assert s.restarts == [True] and shared.kept_settings(s.store) == SHARED  # it starts again with them
    s = service(SHARED)  # started again: the same ones, given again, change nothing
    asyncio.run(s.take_settings(SHARED))
    assert s.restarts == [] and s.server.asked == []


@pytest.mark.parametrize("given", [Settings(), dataclasses.replace(SHARED, password="", api_user="")])
def test_settings_that_cannot_be_used_never_make_it_restart_again_and_again(service, given):
    s = service(given)
    asyncio.run(s.take_settings(given))
    assert s.restarts == [] and s.axl is None


def test_a_new_password_goes_to_the_running_clients_and_ends_the_pause(service):
    s = service(SHARED)
    s.server.password = "New-Pa55word!"  # changed in CUCM first

    async def go():
        with pytest.raises(soap.CucmAuthError):
            await s.axl.sql("SELECT 1 FROM device")
        with pytest.raises(soap.CucmAuthError, match="not sent again"):
            await s.ris.probe([SHARED.publisher])
        assert s.cucm_retry_at() is not None and len(s.server.asked) == 1
        waiting = s._new_login
        await s.take_settings(new(password="New-Pa55word!"))
        assert waiting.is_set() and not s._new_login.is_set()  # the paused jobs try now; the next refusal waits again
        assert s.cucm_retry_at() is None
        await s.axl.sql("SELECT 1 FROM device")

    asyncio.run(go())
    assert s.server.asked[-1][2:] == (SHARED.api_user, "New-Pa55word!") and s.restarts == []
    assert s.axl._guard is s.ris._guard  # still one guard for both


def test_a_new_certificate_or_version_keeps_what_cucm_said_of_the_password(service):
    """Else a certificate renewed while the account is refused would send the refused password again."""
    s = service(SHARED)
    s.server.password = "another"

    async def go():
        with pytest.raises(soap.CucmAuthError):
            await s.axl.sql("SELECT 1 FROM device")
        guard, http = s.axl._guard, s.axl._http
        await s.take_settings(new(axl_version="14.0"))
        assert s.axl._guard is guard and s.ris._guard is guard and s.axl._http is not http
        with pytest.raises(soap.CucmAuthError, match="not sent again"):
            await s.axl.sql("SELECT 1 FROM device")

    asyncio.run(go())
    assert len(s.server.asked) == 1 and s.restarts == [] and not s._new_login.is_set()


def test_a_new_time_zone_touches_no_client(service):
    s = service(SHARED)

    async def go():
        http = s.axl._http
        await s.take_settings(new(timezone="Europe/Paris"))
        assert s.axl._http is http

    asyncio.run(go())
    assert s.restarts == [] and str(shared.zone(s.shared)) == "Europe/Paris" and shared.zone(SHARED) is None


def test_another_publisher_restarts_and_forgets_the_nodes_of_the_other_cluster(service):
    s = service(SHARED, nodes=NODES)
    asyncio.run(s.take_settings(new(publisher="other-pub.example.org")))
    assert s.restarts == [True] and s.server.asked == []
    assert "cucm.risport_nodes" not in s.store.settings()  # they would get the new cluster's password
    assert shared.kept_settings(s.store).publisher == "other-pub.example.org"


def test_nodes_saved_and_not_applied_yet_are_forgotten_too(service):
    s = service(SHARED)
    s.store.set_settings({"cucm.risport_nodes": NODES}, by="axladmin")  # “Restart Cisco PDM to Apply” not clicked
    asyncio.run(s.take_settings(new(publisher="other-pub.example.org")))
    assert s.restarts == [True] and s.store.settings().get("cucm.risport_nodes") is None


def test_the_directory_sync_never_goes_on_by_itself_on_another_cluster(service):
    s = service(SHARED)
    s.store.start_line_job("axladmin", s.line_installation())
    asyncio.run(s.take_settings(new(publisher=SHARED.publisher.upper(), password="New-Pa55word!")))
    assert s.store.line_job().started and s.restarts == []  # the same one
    asyncio.run(s.take_settings(new(publisher="other-pub.example.org")))
    job = s.store.line_job()
    assert not job.started and (job.changed_by, job.reason) == ("install", linejob.OTHER_CUCM)
    s = service(SHARED)  # a job that was not started: nothing to say of it
    s.store.stop_line_job("axladmin")
    asyncio.run(s.take_settings(new(publisher="third.example.org")))
    assert s.store.line_job().reason == linejob.OTHER_CUCM  # the first stop's


@pytest.mark.parametrize("publisher, started", [(SHARED.publisher, True), ("other-pub.example.org", False)])
def test_after_an_upgrade_from_0_1_the_job_goes_on_with_the_same_cluster_only(service, publisher, started):
    s = service(Settings())
    s.store.start_line_job("axladmin", s.line_installation())
    with s.store._write(bump=False) as db:  # as migration 20 leaves it
        db.execute("INSERT INTO shared (id, old_publisher) VALUES (1, ?)", (SHARED.publisher,))
    asyncio.run(s.take_settings(Settings(version=1)))  # cisco-apps is not set up yet
    assert s.store.line_job().started and s.restarts == [] and s.store.old_publisher() == SHARED.publisher
    asyncio.run(s.take_settings(new(publisher=publisher)))
    assert s.store.line_job().started is started and s.restarts == [True] and s.store.old_publisher() == ""


def test_an_error_while_they_are_applied_is_tried_again_in_full(service, monkeypatch):
    s = service(SHARED, nodes=NODES)
    other, real, failed = new(publisher="other-pub.example.org"), s.store.set_settings, []

    def locked_once(*args):
        if not failed:
            failed.append(True)
            raise sqlite3.OperationalError("database is locked")
        real(*args)

    monkeypatch.setattr(s.store, "set_settings", locked_once)
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(s.take_settings(other))
    assert s.shared == shared.kept_settings(s.store) == SHARED and s.restarts == []
    asyncio.run(s.take_settings(other))
    assert s.restarts == [True] and s.shared == other and "cucm.risport_nodes" not in s.store.settings()
    s = service(SHARED)
    with pytest.raises(ssl.SSLError):
        asyncio.run(s.take_settings(new(ca_pem="-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----")))
    assert s.shared == SHARED  # nor kept: the service would not start with it


def test_cisco_apps_not_set_up_any_more_changes_nothing(service, monkeypatch):
    """Installed again, its wizard not done yet: the phones go on with the settings kept."""
    monkeypatch.setattr("ciscoapps_client.WATCH_SECONDS", 0.01)
    s, fake = service(SHARED, nodes=NODES), FakeCiscoApps("cisco-pdm", password=True)
    fake.cucm = {"publisher": "", "axl_version": "15.0", "ca_pem": "", "renewed_pem": ""}
    s.apps = fake.client()

    async def go():
        job = asyncio.create_task(s.apps.watch(s.take_settings, s.shared))
        await asyncio.sleep(0.2)
        assert s.apps.answering and not job.done()
        job.cancel()

    asyncio.run(go())
    assert s.restarts == [] and shared.kept_settings(s.store) == SHARED and s.store.settings()["cucm.risport_nodes"] == NODES


def test_the_nodes_stay_with_the_same_publisher(service):
    s = service(SHARED, nodes=NODES)
    asyncio.run(s.take_settings(new(password="New-Pa55word!")))
    assert s.store.settings()["cucm.risport_nodes"] == NODES and s.restarts == []


def test_a_right_taken_away_restarts_without_cucm(service):
    s = service(SHARED)
    asyncio.run(s.take_settings(new(api_user="", password="")))  # cucm_password no longer in the product file
    assert s.restarts == [True] and not shared.usable(shared.kept_settings(s.store))


def test_health_does_not_depend_on_cisco_apps(service):
    """The phones do not: a monitor of /health must not say they fail when only nobody can log in."""
    s = service(SHARED)
    assert s.health()["login (cisco-apps)"] == "not asked yet" and s.health()["cucm"] == "set up"
    ready = s.health()["ready"]

    async def ask():
        with pytest.raises(Unavailable):
            await s.apps.settings()

    s.apps = FakeCiscoApps("cisco-pdm").client()
    asyncio.run(s.apps.settings())
    assert s.health()["login (cisco-apps)"] == "answers" and s.health()["ready"] == ready
    down = FakeCiscoApps("cisco-pdm")
    down.down = True
    s.apps = down.client()
    asyncio.run(ask())
    assert s.health()["login (cisco-apps)"] == "does not answer" and s.health()["ready"] == ready
    assert service(Settings()).health()["cucm"] == "not set up yet in cisco-apps"
