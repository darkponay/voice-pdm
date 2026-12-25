import re
from pathlib import Path

import pytest

from ciscopdm import config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


def test_example_config_loads():
    """The example is the bootstrap file only: every other setting has its default until it is
    set on the config page."""
    cfg = config.load(EXAMPLE)
    assert cfg.notes == ()
    assert set(cfg.origins.values()) == {"default"}
    assert cfg.cucm.risport_nodes == ()  # the publisher, which cisco-apps gives (shared.py)
    assert cfg.general.default_region == "FR"
    assert cfg.cucm.device_ownership == "both"
    assert cfg.phones.mra_policy == "reject"
    assert cfg.web.admin_base_url == "https://svc.example.net/pdm"


def _load(tmp_path, text="", settings=None):
    """The bootstrap file `text`, with the config page's `settings` (the database's)."""
    path = tmp_path / "c.toml"
    path.write_text(text, encoding="utf-8")
    return config.load(path, settings or {})


def test_bad_values(tmp_path):
    def load(settings=None, text=""):
        return _load(tmp_path, text, settings)

    with pytest.raises(config.ConfigError, match="device_ownership must be one of"):
        load({"cucm.device_ownership": "all"})
    with pytest.raises(config.ConfigError, match="not an IP address"):
        load({"phones.expressway_ips": ["exp1"]})
    with pytest.raises(config.ConfigError, match="unknown setting.*device_owner"):
        load(text='[cucm]\ndevice_owner = "owner"\n')  # typo must not fall back to the default
    with pytest.raises(config.ConfigError, match="unknown section.*phone"):
        load(text='[phone]\nmra_policy = "trust"\n')
    with pytest.raises(config.ConfigError, match="the United Kingdom is GB"):
        load({"general.default_region": "UK"})
    with pytest.raises(config.ConfigError, match="at least twice"):
        load({"cucm.registration_refresh_seconds": 600, "cucm.registration_max_age_seconds": 600})
    with pytest.raises(config.ConfigError, match="the config page may not set: database.path"):
        load({"database.path": "/tmp/x.db"})
    with pytest.raises(config.ConfigError, match="not found"):
        config.load(tmp_path / "missing.toml")
    bad = tmp_path / "latin1.toml"
    bad.write_bytes(b'[database]\npath = "/tmp/x.db"\n' + "# caf\xe9\n".encode("latin-1"))
    with pytest.raises(config.ConfigError, match="not UTF-8"):
        config.load(bad)


def test_expressway_ips_are_normalized(tmp_path):
    cfg = _load(tmp_path, settings={"phones.expressway_ips": ["::ffff:192.0.2.10", "fe80::1%eth0"]})
    assert {str(ip) for ip in cfg.phones.expressway_ips} == {"192.0.2.10", "fe80::1"}


def test_host_names_are_checked(tmp_path):
    def load(*nodes):
        return _load(tmp_path, settings={"cucm.risport_nodes": list(nodes)}).cucm.risport_nodes

    assert load("cucm-sub.example.net", "fd00::10") == ("cucm-sub.example.net", "fd00::10")
    assert load() == ()
    for bad in ("cucm.example.net:8443", "https://cucm.example.net", "cucm/axl"):
        with pytest.raises(config.ConfigError, match="risport_nodes: .*host name or IP address"):
            load(bad)


def test_ipv6_publisher_url_is_bracketed():
    from ciscopdm.cucm.axl import AxlClient

    assert AxlClient("fd00::10", "u", "p").url == "https://[fd00::10]:8443/axl/"


def test_web_and_phones_checks(tmp_path):
    cfg = _load(tmp_path, '[web]\nlisten_socket = "/run/cisco-pdm/http.sock"\n',
                {"phones.device_prefixes": ["sep", "ATA"]})
    assert cfg.web.listen_socket == "/run/cisco-pdm/http.sock" and cfg.phones.device_prefixes == ("SEP", "ATA")
    with pytest.raises(config.ConfigError, match="absolute path"):
        _load(tmp_path, '[web]\nlisten_socket = "http.sock"\n')
    with pytest.raises(config.ConfigError, match="device_prefixes"):
        _load(tmp_path, settings={"phones.device_prefixes": ["SEP*"]})


