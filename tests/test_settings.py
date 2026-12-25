"""Settings set on the config page (kept in the database; config.toml holds only the bootstrap
ones), the restart that applies them, and what serve() starts with."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
import uvicorn

from ciscopdm import cli
from ciscopdm import config as config_mod
from ciscopdm import server as server_module
from ciscopdm.config import BOOTSTRAP, PAGE_SETTINGS, ConfigError
from ciscopdm.server import RESTART_EXIT, State
from ciscopdm.store import Store, StoreError
from tests.conftest import SHARED

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


def bootstrap(tmp_path):
    """A bootstrap file as the installer writes it."""
    path = tmp_path / "config.toml"
    path.write_text(f"""
[web]
admin_base_url = "https://svc.example.test/pdm"
listen_socket = ""
[database]
path = "{(tmp_path / 'cisco-pdm.db').as_posix()}"
""", encoding="utf-8")
    return path


def test_the_page_settings_and_the_bootstrap_ones_do_not_overlap():
    assert not set(PAGE_SETTINGS) & set(BOOTSTRAP)
    assert set(BOOTSTRAP) == {"database.path", "web.listen_socket", "web.listen_host", "web.listen_port",
                              "web.trusted_proxies", "web.admin_base_url"}
    assert "web.phone_base_url" in PAGE_SETTINGS and "cucm.risport_nodes" in PAGE_SETTINGS


def test_settings_come_from_the_database_and_say_where_they_come_from(tmp_path):
    path = bootstrap(tmp_path)
    cfg = config_mod.load(path, {"cucm.risport_nodes": ["cucm2.example.test"], "phones.language": "en"})
    assert cfg.phones.language == "en" and cfg.cucm.risport_nodes == ("cucm2.example.test",)
    assert cfg.origins["cucm.risport_nodes"] == "database" and cfg.origins["cucm.device_ownership"] == "default"
    assert cfg.origins["phones.dial_format"] == "default"
    with pytest.raises(ConfigError, match="phones.language must be one of"):  # validated as at start
        config_mod.load(path, {"phones.language": "it"})  # no phone screens in Italian
    with pytest.raises(ConfigError, match="may not set: database.path"):  # bootstrap settings stay in the file
        config_mod.load(path, {"database.path": "/tmp/x"})


def test_the_store_keeps_settings_and_secrets_together(tmp_path):
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        store.set_settings({"phones.language": "fr", "cucm.risport_nodes": ["n1"]}, by="axladmin",
                           secrets={"stalwart_lab": "pw"})
        assert store.settings() == {"phones.language": "fr", "cucm.risport_nodes": ["n1"]}
        assert store.secret("stalwart_lab") == "pw" and store.setting_info()["phones.language"][1] == "axladmin"
        store.set_settings({"phones.language": None})  # back to the default
        assert "phones.language" not in store.settings()
        with pytest.raises(StoreError):
            store.set_settings({}, secrets={"stalwart_lab": ""})
    finally:
        store.close()


def test_the_effective_configuration_reads_the_database(tmp_path):
    path = bootstrap(tmp_path)
    assert cli.effective_config(path).phones.language == "en"  # no database yet: the defaults
    store = Store(tmp_path / "cisco-pdm.db")
    store.set_settings({"phones.language": "de"})
    store.close()
    cfg = cli.effective_config(path)
    assert cfg.phones.language == "de" and cfg.origins["phones.language"] == "database"


def test_a_restart_asked_for_by_the_config_page(tmp_path):
    cfg = config_mod.load(bootstrap(tmp_path))
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        state = State(cfg, store=store)
        assert state.request_restart() is False  # nothing can restart it here (no serve())
        stopped = []
        state.on_restart = lambda: stopped.append(True)
        assert state.request_restart() is True and stopped and state.restart_requested
        assert RESTART_EXIT == 75
    finally:
        store.close()


def serve(tmp_path, monkeypatch, during=lambda state: None):
    """cli.serve() with uvicorn's server and the app replaced: (its exit status, the state it built, the views)."""
    built = {}

    class Server:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            during(built["state"])

    def create_app(state, *, admin=None):
        built["state"], built["admin"] = state, admin
        return object()

    monkeypatch.setattr(server_module, "create_app", create_app)
    monkeypatch.setattr(uvicorn, "Server", Server)
    status = cli.serve(cli.effective_config(bootstrap(tmp_path)))
    return status, built["state"], built["admin"]


def test_serve_starts_before_cisco_apps_ever_answered(tmp_path, monkeypatch):
    """A new install: no CUCM client yet, the pages and the phone service all the same."""
    status, state, admin = serve(tmp_path, monkeypatch)
    try:
        assert status == 0 and state.axl is None and state.ris is None and admin is not None
        assert state.apps.key == "cisco-pdm" and state.shared.publisher == ""
    finally:
        state.store.close()


def test_serve_starts_with_the_settings_cisco_apps_last_gave(tmp_path, monkeypatch):
    """The phones' data is read from CUCM again after a restart, even if cisco-apps does not answer then."""
    store = Store(tmp_path / "cisco-pdm.db")
    store.keep_shared_settings(SHARED.dump())
    store.close()
    status, state, _ = serve(tmp_path, monkeypatch, during=lambda state: state.request_restart())
    try:
        assert status == RESTART_EXIT  # systemd starts it again
        assert state.axl.url == f"https://{SHARED.publisher}:8443/axl/" and state.ris is not None
        assert state.shared == SHARED
    finally:
        asyncio.run(state.axl.aclose())
        asyncio.run(state.ris.aclose())
        state.store.close()


def test_settings_that_cannot_be_read_any_more_are_asked_again(tmp_path, monkeypatch):
    store = Store(tmp_path / "cisco-pdm.db")
    store.keep_shared_settings("not what Settings.dump writes")
    store.close()
    status, state, _ = serve(tmp_path, monkeypatch)
    state.store.close()
    assert status == 0 and state.axl is None and state.shared.publisher == ""


def test_the_example_configuration_still_loads():
    cfg = config_mod.load(EXAMPLE)  # the bootstrap settings only
    assert all(cfg.origins[k] == "default" for k in PAGE_SETTINGS) and cfg.notes == ()


def test_refuse_root_only_for_a_database_of_another_user(tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    owned = tmp_path / "db"
    owned.mkdir()

    class Stat:
        st_uid = 1001

    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **k: Stat() if self == owned else real_stat(self, *a, **k))
    with pytest.raises(ConfigError, match="not as root"):
        cli.refuse_root(owned / "cisco-pdm.db")
    cli.refuse_root(tmp_path / "missing" / "cisco-pdm.db")  # not there yet: nothing to spoil
    assert time.time() > 0
