"""The command line about the settings: cisco-pdm settings (every setting and where it comes from, never a
password), cisco-pdm check (the common login, then CUCM), and the error texts that send to the page to use."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import logging
import re
from collections.abc import Iterator
from pathlib import Path

import httpx
from ciscoapps_client.testing import PUBLISHER

from ciscopdm import cli
from ciscopdm import config as config_mod
from ciscopdm.config import BOOTSTRAP, PAGE_SETTINGS
from ciscopdm.store import Store
from tests.conftest import SHARED
from tests.test_cli import EXAMPLE, EXAMPLE_SETTINGS, FakeContext, make, run

URL = "https://svc.example.test/pdm"
STALWART_SECRET = "app_" + "k" * 36
SOCKET = "/run/cisco-apps.d/cisco-pdm/apps.sock"


def config_file(tmp_path: Path, extra: str = "") -> Path:
    """A bootstrap file as the installer writes it, and a database with the phones' address set on the config page."""
    path = tmp_path / "config.toml"
    text = f"""
[database]
path = "{(tmp_path / 'cisco-pdm.db').as_posix()}"
[web]
listen_socket = ""
admin_base_url = "{URL}"
"""
    path.write_text(text + extra, encoding="utf-8")
    with db(tmp_path) as store:
        store.set_settings({"web.phone_base_url": "http://svc.example.test/pdm"})
    return path


@contextlib.contextmanager
def db(tmp_path: Path) -> Iterator[Store]:
    """The database, between two commands."""
    store = Store(tmp_path / "cisco-pdm.db")
    try:
        yield store
    finally:
        store.close()


def main(capsys, *argv: str) -> tuple[int, str, str]:
    status = cli.main(list(argv))
    out, err = capsys.readouterr()
    return status, out, err


# ----- cisco-pdm settings ------------------------------------------------------------------


def setting_lines(out: str) -> dict[str, str]:
    """cisco-pdm settings: {key: its line}."""
    found = {}
    for line in out.splitlines():
        match = re.match(r"  ([a-z_]+\.[a-z_]+) ", line)
        if match:
            assert match.group(1) not in found, f"{match.group(1)} listed twice"
            found[match.group(1)] = line
    return found


def test_settings_lists_every_setting_with_its_value_and_origin(tmp_path, capsys):
    path = config_file(tmp_path, extra='[phones]\nlanguage = "fr"\n')  # ignored: a page setting
    with db(tmp_path) as store:
        store.set_settings({"phones.language": "en", "cucm.risport_nodes": ["sub.example.test"]}, by="axladmin")
        store.set_settings({"cucm.inventory_refresh_seconds": 900})  # no one named: from the setup, say
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    lines = setting_lines(out)
    assert set(lines) == set(PAGE_SETTINGS) | set(BOOTSTRAP)
    assert re.search(r'"en"\s+database \(set on the config page \d{4}-\d\d-\d\dT[^ ]+ by axladmin\)$',
                     lines["phones.language"])  # never the file's "fr"
    assert re.search(r'\["sub\.example\.test"\]\s+database \(set on the config page', lines["cucm.risport_nodes"])
    assert re.search(r"900\s+database \(set on the config page [^ ]+\)$", lines["cucm.inventory_refresh_seconds"])
    assert re.search(r'"e164"\s+default$', lines["phones.dial_format"])
    assert re.search(r"true\s+default$", lines["phones.check_subscriptions"])
    assert f'"{URL}"' in lines["web.admin_base_url"]
    # Grouped by the config page's menu entry that sets them.
    menus = [out.index(f"\n{menu}\n") for menu in cli.SETTING_MENUS]
    assert menus == sorted(menus)
    assert menus[0] < out.index("  cucm.device_ownership") < menus[1] < out.index("  phones.language")
    assert len(menus) == 2
    # The bootstrap keys, first; the file's page setting, ignored, named before them.
    note = out.index("WARNING: config.toml still sets phones.language: ignored, it is set on the config page only "
                     "(System > Phone Settings). Remove it from config.toml (set it there first if it is not set yet).")
    assert out.index("Configuration file") < note < out.index("  database.path") < menus[0]
    assert "Origins: database = set on the config page; default = Cisco PDM's own" in out
    assert "file" not in out.replace("Configuration file", "").replace("from config.toml", "")
    assert out.rstrip().endswith("The administrators, CUCM's settings and the time zone: cisco-apps (Navigation > Cisco Apps "
                                 "Administration).")


def test_settings_never_prints_a_password(tmp_path, capsys, caplog):
    path = config_file(tmp_path)
    with db(tmp_path) as store:
        store.keep_shared_settings(SHARED.dump())
        store.set_secret("stalwart_lab", STALWART_SECRET, by="axladmin")
    with caplog.at_level(logging.DEBUG):
        status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and SHARED.password
    for secret in (SHARED.password, STALWART_SECRET):
        assert secret not in out + err + caplog.text


