"""Load and validate the configuration: the TOML file, and the settings set on the config page.

The file holds only what Cisco PDM needs before its database and pages exist (BOOTSTRAP: the
database, where the service listens, the config page's own address); the installer writes
it. Every other setting (PAGE_SETTINGS) is set on the config page only: it is kept in the
database (store.settings), else it has its default. parse() takes those as `overrides` and
validates everything the same way, and Config.origins says where each value comes from
("database" or "default"). A page setting still in the file (older versions read it there)
is ignored and reported (Config.notes), as are the settings older versions had (OLD_SETTINGS).
The login, the administrators, CUCM's address and account, and the time zone are cisco-apps', the
same for every application of the host: the running service gets them from it (server.State.shared).
Passwords and keys are never in the file (the config page keeps them in the database).
Unknown or misspelled settings are errors, so a typo never falls back to a default silently.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import phonenumbers

from ciscopdm.net import IPAddress, parse_ip
from ciscopdm.phone.language import LANGUAGES  # the phones' screen languages (phones.language)

DEFAULT_PATH = Path("/etc/cisco-pdm/config.toml")

OWNERSHIP_MODES = ("owner", "controlled", "both")
MRA_POLICIES = ("reject", "trust")
DIAL_FORMATS = ("e164", "prefix")
SECTIONS = ("general", "cucm", "phones", "web", "database")
SHARED = "set on Cisco Apps Administration, for every application of this server"
_SERVER_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
# Sections of older versions: accepted, ignored, and reported (Config.notes).
OBSOLETE_SECTIONS = {
    "ad": "[ad] is ignored: Cisco PDM no longer reads AD. Remove the section, and the file ad_password "
    "from the old secrets folder.",
    "stalwart": "[[stalwart]] blocks are ignored: Stalwart servers are set on the config page now "
    "(System > Stalwart Servers), with their app passwords. Remove the blocks, and their old password files.",
}
STALWART_REFRESH_DEFAULT = 600
STALWART_REFRESH_MIN = 60
STALWART_REFRESH_MAX = 86_400
# The line services job's writes of one phone in 24 hours (phones.line_writes_per_day): two
# writes of a phone are at least 60 minutes apart, so no more fit in a day.
MAX_LINE_WRITES_PER_DAY = 24
# The directory sync job's interval (phones.line_sync_minutes): from the end of one pass to the
# start of the next. It sets when the passes come only: the job's safety spacings (cucm/linejob.py:
# 10 minutes between two counted sightings of a removal, 60 between two writes of a phone, a pass's
# 15 minutes, the 24-hour heartbeat) stay what they are, whatever it is.
LINE_SYNC_MINUTES_DEFAULT = 10
MAX_LINE_SYNC_MINUTES = 60
# A CUCM device name in phones.line_services_excluded: CUCM's own rule for device names.
DEVICE_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,50}")

# The settings the config page sets (kept in the database; never read from the file). The
# others (BOOTSTRAP) stay in the file: Cisco PDM needs them before its database and pages exist.
PAGE_SETTINGS = (
    "general.default_region",
    "cucm.risport_nodes", "cucm.device_ownership", "cucm.inventory_refresh_seconds",
    "cucm.registration_refresh_seconds", "cucm.registration_max_age_seconds",
    "phones.expressway_ips", "phones.mra_policy", "phones.dial_format", "phones.outside_prefix",
    "phones.language", "phones.device_prefixes", "phones.line_sync_minutes", "phones.line_writes_per_day",
    "phones.line_services_excluded", "phones.check_subscriptions",
    "web.phone_base_url",
)
BOOTSTRAP = (
    "database.path", "web.listen_socket", "web.listen_host", "web.listen_port", "web.trusted_proxies",
    "web.admin_base_url",
)
# The config page's menu entries that set the settings (PAGE_SETTINGS).
CUCM_MENU = "System > CUCM Refresh Settings"
PHONES_MENU = "System > Phone Settings"
SETTING_MENUS = (CUCM_MENU, PHONES_MENU)
# Settings older versions read from the file that no page setting takes as they are: accepted,
# ignored, and reported (Config.notes; {value}: what the file sets). No secrets folder and no CA
# file are ever read.
OLD_SETTINGS = {
    "general.secrets_dir": "config.toml still sets general.secrets_dir: ignored, no secret file is read any more. Remove "
    "it from config.toml, and delete that folder ({value}).",
    "cucm.ca_file": f"config.toml still sets cucm.ca_file: ignored, CUCM's certificate is {SHARED}. Remove it from "
    "config.toml.",
    "cucm.ca_pem": f"config.toml still sets cucm.ca_pem: ignored, CUCM's certificate is {SHARED}. Remove it from "
    "config.toml.",
    "web.login_domain": "config.toml still sets web.login_domain: ignored, administrators type their full CUCM user ID, as "
    "on Cisco Unified CM Administration. Remove it from config.toml.",
} | {
    key: f"config.toml still sets {key} = {{value}}: ignored, it is {SHARED}. Remove it from config.toml."
    for key in ("cucm.publisher", "cucm.api_user", "cucm.axl_version", "web.timezone", "web.admin_groups",
                "web.admin_users", "web.admin_refresh_seconds")
}

_MISSING = object()


class ConfigError(Exception):
    """The configuration file is missing, unreadable or invalid."""


@dataclass(frozen=True)
class GeneralConfig:
    default_region: str


@dataclass(frozen=True)
class CucmConfig:
    """How Cisco PDM reads CUCM. Its address, account and certificate are cisco-apps' (server.State.shared)."""

    risport_nodes: tuple[str, ...]  # () = the publisher
    device_ownership: str
    inventory_refresh_seconds: int
    registration_refresh_seconds: int
    registration_max_age_seconds: int