def test_line_service_writes_per_phone(tmp_path):
    """phones.line_writes_per_day, set on System > Phone Settings: 2 by default, from 1 to 24 (two
    writes of a phone are at least 60 minutes apart)."""
    default = _load(tmp_path)
    assert default.phones.line_writes_per_day == 2 and default.origins["phones.line_writes_per_day"] == "default"
    assert config.setting_menu("phones.line_writes_per_day") == config.PHONES_MENU
    for writes in (1, 24):
        cfg = _load(tmp_path, settings={"phones.line_writes_per_day": writes})
        assert cfg.phones.line_writes_per_day == writes and cfg.origins["phones.line_writes_per_day"] == "database"
    with pytest.raises(config.ConfigError, match="phones.line_writes_per_day must be at least 1"):
        _load(tmp_path, settings={"phones.line_writes_per_day": 0})
    with pytest.raises(config.ConfigError, match="phones.line_writes_per_day must be at most 24: two writes"):
        _load(tmp_path, settings={"phones.line_writes_per_day": 25})
    for bad in ("2", 2.0, True, None):
        with pytest.raises(config.ConfigError, match="phones.line_writes_per_day must be an integer"):
            _load(tmp_path, settings={"phones.line_writes_per_day": bad})
    # A page setting: in the file, ignored and reported.
    ignored = _load(tmp_path, "[phones]\nline_writes_per_day = 5\n")
    assert ignored.phones.line_writes_per_day == 2 and any("line_writes_per_day" in n for n in ignored.notes)


def test_directory_sync_interval(tmp_path):
    """phones.line_sync_minutes, set on System > Phone Settings just before the two other directory sync
    settings: the job's interval between passes, 10 minutes by default, from 1 to 60. A page setting: in
    the file, ignored and reported."""
    key = "phones.line_sync_minutes"
    default = _load(tmp_path)
    assert default.phones.line_sync_minutes == config.LINE_SYNC_MINUTES_DEFAULT == 10
    assert default.origins[key] == "default" and config.MAX_LINE_SYNC_MINUTES == 60
    assert config.setting_menu(key) == config.PHONES_MENU
    assert (config.PAGE_SETTINGS.index(key) + 1 == config.PAGE_SETTINGS.index("phones.line_writes_per_day")
            == config.PAGE_SETTINGS.index("phones.line_services_excluded") - 1)
    for minutes in (1, 10, 60):
        cfg = _load(tmp_path, settings={key: minutes})
        assert cfg.phones.line_sync_minutes == minutes and cfg.origins[key] == "database"
    with pytest.raises(config.ConfigError, match="phones.line_sync_minutes must be at least 1"):
        _load(tmp_path, settings={key: 0})
    with pytest.raises(config.ConfigError, match="phones.line_sync_minutes must be at most 60"):
        _load(tmp_path, settings={key: 61})
    for bad in ("10", 10.0, True, None, [10]):
        with pytest.raises(config.ConfigError, match="phones.line_sync_minutes must be an integer"):
            _load(tmp_path, settings={key: bad})
    ignored = _load(tmp_path, "[phones]\nline_sync_minutes = 1\n")
    assert ignored.phones.line_sync_minutes == 10 and any("line_sync_minutes" in n for n in ignored.notes)


