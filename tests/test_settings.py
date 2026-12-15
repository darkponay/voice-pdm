"""Settings set on the config page (kept in the database; config.toml holds only the bootstrap
ones), CUCM's password from the database, the setup wizard's one-time code, setup mode and
the restart that applies saved settings."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from ciscopdm import cli
from ciscopdm import config as config_mod
from ciscopdm.config import BOOTSTRAP, PAGE_SETTINGS, ConfigError
from ciscopdm.secrets import SecretError
from ciscopdm.server import RESTART_EXIT, State
from ciscopdm.store import Store, StoreError

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


# CUCM, and the phones' address, as the setup wizard sets them on the config page (in the database).
CUCM = {"cucm.publisher": "cucm-pub.example.test", "cucm.api_user": "cisco-pdm-api",
        "web.phone_base_url": "http://svc.example.test/pdm"}


def bootstrap(tmp_path):
    """A bootstrap file as the installer writes it (no CUCM setting: setup mode)."""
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
    assert "cucm.publisher" in PAGE_SETTINGS and "web.admin_groups" in PAGE_SETTINGS


def test_settings_come_from_the_database_and_say_where_they_come_from(tmp_path):
    path = bootstrap(tmp_path)
    cfg = config_mod.load(path, {"cucm.publisher": "cucm2.example.test", "phones.language": "en"})
    assert cfg.cucm.publisher == "cucm2.example.test" and cfg.phones.language == "en"
    assert cfg.cucm.risport_nodes == ("cucm2.example.test",)
    assert cfg.origins["cucm.publisher"] == "database" and cfg.origins["cucm.api_user"] == "default"
    assert cfg.origins["phones.dial_format"] == "default"
    with pytest.raises(ConfigError, match="phones.language must be one of"):  # validated as at start
        config_mod.load(path, {"phones.language": "it"})  # no phone screens in Italian
    with pytest.raises(ConfigError, match="may not set: database.path"):  # bootstrap settings stay in the file
        config_mod.load(path, {"database.path": "/tmp/x"})


def test_a_new_install_parses_without_cucm(tmp_path):
    cfg = config_mod.load(bootstrap(tmp_path))
    assert not cfg.cucm_set and cfg.cucm.publisher == "" and cfg.origins["cucm.publisher"] == "default"


def test_a_pasted_ca_certificate_is_checked(tmp_path):
    path = bootstrap(tmp_path)
    with pytest.raises(ConfigError, match="PEM certificates"):
        config_mod.load(path, {"cucm.ca_pem": "not a certificate"})


def test_the_store_keeps_settings_and_secrets_together(tmp_path):
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        store.set_settings({"cucm.publisher": "a.example.test", "web.admin_groups": ["G1"]}, by="setup",
                           secrets={"cucm_password": "pw"})
        assert store.settings() == {"cucm.publisher": "a.example.test", "web.admin_groups": ["G1"]}
        assert store.secret("cucm_password") == "pw" and store.setting_info()["cucm.publisher"][1] == "setup"
        store.set_settings({"cucm.publisher": None})  # back to the default
        assert "cucm.publisher" not in store.settings()
        with pytest.raises(StoreError):
            store.set_settings({}, secrets={"cucm_password": ""})
    finally:
        store.close()


def test_the_effective_configuration_reads_the_database(tmp_path):
    path = bootstrap(tmp_path)
    assert cli.effective_config(path).cucm.publisher == ""  # no database yet: the defaults
    store = Store(tmp_path / "cisco-pdm.db")
    store.set_settings({"cucm.publisher": "other.example.test"})
    store.close()
    cfg = cli.effective_config(path)
    assert cfg.cucm.publisher == "other.example.test" and cfg.origins["cucm.publisher"] == "database"


def test_cucms_password_comes_from_the_database_only(tmp_path, monkeypatch):
    """Not from the environment, a systemd credential or a secrets folder, as older versions
    read it: none of them is ever read."""
    path = bootstrap(tmp_path)
    cfg = config_mod.load(path, CUCM)
    old = tmp_path / "secrets"
    old.mkdir()
    (old / "cucm_password").write_text("from-file\n", encoding="utf-8")
    monkeypatch.setenv("CISCO_PDM_CUCM_PASSWORD", "from-env")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(old))
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        assert cli.cucm_password_origin(cfg, store) == "" and cli.setup_needs(cfg, store) == ["its password"]
        with pytest.raises(SecretError, match="set nowhere: Cisco PDM is in setup mode") as refused:
            cli.cucm_password(cfg, store)
        assert "secret" not in str(refused.value) and "from-" not in str(refused.value)
        assert cli.password_origin_text(cfg, store) == "not set"
        store.set_secret("cucm_password", "from-page", by="admin")
        assert cli.cucm_password(cfg, store) == "from-page" and cli.cucm_password_origin(cfg, store) == "database"
        assert cli.password_origin_text(cfg, store).startswith("set on the config page ")
        assert cli.password_origin_text(cfg, store).endswith(" by admin")
        with pytest.raises(ConfigError, match="setup-code"):  # CUCM not set up: no password to look for
            cli.cucm_password(config_mod.load(path), store)
    finally:
        store.close()


def test_a_setup_code_works_once_for_an_hour_and_wrong_ones_never_end_it(tmp_path):
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        assert not store.check_setup_code("anything") and not store.setup_code_valid()
        code = store.new_setup_code()
        assert len(code) == 19 and code.count("-") == 3 and store.setup_code_valid()
        assert store.check_setup_code(code.upper().replace("-", " "))  # case, spaces, dashes do not matter
        assert store.check_setup_code(code)  # still valid until the wizard ends
        store.use_setup_code()
        assert not store.check_setup_code(code)
        code = store.new_setup_code()
        for _ in range(20):  # wrong codes change nothing (the wizard limits them per address)
            assert not store.check_setup_code("wrong")
        assert store.check_setup_code(code) and store.setup_code_valid()
        code = store.new_setup_code(seconds=-1)  # expired
        assert not store.check_setup_code(code) and not store.setup_code_valid()
        first = store.new_setup_code()
        second = store.new_setup_code()
        assert not store.check_setup_code(first) and store.check_setup_code(second)  # one code at a time
        raw = store._read("SELECT digest FROM setup_code")[0]["digest"]
        assert second not in raw and second.replace("-", "") not in raw  # only its digest is kept
    finally:
        store.close()


def test_setup_mode_is_not_ready_and_runs_no_cucm_job(tmp_path):
    cfg = config_mod.load(bootstrap(tmp_path))
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        state = State(cfg, store=store, setup_mode=True)
        info = state.health()
        assert info["ready"] is False and info["setup_mode"] is True

        import asyncio

        async def go():
            task = asyncio.create_task(state.run())
            await asyncio.sleep(0.2)
            task.cancel()

        asyncio.run(go())
        assert set(state.jobs) == {"index"}  # no inventory, registrations, services, sources...
    finally:
        store.close()


def test_a_restart_asked_for_by_the_config_page(tmp_path):
    cfg = config_mod.load(bootstrap(tmp_path), CUCM)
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


def test_serve_starts_in_setup_mode_without_cucm(tmp_path, monkeypatch):
    import uvicorn

    from ciscopdm import server as server_module

    built = {}

    class Server:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            built["state"].request_restart()  # as the wizard's “Finish”

    def create_app(state, *, admin=None):
        built["state"], built["admin"] = state, admin
        return object()

    monkeypatch.setattr(server_module, "create_app", create_app)
    monkeypatch.setattr(uvicorn, "Server", Server)
    cfg = cli.effective_config(bootstrap(tmp_path))
    try:
        assert cli.serve(cfg) == RESTART_EXIT  # systemd starts it again, now set up
        assert built["state"].setup_mode and built["state"].axl is None and built["admin"] is not None
    finally:
        built["state"].store.close()


def test_the_example_configuration_still_loads():
    cfg = config_mod.load(EXAMPLE)  # the bootstrap settings only: CUCM is set by the setup wizard
    assert not cfg.cucm_set and all(cfg.origins[k] == "default" for k in PAGE_SETTINGS) and cfg.notes == ()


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