@dataclass(frozen=True)
class PhonesConfig:
    expressway_ips: frozenset[IPAddress]
    mra_policy: str
    dial_format: str = "e164"  # "e164": dial +33...; "prefix": outside_prefix + national number
    outside_prefix: str = "0"
    # The Default Screen Language: phones whose CUCM User Locale is in a language Cisco PDM has
    # no texts in, or that CUCM gives none (before the first inventory read too).
    language: str = "en"
    device_prefixes: tuple[str, ...] = ("SEP",)  # devices allowed to use the phone screens
    # An additional directory opens only on the phones CUCM subscribes to its IP Phone Service.
    check_subscriptions: bool = True
    # The directory sync job's interval, in minutes: from the end of one pass to the start of the next.
    line_sync_minutes: int = LINE_SYNC_MINUTES_DEFAULT
    # How many times in 24 hours the line services job may write one phone (each write restarts it).
    line_writes_per_day: int = 2
    # Devices Cisco PDM never writes for the line services (the job and the command line): CUCM
    # device names, upper case, each once.
    line_services_excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class WebConfig:
    listen_host: str
    listen_port: int
    listen_socket: str  # Unix socket path; when set, it replaces listen_host/listen_port
    phone_base_url: str  # how phones reach the service, e.g. http://svc.example.net/pdm
    trusted_proxies: frozenset[IPAddress]  # only these may tell us the client's IP (X-Forwarded-For)
    # The users' config page, e.g. https://svc.example.net/pdm (empty = no config page).
    admin_base_url: str = ""


@dataclass(frozen=True)
class DatabaseConfig:
    path: Path


@dataclass(frozen=True)
class StalwartConfig:
    """One Stalwart server whose address books may be shared with Cisco PDM, as set on the
    config page (store.stalwart_servers). Cisco PDM logs in as `user` with an app password,
    kept in the database as the secret "stalwart_<name>"."""

    name: str  # short id: a-z, 0-9 and "-" (in the secret's name and the sources' settings)
    url: str  # https://mail.example.net (/jmap/session is read from there)
    user: str  # Cisco PDM's own account on that server
    ca_file: Path | None = None  # not set from the config page yet (a private CA)
    refresh_seconds: int = STALWART_REFRESH_DEFAULT

    @property
    def secret(self) -> str:
        return f"stalwart_{self.name.replace('-', '_')}"


