"""A fresh install's whole life, from the installer's bootstrap file to an administrator on the config page.

1. deploy/install.sh writes the bootstrap file (config.example.toml, for the host); there is no database yet;
2. serve() starts, CUCM not set up in cisco-apps yet: the phones are told "Service unavailable", a page sends to the
   host's login page; logged in there, the administrator lands on "About" and changes a setting; CUCM is then set up in
   cisco-apps, and Cisco PDM restarts by itself;
3. started again: it reads CUCM with those settings, even while cisco-apps does not answer;
4. "cisco-pdm check --login", the installer's last step, says the login answers; "cisco-pdm settings" where each setting
   comes from.

serve() itself builds the service (uvicorn.Server is replaced by one that serves the app through a TestClient, as Apache
would send it: /pdm/ to /ui/, with X-Cisco-Pdm-Https). Nothing reaches the network."""

from __future__ import annotations

import base64
import logging
import os
import stat
import time
from datetime import date
from pathlib import Path

import httpx
import uvicorn
from ciscoapps_client import COOKIE
from ciscoapps_client.testing import PUBLISHER, FakeCiscoApps
from starlette.testclient import TestClient

from ciscopdm import cli, shared
from ciscopdm import server as server_module
from ciscopdm.config import PAGE_SETTINGS
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.risport import RisClient
from ciscopdm.server import RESTART_EXIT
from tests.test_settings_web import form_of, words

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "deploy" / "install.sh"
EXAMPLE = ROOT / "config.example.toml"
HOST = "svc.example.test"  # install.sh --host svc.example.test
SITE = f"https://{HOST}"  # what the browser opens
BASE = f"{SITE}/pdm"  # web.admin_base_url, as the installer writes it
PHONE_URL = f"http://{HOST}/pdm"  # the phones' (plain HTTP)
SOCKET = "/run/cisco-pdm/http.sock"
ORIGIN = {"Origin": SITE}
APACHE = {"X-Cisco-Pdm-Https": "1", "X-Forwarded-For": "192.0.2.10"}  # what Apache's HTTPS site adds
PASSWORD = "Axl-Pa55word!"  # CUCM's, set in cisco-apps: never shown


def installers_bootstrap(tmp_path: Path) -> tuple[Path, Path]:
    """The bootstrap file as install.sh's bootstrap_file() writes it for HOST: its first line, then config.example.toml,
    with svc.example.net replaced by the host. Only the database's path is moved, from /var/lib/cisco-pdm (the folder
    state_dir() makes, 0700) to one here. Returns the file and the database's path (not created)."""
    script = INSTALL.read_text(encoding="utf-8")
    # What this function does is what these lines of install.sh do.
    assert r'''printf '# Written by deploy/install.sh on %s for %s.\n' "$(date +%Y-%m-%d)" "$HOST"''' in script
    assert r'''sed "s/svc\.example\.net/$HOST/g" "$CODE/config.example.toml"''' in script
    assert 'install -d -m 700 -o cisco-pdm -g cisco-pdm "$STATE"' in script and "STATE=/var/lib/cisco-pdm" in script
    text = f"# Written by deploy/install.sh on {date.today():%Y-%m-%d} for {HOST}.\n"
    text += EXAMPLE.read_text(encoding="utf-8").replace("svc.example.net", HOST)
    state = tmp_path / "var-lib-cisco-pdm"
    state.mkdir()
    if os.name == "posix":
        state.chmod(0o700)
    database = state / "cisco-pdm.db"
    written = 'path = "/var/lib/cisco-pdm/cisco-pdm.db"'
    assert text.count(written) == 1
    text = text.replace(written, f'path = "{database.as_posix()}"')
    assert f'admin_base_url = "{BASE}"' in text and f'listen_socket = "{SOCKET}"' in text
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path, database


def served(monkeypatch, during):
    """uvicorn.Server as serve() uses it, without a socket: run() calls during(the browser), the service's jobs running.
    Returns the servers serve() makes."""
    made = []

    class Server:
        def __init__(self, config):
            self.config = config
            self.should_exit = False
            made.append(self)

        def run(self):
            assert self.config.uds == SOCKET  # where Apache's ProxyPass sends
            with TestClient(self.config.app, base_url=SITE, headers=APACHE, follow_redirects=False) as client:
                during(client)

    monkeypatch.setattr(uvicorn, "Server", Server)
    return made


def ready(client) -> dict:
    """/health, once the service has asked cisco-apps for its settings (its first job)."""
    for _ in range(500):
        response = client.get("/health")
        if response.json()["login (cisco-apps)"] != "not asked yet":
            break
        time.sleep(0.01)
    return response.json()


