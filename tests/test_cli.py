import argparse
import asyncio
import dataclasses
from pathlib import Path

from ciscoapps_client.testing import FakeCiscoApps

from ciscopdm import cli, config
from ciscopdm.cucm import linejob, soap
from ciscopdm.cucm.inventory import load_inventory
from tests.conftest import SHARED
from tests.test_inventory import FakeAxl

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
# The settings the tests' Cisco PDM has on its config page (the database's): the example file
# holds only the bootstrap settings.
EXAMPLE_SETTINGS = {
    "web.phone_base_url": "http://svc.example.net/pdm",
}


class FailingRis:
    async def select(self, names):
        raise soap.CucmRateLimited("Exceeded allowed rate for Reatime information")


class FakeContext(cli.Context):
    def __init__(self, cfg, db):
        super().__init__(cfg)
        self._axl = FakeAxl()
        self._ris = FailingRis()
        self._shared = SHARED  # CUCM is the fake one: set up
        self.fake = FakeCiscoApps("cisco-pdm", password=True)  # the common login, as `check` asks it
        self._apps = self.fake.client()
        self._db = db
        # The local service's /health (never asked for real): running with the saved settings.
        self.health = {"ready": True, "line_settings": linejob.line_settings(cfg), cli.HEALTH_STOPPED: [],
                       cli.HEALTH_PAUSED: []}

    async def inventory(self):
        return await load_inventory(self._axl, "FR")

    async def local_health(self):
        return self.health

    async def aclose(self):
        if self._store is not None:
            self._store.close()


def make(tmp_path):
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    cfg = dataclasses.replace(cfg, database=config.DatabaseConfig(tmp_path / "db"))
    return cfg, FakeContext(cfg, tmp_path / "db")


def run(func, cfg, ctx, **kw):
    async def go():
        try:
            return await func(cfg, argparse.Namespace(**kw), ctx)
        finally:
            await ctx.aclose()

    return asyncio.run(go())


def test_device_still_shows_cucm_data_when_risport_fails(tmp_path, capsys):
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_device, cfg, ctx, name="sep000000000002") == 0
    out = capsys.readouterr().out
    assert "Owner User ID:    dlee" in out
    assert "-> +33140000102" in out
    assert "RisPort70 could not tell (Exceeded allowed rate" in out


def test_csv_import_label_and_sources(tmp_path, capsys):
    csv_file = tmp_path / "clients.csv"
    csv_file.write_text("Dupont;01 23 45 67 89\nMartin;n/a\n", encoding="utf-8")
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_csv_import, cfg, ctx, number="01 99 00 26 27", file=str(csv_file), name=None, replace=None) == 0
    assert "1 contacts imported, 1 line(s) skipped" in capsys.readouterr().out

    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_directory_label, cfg, ctx, number="+33199002627", label="Bureau 20A") == 0
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_directory_list, cfg, ctx) == 0
    out = capsys.readouterr().out
    assert "+33199002627" in out and "Bureau 20A" in out and "1 contacts" in out

    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_csv_import, cfg, ctx, number="+33199002627", file=str(csv_file), name=None, replace=1) == 0
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_source_list, cfg, ctx, number=None) == 0
    out = capsys.readouterr().out
    assert out.count("clients.csv") == 1  # replaced, not added


def test_the_example_sets_no_stalwart_server_and_says_where_they_are():
    """Stalwart servers and their app passwords are set on the config page: the example
    file has no [[stalwart]] block (not even commented) and no secret for them."""
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "[[stalwart]]" not in text and "stalwart_" not in text
    words = " ".join(line.lstrip("# ") for line in text.splitlines())
    assert "set on the config page" in words and "System > Stalwart Servers" in words
    assert config.load(EXAMPLE).notes == ()  # nothing obsolete in it


def test_main_reports_config_errors(tmp_path, capsys):
    bad = tmp_path / "c.toml"
    bad.write_text('[web]\nadmin_base_url = "http://svc.example.net/pdm"\n', encoding="utf-8")
    assert cli.main(["-c", str(bad), "report"]) == 2
    assert "web.admin_base_url must be an https:// address" in capsys.readouterr().err


def test_csv_import_from_standard_input(tmp_path, capsys, monkeypatch):
    import io
    import sys

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Dupont;0 06 12 34 56 78\n")))
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_csv_import, cfg, ctx, number="+33199002627", file="-", name="Clients", replace=None) == 0
    assert "1 contacts imported" in capsys.readouterr().out
    cfg, ctx = make(tmp_path)
    assert ctx.store.contacts_by_directory()["+33199002627"][0].number == "+33612345678"  # outside prefix removed
    ctx.store.close()


def test_csv_import_records_the_real_file_name(tmp_path, monkeypatch):
    """The source page shows the last file imported: never the source's name, none for standard input."""
    import io
    import sys

    csv_file = tmp_path / "clients-2026.csv"
    csv_file.write_text("Dupont;0140000000\n", encoding="utf-8")
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_csv_import, cfg, ctx, number="+33140000101", file=str(csv_file), name="Clients", replace=None) == 0
    cfg, ctx = make(tmp_path)
    (source,) = ctx.store.sources("+33140000101")
    assert (source.label, source.settings) == ("Clients", {"file": "clients-2026.csv"})
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Martin;0140000001\n")))
    assert run(cli.cmd_csv_import, cfg, ctx, number="+33140000101", file="-", name=None, replace=source.id) == 0
    cfg, ctx = make(tmp_path)
    assert ctx.store.source(source.id).settings == {}  # standard input: no stale file name
    assert run(cli.cmd_csv_import, cfg, ctx, number="+33140000101", file=str(csv_file), name=None, replace=source.id) == 0
    cfg, ctx = make(tmp_path)
    assert ctx.store.source(source.id).settings == {"file": "clients-2026.csv"}
    ctx.store.close()