@dataclass(frozen=True)
class Config:
    path: Path
    general: GeneralConfig
    cucm: CucmConfig
    phones: PhonesConfig
    web: WebConfig
    database: DatabaseConfig
    notes: tuple[str, ...] = ()  # worth telling an administrator (an obsolete section, a setting ignored...)
    # Where each PAGE_SETTINGS value comes from: "database" (the config page) or "default".
    origins: Mapping[str, str] = field(default_factory=dict)


class _Section:
    """Typed access to one [section] of the file, with clear error messages."""

    def __init__(self, data: dict[str, Any], name: str) -> None:
        raw = data.get(name, {})
        if not isinstance(raw, dict):
            raise ConfigError(f"[{name}] must be a table")
        self._data = raw
        self._name = name
        self._used: set[str] = set()

    def _get(self, key: str, default: Any) -> Any:
        self._used.add(key)
        if key in self._data:
            return self._data[key]
        if default is _MISSING:
            raise ConfigError(f"missing setting {self._name}.{key}")
        return default

    def unknown_keys(self) -> list[str]:
        return sorted(set(self._data) - self._used)

    def str(self, key: str, default: Any = _MISSING) -> str:
        value = self._get(key, default)
        if not isinstance(value, str):
            raise ConfigError(f"{self._name}.{key} must be a string")
        return value.strip()

    def int(self, key: str, default: Any = _MISSING, *, minimum: int = 0) -> int:
        value = self._get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{self._name}.{key} must be an integer")
        if value < minimum:
            raise ConfigError(f"{self._name}.{key} must be at least {minimum}")
        return value

    def bool(self, key: str, default: Any = _MISSING) -> bool:
        value = self._get(key, default)
        if not isinstance(value, bool):
            raise ConfigError(f"{self._name}.{key} must be true or false")
        return value

    def str_list(self, key: str, default: Any = _MISSING) -> tuple[str, ...]:
        value = self._get(key, default)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{self._name}.{key} must be a list of strings")
        return tuple(v.strip() for v in value if v.strip())

    def choice(self, key: str, choices: tuple[str, ...], default: Any = _MISSING) -> str:
        value = self.str(key, default)
        if value not in choices:
            raise ConfigError(f"{self._name}.{key} must be one of: {', '.join(choices)}")
        return value


_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def _host(value: str, setting: str) -> str:
    """A bare host name or IP address (no scheme, port, path or IPv6 zone)."""
    if value and "%" not in value and parse_ip(value) is not None:
        return value
    if _HOSTNAME_RE.match(value):
        return value
    raise ConfigError(f"{setting}: {value!r} must be a host name or IP address, without scheme, port or path")


def _digits(value: str, setting: str) -> str:
    if not value.isdigit() and value != "":
        raise ConfigError(f"{setting} must contain digits only")
    return value


def _prefixes(values: tuple[str, ...]) -> tuple[str, ...]:
    if not values or not all(v.isalnum() for v in values):
        raise ConfigError("phones.device_prefixes must list device name prefixes such as SEP")
    return tuple(v.upper() for v in values)


def _line_writes(phones: _Section) -> int:
    """phones.line_writes_per_day: from 1 to MAX_LINE_WRITES_PER_DAY."""
    writes = phones.int("line_writes_per_day", 2, minimum=1)
    if writes > MAX_LINE_WRITES_PER_DAY:
        raise ConfigError(
            f"phones.line_writes_per_day must be at most {MAX_LINE_WRITES_PER_DAY}: two writes of a phone are at "
            "least 60 minutes apart"
        )
    return writes


def _line_sync(phones: _Section) -> int:
    """phones.line_sync_minutes: from 1 to MAX_LINE_SYNC_MINUTES."""
    minutes = phones.int("line_sync_minutes", LINE_SYNC_MINUTES_DEFAULT, minimum=1)
    if minutes > MAX_LINE_SYNC_MINUTES:
        raise ConfigError(f"phones.line_sync_minutes must be at most {MAX_LINE_SYNC_MINUTES}")
    return minutes