def test_a_fresh_install_from_the_installers_file_to_an_administrator_on_the_config_page(tmp_path, monkeypatch, capsys,
                                                                                         caplog):
    monkeypatch.delenv("CISCO_PDM_CONFIG", raising=False)
    caplog.set_level(logging.DEBUG)
    fake = FakeCiscoApps("cisco-pdm", timezone="Europe/Paris")  # its own setup is not done yet
    fake.set_cucm(publisher="")
    monkeypatch.setattr(cli, "CiscoApps", lambda key: fake.client())
    asked = []

    def cucm(request):  # every logon CUCM gets, by any client
        asked.append(request.headers["Authorization"])
        return httpx.Response(401)

    transport = httpx.MockTransport(cucm)
    monkeypatch.setattr(shared, "AxlClient", lambda *a, **k: AxlClient(*a, transport=transport, retry_delay=0, **k))
    monkeypatch.setattr(shared, "RisClient", lambda *a, **k: RisClient(*a, transport=transport, **k))
    states = []
    real_create_app = server_module.create_app
    monkeypatch.setattr(server_module, "create_app", lambda state, **k: states.append(state) or real_create_app(state, **k))
    seen = []

    # ----- 1. the bootstrap file, and no database ----------------------------------------------
    config, database = installers_bootstrap(tmp_path)
    cfg = cli.effective_config(config)
    assert not database.exists()  # effective_config reads the file alone, creates nothing
    assert cfg.web.admin_base_url == BASE and cfg.web.listen_socket == SOCKET and cfg.database.path == database
    assert cfg.web.phone_base_url == PHONE_URL  # suggested from the config page's host
    assert all(cfg.origins[key] == "default" for key in PAGE_SETTINGS) and cfg.notes == ()  # the file sets none

    # ----- 2. the service before CUCM is set up in cisco-apps ------------------------------------
    def before_cucm(client):
        health = ready(client)
        assert health["login (cisco-apps)"] == "answers" and health["cucm"] == "not set up yet in cisco-apps"
        assert health["ready"] is False
        if os.name == "posix":  # it keeps passwords: Cisco PDM's own user only
            assert stat.S_IMODE(database.stat().st_mode) == 0o600
        for page in ("dir", "search"):  # no CUCM read yet: the Default Screen Language, English unless set
            screen = client.get(f"/phone/{page}?name=SEP000000000001&d=%2B33140000101", headers={"X-Cisco-Pdm-Https": ""})
            assert screen.status_code == 200 and "Service unavailable" in screen.text, screen.text
        assert client.get("/ui/").headers["location"] == f"{BASE}/about"
        assert client.get("/ui/about").headers["location"] == f"{SITE}/?app=cisco-pdm"  # the host's login page
        client.cookies.set(COOKIE, fake.log_in("jdupont", "Jeanne Dupont"), domain=HOST, path="/")
        about = client.get("/ui/about")
        assert about.status_code == 200 and "Cisco Phone Directories Manager" in words(about)
        assert "<b>Jeanne Dupont</b>" in about.text
        page = client.get("/ui/settings/phones")
        saved = client.post("/ui/settings/phones/save", data={**form_of(page), "phones-language": "fr"}, headers=ORIGIN)
        assert saved.status_code == 303
        for path in ("/ui/n/", "/ui/s/", "/ui/settings/phones", "/ui/settings/cucm", "/ui/line-services"):
            page = client.get(path)
            assert page.status_code == 200, path
            seen.append(page.text)
        # Somebody sets CUCM up on Cisco Apps Administration: the next page asked tells Cisco PDM so.
        fake.set_cucm(publisher=PUBLISHER, api_user="cisco-apps-api", password=PASSWORD)
        client.get("/ui/about")
        for _ in range(500):
            if states[-1].restart_requested:
                break
            time.sleep(0.01)

    servers = served(monkeypatch, before_cucm)
    assert cli.serve(cfg) == RESTART_EXIT  # systemd starts it again
    assert servers[-1].should_exit and states[-1].axl is None and asked == []

    # ----- 3. started again, even without cisco-apps ------------------------------------------------
    fake.down = True

    def with_cucm(client):
        for _ in range(500):
            if asked:
                break
            time.sleep(0.01)
        health = ready(client)
        assert health["cucm"] == "set up" and health["login (cisco-apps)"] == "does not answer"
        assert states[-1].cfg.phones.language == "fr" and str(shared.zone(states[-1].shared)) == "Europe/Paris"

    served(monkeypatch, with_cucm)
    assert cli.serve(cli.effective_config(config)) == 0
    # CUCM refused that password (this fake one does): asked once, by the first read of all, and no more.
    assert [base64.b64decode(a.split()[1]).decode() for a in asked] == [f"cisco-apps-api:{PASSWORD}"]

    # ----- 4. the commands --------------------------------------------------------------------
    fake.down = False
    assert cli.main(["-c", str(config), "check", "--login"]) == 0
    out = capsys.readouterr().out
    assert f"CUCM publisher {PUBLISHER}, time zone Europe/Paris" in out and "Settings       1 set on the config page" in out
    seen.append(out)
    assert cli.main(["-c", str(config), "settings"]) == 0
    out = capsys.readouterr().out
    assert '"fr"' in out and "by jdupont)" in out
    seen.append(out)
    assert len(asked) == 1  # neither asked CUCM
    for text in (*seen, caplog.text):
        assert PASSWORD not in text