def test_devices_left_out_of_line_services(tmp_path):
    """phones.line_services_excluded, set on System > Phone Settings: empty by default; CUCM device
    names of 1 to 50 characters among A-Z, a-z, 0-9, ".", "_" and "-", kept in upper case, each
    once (case aside), in the order given."""
    key = "phones.line_services_excluded"
    default = _load(tmp_path)
    assert default.phones.line_services_excluded == () and default.origins[key] == "default"
    assert config.setting_menu(key) == config.PHONES_MENU
    assert config.PAGE_SETTINGS.index(key) == config.PAGE_SETTINGS.index("phones.line_writes_per_day") + 1
    cfg = _load(tmp_path, settings={key: ["sep00cc00000001", "SEP500000000001", "SEP00CC00000001", " ata_1.b-2 "]})
    assert cfg.phones.line_services_excluded == ("SEP00CC00000001", "SEP500000000001", "ATA_1.B-2")
    assert cfg.origins[key] == "database"
    longest = "A" * 50
    assert _load(tmp_path, settings={key: [longest, "x"]}).phones.line_services_excluded == (longest, "X")
    assert _load(tmp_path, settings={key: []}).phones.line_services_excluded == ()
    for bad in ("A" * 51, "SEP#1", "SEP 1", "SEPé1", "SEP/1", "SEP'1", "SEP 1"):
        with pytest.raises(config.ConfigError, match=r"phones.line_services_excluded: .* is not a CUCM device name "
                                                     r"\(1 to 50 characters among A-Z, a-z, 0-9, '.', '_' and '-'\)"):
            _load(tmp_path, settings={key: ["SEP000000000001", bad]})
    for bad in ("SEP000000000001", None, [1], {"SEP1": 1}):
        with pytest.raises(config.ConfigError, match="phones.line_services_excluded must be a list of strings"):
            _load(tmp_path, settings={key: bad})
    # A page setting: in the file, ignored and reported.
    ignored = _load(tmp_path, '[phones]\nline_services_excluded = ["SEP000000000001"]\n')
    assert ignored.phones.line_services_excluded == () and any("line_services_excluded" in n for n in ignored.notes)


def test_an_old_ad_section_is_ignored_and_reported(tmp_path):
    """Cisco PDM no longer reads AD: a configuration that still has [ad] keeps working."""
    cfg = _load(tmp_path, '[ad]\nservers = ["dc1.example.net"]\nbind_dn = "x"\nsurprise = 1\n')
    assert not hasattr(cfg, "ad") and len(cfg.notes) == 1 and "[ad] is ignored" in cfg.notes[0]
    assert _load(tmp_path).notes == ()
    with pytest.raises(config.ConfigError, match="unknown section"):
        _load(tmp_path, "[adx]\n")


# A bootstrap file as an install has it (every page setting is in its database).
INSTALLED = """[database]
path = "/var/lib/cisco-pdm/cisco-pdm.db"

[web]
listen_socket = "/run/cisco-pdm/http.sock"
listen_host = "127.0.0.1"
listen_port = 8085
trusted_proxies = ["127.0.0.1", "::1"]
admin_base_url = "https://svc.example.net/pdm"
"""

# A file of an older version: page settings, the secrets folder and a CA file.
OLD = """[general]
default_region = "BE"
secrets_dir = "/etc/cisco-pdm/secrets"

[cucm]
publisher = "old-pub.example.net"
api_user = "old-api"
ca_file = "/etc/cisco-pdm/cucm-ca.pem"
device_ownership = "owner"

[phones]
language = "fr"

[web]
admin_base_url = "https://svc.example.net/pdm"
phone_base_url = "http://old.example.net/pdm"
timezone = "Europe/Paris"
"""


def test_the_removed_login_domain_is_ignored_in_the_file_and_refused_from_the_database(tmp_path):
    """web.login_domain is gone: an old file that still sets it loads, with a note; a
    database still holding it would be refused, so the upgrade (store schema 19) deletes it.
    So are CUCM's settings, the administrators and the time zone (schema 20): cisco-apps'."""
    path = tmp_path / "config.toml"
    path.write_text(INSTALLED + 'login_domain = "example.net"\n', encoding="utf-8")
    cfg = config.load(path)
    assert not hasattr(cfg.web, "login_domain") and "web.login_domain" not in config.PAGE_SETTINGS
    assert cfg.notes == (
        "config.toml still sets web.login_domain: ignored, administrators type their full CUCM user ID, as on Cisco "
        "Unified CM Administration. Remove it from config.toml.",)
    for key in ("web.login_domain", "cucm.publisher", "cucm.api_user", "cucm.axl_version", "cucm.ca_pem", "web.timezone",
                "web.admin_groups", "web.admin_users", "web.admin_refresh_seconds"):
        assert key not in config.PAGE_SETTINGS
        with pytest.raises(config.ConfigError, match=f"may not set: {key}"):
            config.load(path, {key: "x"})