def _excluded(values: tuple[str, ...]) -> tuple[str, ...]:
    """phones.line_services_excluded: CUCM device names (DEVICE_NAME_RE), upper case, each once."""
    names: list[str] = []
    for value in values:
        if not DEVICE_NAME_RE.fullmatch(value):
            raise ConfigError(f"phones.line_services_excluded: {value!r} is not a CUCM device name (1 to 50 "
                              "characters among A-Z, a-z, 0-9, '.', '_' and '-')")
        if value.upper() not in names:
            names.append(value.upper())
    return tuple(names)


def _admin_url(url: str) -> None:
    """https://, an ASCII host name or IP (browsers send IDN hosts in punycode),
    a valid port, no user name, query or fragment."""
    message = (
        "web.admin_base_url must be an https:// address such as https://host.example.net/pdm "
        "(the login's cookie is never sent over plain HTTP)"
    )
    if not re.match(r"^https://[^/?#\s@]+(/[^?#\s]*)?$", url):
        raise ConfigError(message)
    parts = urlsplit(url)
    try:
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise ConfigError(f"{message}: bad port") from None
    host = parts.hostname or ""
    if not host or not host.isascii():
        raise ConfigError(f"{message}; write an international host name in its xn-- (punycode) form")
    if parse_ip(host) is None and not _HOSTNAME_RE.match(host):
        raise ConfigError(message)


def _phone_url(admin_base_url: str) -> str:
    """http://<the config page's host>/pdm: phones reach Cisco PDM by plain HTTP."""
    host = urlsplit(admin_base_url).hostname or ""
    host = f"[{host}]" if ":" in host else host
    return f"http://{host}/pdm" if host else ""


def _web(web: _Section) -> WebConfig:
    host = web.str("listen_host", "127.0.0.1")
    if parse_ip(host) is None:
        raise ConfigError("web.listen_host must be an IP address (normally 127.0.0.1, behind Apache)")
    base_url = web.str("phone_base_url", "").rstrip("/")
    if base_url and not re.match(r"^https?://[^/?#\s]+(/[^?#\s]*)?$", base_url):
        raise ConfigError("web.phone_base_url must look like http://host.example.net/pdm")
    proxies = []
    for value in web.str_list("trusted_proxies", ["127.0.0.1", "::1"]):
        ip = parse_ip(value)
        if ip is None:
            raise ConfigError(f"web.trusted_proxies: not an IP address: {value!r}")
        proxies.append(ip)
    port = web.int("listen_port", 8085, minimum=1)
    if port > 65535:
        raise ConfigError("web.listen_port must be at most 65535")
    socket_path = web.str("listen_socket", "")
    if socket_path and not socket_path.startswith("/"):
        raise ConfigError("web.listen_socket must be an absolute path, e.g. /run/cisco-pdm/http.sock")
    admin_url = web.str("admin_base_url", "").rstrip("/")
    if admin_url:
        _admin_url(admin_url)
    return WebConfig(
        listen_host=host,
        listen_port=port,
        listen_socket=socket_path,
        phone_base_url=base_url or _phone_url(admin_url),
        trusted_proxies=frozenset(proxies),
        admin_base_url=admin_url,
    )