def test_settings_lists_the_line_service_writes_per_phone(tmp_path, capsys):
    """phones.line_writes_per_day, under System > Phone Settings: its default, then the value saved on the page."""
    path = config_file(tmp_path)
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    assert re.search(r"  phones\.line_writes_per_day\s+2\s+default$", setting_lines(out)["phones.line_writes_per_day"])
    phones = out.index(f"\n{config_mod.PHONES_MENU}\n")
    assert phones < out.index("  phones.line_writes_per_day")
    with db(tmp_path) as store:
        store.set_settings({"phones.line_writes_per_day": 5}, by="axladmin")
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    assert re.search(r"\s5\s+database \(set on the config page \d{4}-\d\d-\d\dT[^ ]+ by axladmin\)$",
                     setting_lines(out)["phones.line_writes_per_day"])


def test_settings_lists_the_directory_sync_interval(tmp_path, capsys):
    """phones.line_sync_minutes, under System > Phone Settings before the writes per phone: its default,
    then the value saved on the page."""
    path = config_file(tmp_path)
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    assert re.search(r"  phones\.line_sync_minutes\s+10\s+default$", setting_lines(out)["phones.line_sync_minutes"])
    assert (out.index(f"\n{config_mod.PHONES_MENU}\n") < out.index("  phones.line_sync_minutes")
            < out.index("  phones.line_writes_per_day"))
    with db(tmp_path) as store:
        store.set_settings({"phones.line_sync_minutes": 1}, by="axladmin")
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    assert re.search(r"\s1\s+database \(set on the config page \d{4}-\d\d-\d\dT[^ ]+ by axladmin\)$",
                     setting_lines(out)["phones.line_sync_minutes"])


def test_settings_lists_the_devices_left_out_of_line_services(tmp_path, capsys):
    """phones.line_services_excluded, under System > Phone Settings after the writes per phone: empty
    by default, then the list saved on the page."""
    path = config_file(tmp_path)
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    assert re.search(r"  phones\.line_services_excluded\s+\[\]\s+default$",
                     setting_lines(out)["phones.line_services_excluded"])
    assert out.index("  phones.line_writes_per_day") < out.index("  phones.line_services_excluded")
    with db(tmp_path) as store:
        store.set_settings({"phones.line_services_excluded": ["SEP00CC00000001", "SEP500000000001"]}, by="axladmin")
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    assert re.search(r'\["SEP00CC00000001", "SEP500000000001"\]\s+database \(set on the config page ',
                     setting_lines(out)["phones.line_services_excluded"])


def test_settings_values_never_reach_the_terminal_as_control_characters(tmp_path):
    cfg = config_mod.load(config_file(tmp_path))
    odd = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, phone_base_url="x\x1b]0;title\x07\x9b2J"))
    text = cli.setting_text(odd, "web.phone_base_url")
    assert not any(c in text for c in "\x1b\x07\x9b") and "\\u001b" in text and "\\x9b" in text


def test_the_settings_are_grouped_as_the_config_pages_group_them():
    """cisco-pdm settings and the error texts name the page that sets each setting, as the
    config page has them (web/settings.py)."""
    from ciscopdm.web.settings import PAGES

    for page in PAGES.values():  # the command line is English: the pages' English names
        for key in page.keys:
            assert cli.setting_menu(key) == f"System > {page.title}", key
    assert {cli.setting_menu(k) for k in PAGE_SETTINGS} == set(cli.SETTING_MENUS)


# ----- cisco-pdm check ---------------------------------------------------------------------


def lines_of(capsys):
    return capsys.readouterr().out.splitlines()


def test_check_stops_at_cucm_while_it_is_not_set_up(tmp_path, capsys):
    cfg, ctx = make(tmp_path)
    ctx.fake.set_cucm(publisher="", api_user="", password="")
    assert run(cli.cmd_check, cfg, ctx, login=False) == 1
    lines = lines_of(capsys)
    assert lines[0] == f"Configuration  {EXAMPLE}"
    assert f"Login          cisco-apps answers on {SOCKET}: CUCM publisher not set up yet, time zone the server's" in lines
    assert f"CUCM           not checked: {cli.NO_CUCM}" in lines
    assert lines[-1] == f"Database       {tmp_path / 'db'}:0 directories"

    cfg, ctx = make(tmp_path)  # set up, but the account is not for Cisco PDM: its product file lacks cucm_password
    ctx.fake.set_cucm(password="")
    assert run(cli.cmd_check, cfg, ctx, login=False) == 1
    assert f"CUCM           not checked: {cli.NO_ACCOUNT}" in lines_of(capsys)


def test_check_login_asks_nothing_of_cucm(tmp_path, capsys):
    """The installer's last step, tried until it answers: CUCM's password must not be sent ten times."""
    cfg, ctx = make(tmp_path)
    ctx._axl = ctx._ris = None  # used: AttributeError
    assert run(cli.cmd_check, cfg, ctx, login=True) == 0
    lines = lines_of(capsys)
    assert lines[-1].startswith(f"Login          cisco-apps answers on {SOCKET}: CUCM publisher {PUBLISHER}")
    cfg, ctx = make(tmp_path)
    ctx.fake.set_cucm(publisher="", api_user="", password="")  # its own setup is not done: it answers all the same
    assert run(cli.cmd_check, cfg, ctx, login=True) == 0
    cfg, ctx = make(tmp_path)
    ctx.fake.down = True
    assert run(cli.cmd_check, cfg, ctx, login=True) == 1
    assert (f"Login          cisco-apps does not answer on {SOCKET}: nobody can log in (systemctl status cisco-apps)"
            in lines_of(capsys))