def test_an_installed_bootstrap_file_loads_with_no_note(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(INSTALLED, encoding="utf-8")
    cfg = config.load(path)
    assert cfg.notes == () and set(cfg.origins.values()) == {"default"}
    assert cfg.web.listen_socket == "/run/cisco-pdm/http.sock"
    assert cfg.web.admin_base_url == "https://svc.example.net/pdm"
    assert str(cfg.database.path).replace("\\", "/") == "/var/lib/cisco-pdm/cisco-pdm.db"
    settings = {"cucm.device_ownership": "owner", "web.phone_base_url": "http://svc.example.net/pdm"}
    cfg = config.load(path, settings)
    assert cfg.notes == () and cfg.cucm.device_ownership == "owner"
    assert {k for k, v in cfg.origins.items() if v == "database"} == set(settings)


def test_page_settings_in_the_file_are_ignored_and_reported(tmp_path):
    """A page setting still in the file does not stop the service: it is ignored (the database's value, else the
    default, is used) and named in a note; so are the settings an older version had. A misspelled key is refused."""
    path = tmp_path / "config.toml"
    path.write_text(OLD, encoding="utf-8")
    cfg = config.load(path)
    assert cfg.general.default_region == "FR" and cfg.cucm.device_ownership == "both"
    assert cfg.phones.language == "en"
    assert cfg.web.phone_base_url == "http://svc.example.net/pdm"  # the default: the config page's host
    assert set(cfg.origins.values()) == {"default"}
    assert cfg.web.admin_base_url == "https://svc.example.net/pdm"  # a bootstrap setting: read
    for section, name in (("general", "secrets_dir"), ("cucm", "ca_file"), ("cucm", "publisher"), ("cucm", "api_user"),
                          ("web", "timezone")):
        assert not hasattr(getattr(cfg, section), name), name
    assert cfg.notes[0] == (  # one note for the page settings, one for each other key
        "config.toml still sets general.default_region, cucm.device_ownership, phones.language, web.phone_base_url: "
        "ignored, they are set on the config page only (System > CUCM Refresh Settings; System > Phone Settings). Remove "
        "them from config.toml (set them there first if they are not set yet).")
    notes = {re.match(r"config\.toml still sets ([a-z_.]+)", note).group(1): note for note in cfg.notes[1:]}
    assert set(notes) == {"general.secrets_dir", "cucm.publisher", "cucm.api_user", "cucm.ca_file", "web.timezone"}
    assert "no secret file is read" in notes["general.secrets_dir"] and "(/etc/cisco-pdm/secrets)" in notes["general.secrets_dir"]
    assert "cucm.publisher = old-pub.example.net: ignored" in notes["cucm.publisher"]
    for key in ("cucm.publisher", "cucm.api_user", "cucm.ca_file", "web.timezone"):
        assert "Cisco Apps Administration" in notes[key], key

    # The database's values are used, the file's never.
    cfg = config.load(path, {"cucm.risport_nodes": ["sub.example.net"], "phones.language": "de"})
    assert cfg.cucm.risport_nodes == ("sub.example.net",) and cfg.phones.language == "de"
    assert cfg.origins["phones.language"] == "database" and cfg.origins["web.phone_base_url"] == "default"
    assert cfg.cucm.device_ownership == "both" and cfg.general.default_region == "FR" and len(cfg.notes) == 6

    # Ignored values are not checked either; one page setting alone gets its own wording.
    path.write_text('[cucm]\ndevice_ownership = "nobody"\n', encoding="utf-8")
    assert config.load(path).notes == (
        "config.toml still sets cucm.device_ownership: ignored, it is set on the config page only (System > CUCM "
        "Refresh Settings). Remove it from config.toml (set it there first if it is not set yet).",)
    # An ignored folder that is not plain text is shown escaped.
    path.write_text('[general]\nsecrets_dir = "/etc/x\\ny"\n', encoding="utf-8")
    assert config.load(path).notes[0].endswith("delete that folder ('/etc/x\\ny').")

    # A misspelled or unknown key is still refused.
    for typo in (OLD.replace("ca_file =", "ca_files ="), OLD.replace("secrets_dir =", "secret_dir =")):
        path.write_text(typo, encoding="utf-8")
        with pytest.raises(config.ConfigError, match="unknown setting"):
            config.load(path)