class StalwartProblem(ConfigError):
    """A Stalwart server's setting cannot be used. `field` names it ("name", "url", "user",
    "refresh"); the message is for the logs and the CLI, the pages word it their own way
    (web/views.py, SERVER_ERRORS)."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def stalwart_config(
    name: str, url: str, user: str, refresh_seconds: int = STALWART_REFRESH_DEFAULT,
    others: Iterable[StalwartConfig] = (),
) -> StalwartConfig:
    """A Stalwart server's settings, checked (StalwartProblem if one cannot be used).
    `others`: the other servers (names and logins must differ)."""
    name = name.strip()
    if not _SERVER_NAME_RE.fullmatch(name):
        raise StalwartProblem("name", "the name must be 1-32 characters among a-z, 0-9 and '-', starting with a "
                                      "letter or digit")
    others = list(others)
    if any(o.name == name for o in others):
        raise StalwartProblem("name", f"another Stalwart server is already named {name!r}")
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    bad = StalwartProblem("url", "the address must be https://host[:port], without a path or user info "
                                 "(Cisco PDM sends an app password there)")
    if (parts.scheme != "https" or not parts.hostname or "@" in parts.netloc or parts.path or parts.query
            or parts.fragment or any(c.isspace() for c in url)):
        raise bad
    try:
        port = parts.port
    except ValueError:
        raise bad from None
    if port == 0:
        raise bad
    try:
        _host(parts.hostname, "the address")
    except ConfigError as exc:
        raise StalwartProblem("url", str(exc)) from None
    user = user.strip()
    # '%' is Stalwart's master-user separator ("user%target"): never impersonation.
    if not user or len(user) > 320 or any(c.isspace() for c in user) or ":" in user or "%" in user:
        raise StalwartProblem("user", "the account must be Cisco PDM's own account on that server, without spaces, "
                                      "':' or '%'")
    for other in others:  # refused logins are paused per login name, as Stalwart counts them
        if other.user.casefold() == user.casefold():
            raise StalwartProblem("user", f"the Stalwart server {other.name!r} already logs in as {other.user}")
    if not isinstance(refresh_seconds, int) or not STALWART_REFRESH_MIN <= refresh_seconds <= STALWART_REFRESH_MAX:
        raise StalwartProblem("refresh", f"the reading interval must be {STALWART_REFRESH_MIN // 60} to "
                                         f"{STALWART_REFRESH_MAX // 60} minutes")
    return StalwartConfig(name=name, url=url, user=user, refresh_seconds=refresh_seconds)


def setting_menu(key: str) -> str:
    """The config page's menu entry that sets a PAGE_SETTINGS key ("cucm.risport_nodes")."""
    return CUCM_MENU if key.startswith("cucm.") else PHONES_MENU


def default_path() -> Path:
    return Path(os.environ.get("CISCO_PDM_CONFIG", DEFAULT_PATH))


def load(path: str | Path | None = None, overrides: Mapping[str, Any] | None = None) -> Config:
    """Read and validate the configuration file, with the config page's settings
    (`overrides`: {"section.key": value}, store.settings())."""
    path = Path(path) if path else default_path()
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"configuration file not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"{path}: not UTF-8 text") from None
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from None
    return parse(data, path, overrides)


def _shown(value: Any) -> str:
    """An ignored value, for a note: as it is if it is printable text, else escaped."""
    return value if isinstance(value, str) and value.isprintable() else repr(value)


def _ignored_note(keys: list[str]) -> str:
    """What to tell an admin whose config.toml still sets page settings (ignored)."""
    menus = [menu for menu in SETTING_MENUS if any(setting_menu(key) == menu for key in keys)]
    them = "it" if len(keys) == 1 else "them"
    return (f"config.toml still sets {', '.join(keys)}: ignored, {'it is' if len(keys) == 1 else 'they are'} set on "
            f"the config page only ({'; '.join(menus)}). Remove {them} from config.toml (set {them} there first if "
            f"{'it is' if len(keys) == 1 else 'they are'} not set yet).")