def checked(tmp_path, monkeypatch):
    from tests.test_stalwart_cli import CheckAxl

    async def services(axl):
        raise cli.soap.CucmError("not read in this test")

    async def probe(axl):
        return []

    class Ris:
        async def select(self, names):
            return argparse.Namespace(devices={}, complete=True, problems=[])

        async def aclose(self):
            pass

    monkeypatch.setattr(cli, "load_services", services)
    monkeypatch.setattr(cli, "probe_catalog", probe)
    cfg = config_mod.load(EXAMPLE, {**EXAMPLE_SETTINGS, "phones.language": "en", "cucm.device_ownership": "owner"})
    cfg = dataclasses.replace(cfg, database=config_mod.DatabaseConfig(tmp_path / "db"))
    ctx = FakeContext(cfg, tmp_path / "db")
    ctx._axl, ctx._ris = CheckAxl(), Ris()
    return cfg, ctx


def test_check_says_where_the_settings_come_from(tmp_path, capsys, monkeypatch):
    cfg, ctx = checked(tmp_path, monkeypatch)
    assert run(cli.cmd_check, cfg, ctx, login=False) == 0
    lines = lines_of(capsys)
    defaults = len(PAGE_SETTINGS) - len(EXAMPLE_SETTINGS) - 2
    assert lines[1] == (f"Settings       {len(EXAMPLE_SETTINGS) + 2} set on the config page, {defaults} default "
                        "(see \"cisco-pdm settings\")")


def test_check_without_cisco_apps_tests_cucm_with_the_settings_it_kept(tmp_path, capsys, monkeypatch):
    cfg, ctx = checked(tmp_path, monkeypatch)
    ctx.fake.down, ctx._shared = True, None
    ctx.store.keep_shared_settings(SHARED.dump())
    assert run(cli.cmd_check, cfg, ctx, login=False) == 1  # nobody can log in
    lines = lines_of(capsys)
    assert any(line.startswith("Login          cisco-apps does not answer on") for line in lines)
    assert any(line.startswith("AXL            ") and "OK" in line for line in lines)


# ----- error texts that send to the page to use ---------------------------------------------


def test_a_command_before_cucm_is_set_up_says_where_to_set_it(tmp_path, capsys):
    status, _, err = main(capsys, "-c", str(config_file(tmp_path)), "report")
    assert status == 2 and "Traceback" not in err
    assert err.strip().endswith("CUCM is not set up yet: set it on Cisco Apps Administration (System > CUCM Settings); the "
                                "service then gives it to these commands")


def test_error_texts_name_the_config_page(tmp_path, capsys, monkeypatch):
    assert cli.set_on_page("web.phone_base_url") == "the config page (System > Phone Settings)"
    assert "System > CUCM Refresh Settings" in cli.set_on_page("cucm.risport_nodes")
    cfg = config_mod.load(EXAMPLE)
    long = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, phone_base_url="http://" + "a" * 200))
    assert "System > Phone Settings" in cli.phone_url_warning(long)
    off = dataclasses.replace(cfg, phones=dataclasses.replace(cfg.phones, check_subscriptions=False))
    assert cli.subscription_check_line(off).startswith("WARNING: subscription check off (phones.check_subscriptions, "
                                                       "System > Phone Settings)")

    # additional url without Cisco PDM's address for phones
    path = config_file(tmp_path)
    path.write_text(path.read_text(encoding="utf-8").replace(URL, ""), encoding="utf-8")  # its default is that host
    with db(tmp_path) as store:
        store.set_settings({"web.phone_base_url": None})
        key = store.add_shared("Fournisseurs")
    status, _, err = main(capsys, "-c", str(path), "additional", "url", key)
    assert status == 2 and "web.phone_base_url is not set" in err and "System > Phone Settings" in err

    # a CUCM address httpx cannot use
    async def bad(cfg, args, ctx):
        raise httpx.InvalidURL("Invalid port: 'x'")

    monkeypatch.setattr(cli, "cmd_report", bad)
    status, _, err = main(capsys, "-c", str(path), "report")
    assert status == 2 and "System > CUCM Settings" in err and "Invalid port" in err


def test_the_help_names_the_commands_that_exist():
    text = cli.__doc__
    assert "cisco-pdm check [--login]" in text and "cisco-pdm settings" in text
    parser = cli._parser()
    assert parser.parse_args(["settings"]).func is cli.cmd_settings
    assert parser.parse_args(["check"]).login is False and parser.parse_args(["check", "--login"]).login is True
    for gone in ("setup-code", "admins"):
        assert f"cisco-pdm {gone}" not in text