def _merged(data: dict[str, Any], overrides: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """The file's settings less the ones it may no longer set (page settings, OLD_SETTINGS),
    plus the config page's; where each page setting comes from; and the notes on what the
    file still sets in vain."""
    unknown = sorted(set(overrides) - set(PAGE_SETTINGS))
    if unknown:
        raise ConfigError(f"settings that the config page may not set: {', '.join(unknown)}")
    merged = {name: dict(value) if isinstance(value, dict) else value for name, value in data.items()}
    ignored = {}  # known keys only, and their values: a misspelled one stays an error
    for key in (*PAGE_SETTINGS, *OLD_SETTINGS):
        section, name = key.split(".", 1)
        if isinstance(merged.get(section), dict) and name in merged[section]:
            ignored[key] = merged[section].pop(name)
    for key, value in overrides.items():
        section, name = key.split(".", 1)
        merged.setdefault(section, {})
        if not isinstance(merged[section], dict):
            raise ConfigError(f"[{section}] must be a table")
        merged[section][name] = value
    origins = {key: "database" if key in overrides else "default" for key in PAGE_SETTINGS}
    pages = [key for key in ignored if key in PAGE_SETTINGS]
    notes = [_ignored_note(pages)] if pages else []
    notes += [OLD_SETTINGS[key].format(value=_shown(value)) for key, value in ignored.items() if key in OLD_SETTINGS]
    return merged, origins, notes


def parse(data: dict[str, Any], path: Path, overrides: Mapping[str, Any] | None = None) -> Config:
    data, origins, ignored = _merged(data, overrides or {})
    unknown = sorted(set(data) - set(SECTIONS) - set(OBSOLETE_SECTIONS))
    if unknown:
        raise ConfigError(f"unknown section or setting at top level: {', '.join(unknown)}")
    general = _Section(data, "general")
    cucm = _Section(data, "cucm")
    phones = _Section(data, "phones")
    web = _Section(data, "web")
    database = _Section(data, "database")

    region = general.str("default_region", "FR").upper()
    if region not in phonenumbers.SUPPORTED_REGIONS:
        hint = " (the United Kingdom is GB)" if region == "UK" else ""
        raise ConfigError(f"general.default_region: unknown region {region!r}{hint}")

    expressway = []
    for value in phones.str_list("expressway_ips", []):
        ip = parse_ip(value)
        if ip is None:
            raise ConfigError(f"phones.expressway_ips: not an IP address: {value!r}")
        expressway.append(ip)

    refresh = cucm.int("registration_refresh_seconds", 60, minimum=30)
    max_age = cucm.int("registration_max_age_seconds", 3600, minimum=60)
    if max_age < 2 * refresh:
        raise ConfigError(
            "cucm.registration_max_age_seconds must be at least twice cucm.registration_refresh_seconds"
        )

    cfg = Config(
        path=path,
        general=GeneralConfig(default_region=region),
        cucm=CucmConfig(
            risport_nodes=tuple(_host(n, "cucm.risport_nodes") for n in cucm.str_list("risport_nodes", [])),
            device_ownership=cucm.choice("device_ownership", OWNERSHIP_MODES, "both"),
            inventory_refresh_seconds=cucm.int("inventory_refresh_seconds", 600, minimum=60),
            registration_refresh_seconds=refresh,
            registration_max_age_seconds=max_age,
        ),
        phones=PhonesConfig(
            expressway_ips=frozenset(expressway),
            mra_policy=phones.choice("mra_policy", MRA_POLICIES, "reject"),
            dial_format=phones.choice("dial_format", DIAL_FORMATS, "e164"),
            outside_prefix=_digits(phones.str("outside_prefix", "0"), "phones.outside_prefix"),
            language=phones.choice("language", LANGUAGES, "en"),
            device_prefixes=_prefixes(phones.str_list("device_prefixes", ["SEP"])),
            check_subscriptions=phones.bool("check_subscriptions", True),
            line_sync_minutes=_line_sync(phones),
            line_writes_per_day=_line_writes(phones),
            line_services_excluded=_excluded(phones.str_list("line_services_excluded", [])),
        ),
        web=_web(web),
        database=DatabaseConfig(path=Path(database.str("path", "/var/lib/cisco-pdm/cisco-pdm.db"))),
        notes=(*(note for name, note in OBSOLETE_SECTIONS.items() if name in data), *ignored),
        origins=origins,
    )

    for section in (general, cucm, phones, web, database):
        extra = section.unknown_keys()
        if extra:
            raise ConfigError(f"unknown setting(s) in [{section._name}]: {', '.join(extra)}")
    return cfg
