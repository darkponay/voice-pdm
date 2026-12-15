"""Command line.

Setup and settings (every setting but the bootstrap file's, /etc/cisco-pdm/config.toml, is set on the config page;
no command changes one):
    cisco-pdm setup-code [--minutes 60]  a one-time code that opens the config page's setup wizard (prints it once,
                                         and the address to open; the previous code stops working). --if-needed:
                                         only while CUCM is not set up yet (setup mode)
    cisco-pdm settings                   every setting the config page sets: its value, and where it comes from (the
                                         config page or the default); CUCM's password: where only

CUCM:
    cisco-pdm check                      test CUCM (AXL, RisPort70, the User Locales) and the database
    cisco-pdm device SEP00AA00000001     a phone: users, lines, numbers, registration
    cisco-pdm user jdoe                  a user's phones and lines
    cisco-pdm number "+33 1 99 00 26 27" the lines carrying a number
    cisco-pdm report                     phones without users, lines without a number, ...
    cisco-pdm phone SEP00AA00000001      the directories this phone would show, and its screens' language
    cisco-pdm catalog [--all]            what generated sources can use: partitions, LDAP directories, DNs, users
    cisco-pdm admins                     who may use the config page (web.admin_groups, web.admin_users: System >
                                         Configuration Site Access)
    cisco-pdm admins test axladmin       check one admin's password with CUCM, as the login page will
    cisco-pdm directory-sync plan [--number N]... [--device D]... [--all]
                                         what Cisco PDM would write in CUCM so that each phone lists the directory
                                         of each of its lines (one IP Phone Service per number), what apply would
                                         write now (its digest), and the job's state; writes nothing
    cisco-pdm directory-sync apply [--number N]... [--device D]... [--confirm DIGEST]
                                         write it, with the job stopped: without --confirm, the list and its
                                         digest (nothing sent); each phone restarts, and is waited for
    cisco-pdm directory-sync restore --from FILE --device D [--confirm DIGEST]
                                         put one phone's list back as a run file has it before its write,
                                         with the job stopped: without --confirm, the list and its digest
    cisco-pdm directory-sync stop        stop the directory sync job (Start is on System > Directory Sync Jobs only)

Directories and contacts (users also manage theirs on the config page):
    cisco-pdm directory list
    cisco-pdm directory label +33199002627 "Bureau 20A"
    cisco-pdm directory sort +33199002627 name|number
    cisco-pdm csv import +33199002627 contacts.csv [--name "Clients"] [--replace 3]   (FILE "-" = standard input)
    cisco-pdm source list [+33199002627]
    cisco-pdm source show 3                      a source; for “Manual Entries”, its text
    cisco-pdm source add-manual +33199002627 entries.txt [--name "Urgences"] [--replace 3]
                                                 one entry per line, Name;Number[;type] (FILE "-" = standard input)
    cisco-pdm source move 3 up|down              its place in the directory's order (the first source with a number names it)
    cisco-pdm source add-lines KEY --partition PT_HQ [--partition ...] [--unassigned] [--dial dn|e164]
                               [--name "Postes"] [--template "{alerting|display|label}" ...] [--fixes FILE]
                                                 a “CUCM Lines” source: the DNs of these partitions (<None>: no partition)
    cisco-pdm source add-users KEY --ldap LDS-Internal [--ldap ...|--ldap all] [--local]
                               [--number telephone|mobile|homephone|lines ...] [--line-partition PT_Users ...]
                               [--line-dial dn|e164] [--name "Équipe"] [--template "{lastname} {firstname}" ...]
                               [--fixes FILE]   a “CUCM Users” source: CUCM's users and their numbers
    cisco-pdm source add-stalwart KEY mail ACCOUNT BOOK [--name "Contacts"]
                                                 a “Stalwart Address Book” source: a book shared with Cisco PDM (see
                                                 "cisco-pdm stalwart books") on a server set on the config page,
                                                 read now, then by the service
    cisco-pdm source preview 3                   what a source generated from CUCM gives now (nothing is saved)
    cisco-pdm source refresh                     compute the sources generated from CUCM and read the Stalwart books
                                                 now (the service does it every 10 min, and at each Stalwart
                                                 server's reading interval)
    cisco-pdm source remove 3

Additional directories (their key, e.g. k7m2q9x4tz3b, in place of a number above): each is a CUCM IP Phone Service
of its own, so CUCM decides which phones list it:
    cisco-pdm additional list
    cisco-pdm additional add "Fournisseurs"          prints its new random key, e.g. k7m2q9x4tz3b
    cisco-pdm additional label k7m2q9x4tz3b "Fournisseurs Paris"
    cisco-pdm additional url k7m2q9x4tz3b            its service URL, and the steps in CUCM
    cisco-pdm additional remove k7m2q9x4tz3b [--yes] with its sources and contacts
(On the config page, every admin manages them: see "cisco-pdm admins".)

Stalwart address books shared with Cisco PDM (their names and numbers are never logged). The Stalwart servers and
Cisco PDM's app password on each are set on the config page (System > Stalwart Servers), kept in the database; no
command adds or changes a server, and none shows an app password:
    cisco-pdm stalwart servers                          the servers set on the config page and their sources
    cisco-pdm stalwart books [--server mail]            the books, their owners, and the sources that use them
    cisco-pdm stalwart show mail ACCOUNT BOOK           the entries a book gives (nothing is saved)
    cisco-pdm stalwart reset [--server mail]            after a refused login, try again now (fixed in Stalwart; a new
                                                        app password saved on the config page does it by itself)

Service:
    cisco-pdm serve
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import ipaddress
import json
import logging
import logging.handlers
import math
import os
import re
import sqlite3
import ssl
import stat
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ciscopdm import config as config_mod
from ciscopdm.access import phone_lines
from ciscopdm.config import (
    ACCESS_MENU,
    BOOTSTRAP,
    CUCM_MENU,
    PAGE_SETTINGS,
    PHONES_MENU,
    SETTING_MENUS,
    Config,
    ConfigError,
    setting_menu,
)
from ciscopdm.cucm import lineapply, linejob, soap
from ciscopdm.phone.texts import language_reason, screen_language
from ciscopdm.phone.xml import MAX_URL
from ciscopdm.cucm.admins import APPLICATION, END, KIND_NAMES, admin_roles, load_admins, role_warning
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.logins import ACCEPTED, INVALID, NO_ROLE, REFUSED, AxlLogin, valid_password
from ciscopdm.cucm.inventory import CHECK_ENUMS_SQL, Device, Inventory, Line, load_inventory
from ciscopdm.cucm.lineapply import (
    ADD,
    BEFORE,
    BUG,
    DIFFERS,
    DONE,
    MAYBE_DONE,
    NOT_BACK,
    NOT_CONFIRMED,
    PACE_SECONDS,
    PHONE_WRITE,
    RIS_WAIT_SECONDS,
    SUBSCRIBE,
    UNCHECKED,
    UNSUBSCRIBE,
    HoldRead,
    ItemResult,
    PlanRead,
    Report,
    Run,
    RunFile,
    Selection,
    Stop,
    WriteItem,
    restart_list,
    run_minutes,
    short,
)
from ciscopdm.cucm.lineservices import (
    MAX_WRITES_PER_PASS,
    PRIORITY,
    Carriers,
    LinePlan,
    SubscriptionChange,
    plan_line_services,
    provisioning_lines,
    read_carriers,
    read_provisioning,
    wanted_service,
)
from ciscopdm.cucm.registrations import shared_ips
from ciscopdm.cucm.catalog import load_catalog
from ciscopdm.cucm.catalog import probe as probe_catalog
from ciscopdm.cucm.services import PhoneServices, load_services, service_url
from ciscopdm.cucm.risport import Registration, RisClient
from ciscopdm.cucm.uds import UdsClient, UdsNoAccess, valid_userid
from ciscopdm.filelock import FileLock, LockTaken
from ciscopdm.numbers import premium_rate, to_e164
from ciscopdm.plural import plural
from ciscopdm.secrets import SecretError
from ciscopdm.sources.csvfile import MAX_BYTES as MAX_CSV_BYTES
from ciscopdm.sources import manual
from ciscopdm.sources.csvfile import CsvError, parse_csv, skipped_note
from ciscopdm.store import (
    GENERATED_KINDS,
    LINE_IN_FLIGHT,
    OLD_SHARED_RE,
    STALWART_KIND,
    LineInFlight,
    LineJob,
    SourceRow,
    Store,
    StoreError,
    is_shared,
)
from ciscopdm.config import StalwartConfig
from ciscopdm.stalwart.books import Discovery, shared_books
from ciscopdm.stalwart.cards import Gone, read_book
from ciscopdm.stalwart.client import JmapClient, StalwartAuthError, StalwartError, check_app_password, reset_pause
from ciscopdm.stalwart.sync import StalwartSync, book_ref, book_settings, mark_unconfigured
from ciscopdm.stalwart.sync import pause_file as stalwart_pause_path

log = logging.getLogger("ciscopdm")

# What CHECK_ENUMS_SQL should find on the cluster: (kind, enum) -> words expected in the name.
EXPECTED_ENUMS = {
    ("association", "1"): "control",
    ("patternusage", "2"): "device",
    ("model", "72"): "cti port",
    ("model", "645"): "template",
    ("class", "1"): "phone",
    ("class", "254"): "profile",
    ("dnusage", "1"): "primary",
    ("phoneservice", "1"): "directories",
    ("servicecategory", "0"): "xml",
    ("deviceprofile", "1"): "user profile",  # a Log Out Profile that gives its User Locale
    ("servicedisplay", "0"): "internal",  # Services Provisioning (line services: lineservices.py)
    ("servicedisplay", "3"): "default",
    ("supportsfeature", "1"): "ip phone services",
}


def longest_phone_url(base: str) -> str:
    """The longest URL Cisco PDM puts in a phone page: a search's next page, with the
    longest device name, key and typed search (phones type ASCII; a space is "+")."""
    from urllib.parse import urlencode

    query = urlencode({"name": "SEP" + "F" * 12, "d": "9" * 15, "p": 999, "q": "w" * 40})
    return f"{base}/phone/dir?{query}"


def phone_url_warning(cfg: Config) -> str | None:
    """Why phone URLs may be too long for 7900 phones (cisco-pdm check), or None."""
    longest = len(longest_phone_url(cfg.web.phone_base_url))
    if longest <= MAX_URL:
        return None
    return (f"they reach {longest} characters with web.phone_base_url; 7900 phones cut URLs over {MAX_URL} "
            f"(use a shorter host name or path, on {set_on_page('web.phone_base_url')})")


def subscription_check_line(cfg: Config) -> str:
    """What cisco-pdm check says about phones.check_subscriptions."""
    if cfg.phones.check_subscriptions:
        return "subscription check on: an additional directory opens only on the phones CUCM shows it on"
    return (f"WARNING: subscription check off (phones.check_subscriptions, {PHONES_MENU}): any registered phone may "
            "open any additional directory")


# ----- the config page's settings, setup mode ------------------------------


def set_on_page(key: str) -> str:
    """Where an error text sends the admin to set a setting: the config page."""
    return f"the config page ({setting_menu(key)})"


def setup_url(cfg: Config) -> str:
    """The setup wizard's address ("" without a config page)."""
    return f"{cfg.web.admin_base_url}/setup" if cfg.web.admin_base_url else ""


def setup_where(cfg: Config) -> str:
    """Where to go with a setup code."""
    if cfg.web.admin_base_url:
        return f"open {setup_url(cfg)} with a code from \"cisco-pdm setup-code\""
    return f"set web.admin_base_url in {cfg.path} first: the setup wizard is on the config page"


CUCM_PASSWORD = "cucm_password"  # the secret: the API user's password


def no_password_text(cfg: Config) -> str:
    """Why CUCM cannot be used: its password is set nowhere (setup mode)."""
    return (f"CUCM's password (of {cfg.cucm.api_user}) is set nowhere: Cisco PDM is in setup mode; {setup_where(cfg)} "
            f"(the setup wizard tests it and saves it on the config page, {CUCM_MENU})")


def cucm_password(cfg: Config, store: Store | None) -> str:
    """The API user's password, as set on the config page (kept in the database)."""
    if not cfg.cucm_set:
        raise ConfigError("CUCM is not set up yet: open the config page's setup with a code from "
                          "\"cisco-pdm setup-code\"")
    stored = store.secret(CUCM_PASSWORD) if store is not None else None
    if not stored:
        raise SecretError(no_password_text(cfg))
    return stored


def cucm_password_origin(cfg: Config, store: Store | None) -> str:
    """Where the API user's password comes from: "database" (set on the config page) or ""
    (nowhere: setup mode)."""
    return "database" if store is not None and store.secret(CUCM_PASSWORD) else ""


def setup_needs(cfg: Config, store: Store | None) -> list[str]:
    """What the service lacks to start normally (CUCM's address, account and password, and
    Cisco PDM's address for phones); empty: it does not start in setup mode (the config
    page's setup wizard sets these)."""
    needs = []
    if not cfg.cucm.publisher:
        needs.append("CUCM's address (cucm.publisher)")
    if not cfg.cucm.api_user:
        needs.append("Cisco PDM's account (cucm.api_user)")
    if not cucm_password_origin(cfg, store):
        needs.append("its password")
    if not cfg.web.phone_base_url:
        needs.append("Cisco PDM's address for phones (web.phone_base_url)")
    return needs


def password_origin_text(cfg: Config, store: Store) -> str:
    """Where CUCM's password comes from, for cisco-pdm settings and check: never its value."""
    if cucm_password_origin(cfg, store) == "database":
        at, by = store.secret_info(CUCM_PASSWORD) or ("?", None)
        return f"set on the config page {at}" + (f" by {by}" if by else "")
    return "not set"


ORIGIN_WORDS = {"database": "set on the config page", "default": "default"}


def origin_text(cfg: Config, key: str, info: Mapping[str, tuple[str, str | None]]) -> str:
    """Where a PAGE_SETTINGS value comes from: database (when, by whom) or default."""
    origin = cfg.origins.get(key, "default")
    if origin == "database" and key in info:
        at, by = info[key]
        return f"database (set on the config page {at}" + (f" by {by})" if by else ")")
    return origin


def _printable(text: str) -> str:
    """A value for the terminal: control characters as escapes, never sent as they are."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def setting_text(cfg: Config, key: str) -> str:
    """A setting's effective value, in TOML syntax (a pasted CA certificate: how many; it is
    long)."""
    section, name = key.split(".", 1)
    value = getattr(getattr(cfg, section), name)
    if key == "cucm.ca_pem" and value:
        return f"{value.count('-----BEGIN CERTIFICATE-----')} PEM certificate(s)"

    def toml(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, (tuple, list)):
            return "[" + ", ".join(toml(v) for v in value) + "]"
        if isinstance(value, (set, frozenset)):
            return "[" + ", ".join(toml(v) for v in sorted(value, key=str)) + "]"
        return json.dumps("" if value is None else str(value), ensure_ascii=False)

    return _printable(toml(value))


def settings_summary(cfg: Config, store: Store) -> str:
    """One line for cisco-pdm check: where the settings come from."""
    counts = Counter(cfg.origins.get(key, "default") for key in PAGE_SETTINGS)
    where = "set on the config page" if cucm_password_origin(cfg, store) else "not set"
    return (f"{counts['database']} set on the config page, {counts['default']} default (see \"cisco-pdm settings\"); "
            f"CUCM's password {where}")


def cucm_clients(cfg: Config, store: Store | None = None) -> tuple[AxlClient, RisClient]:
    """AXL and RisPort70 clients for the API user. They share one AuthGuard:
    once CUCM refuses the password, neither sends it again."""
    password = cucm_password(cfg, store)
    tls = soap.tls_context(cfg.cucm.ca_pem)
    c = cfg.cucm
    guard = soap.AuthGuard()
    return (
        AxlClient(c.publisher, c.api_user, password, version=c.axl_version, verify=tls, guard=guard),
        RisClient(c.risport_nodes, c.api_user, password, verify=tls, guard=guard),
    )


def refuse_root(database: Path) -> None:
    """As root, refuse to open a database that belongs to another user (the cisco-pdm user):
    files root would leave next to it (its -wal and -shm, the pause file) could stop the
    service. Run the command line as that user: sudo -u cisco-pdm cisco-pdm ..."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        return
    try:
        owner = database.parent.stat().st_uid
    except OSError:
        return  # not there yet: nothing of the service's to spoil
    if owner != 0:
        raise ConfigError(f"run cisco-pdm as the owner of {database.parent} (sudo -u cisco-pdm cisco-pdm ...), not as "
                          "root")


def effective_config(path: str | Path | None) -> Config:
    """The bootstrap file and the settings set on the config page (kept in the database). A
    new install has no database yet: the bootstrap file and the defaults."""
    cfg = config_mod.load(path)
    database = cfg.database.path
    refuse_root(database)
    if not database.exists():
        return cfg
    store = Store(database)
    try:
        overrides = store.settings()
    finally:
        store.close()
    return config_mod.load(path, overrides) if overrides else cfg


def stalwart_pause_file(cfg: Config) -> Path:
    """Where refused Stalwart logins are remembered, for every Cisco PDM process. Refused
    for root when the folder belongs to another user (the cisco-pdm user): files root
    would leave there could stop the service's reading."""
    if not cfg.database.path.is_absolute():
        # the service and every command line run must find the same file
        raise ConfigError("database.path must be an absolute path to use Stalwart servers")
    path = stalwart_pause_path(cfg.database.path)
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0:
        try:
            owner = path.parent.stat().st_uid
        except OSError:
            owner = 0
        if owner != 0:
            raise ConfigError(f"run the Stalwart commands as the owner of {path.parent} (sudo -u cisco-pdm cisco-pdm ...), "
                              "not as root")
    return path


STALWART_PAGE = "the config page (System > Stalwart Servers)"
NO_STALWART = f"no Stalwart server: add one on {STALWART_PAGE}"


def stalwart_password(store: Store, server: StalwartConfig) -> str:
    """Cisco PDM's app password on a Stalwart server, as saved on the config page.
    SecretError, never showing what is saved, when there is none or it cannot be one."""
    stored = store.secret(server.secret)
    if not stored:
        raise SecretError(f"Stalwart server {server.name} has no app password: set it on {STALWART_PAGE}")
    try:
        return check_app_password(stored, server.secret)
    except SecretError:
        raise SecretError(f"the app password saved for the Stalwart server {server.name} is not a Stalwart app "
                          "password (app_ followed by 36 lower-case letters and digits): set it again on "
                          f"{STALWART_PAGE}") from None


def stalwart_client(cfg: Config, server: StalwartConfig, store: Store) -> JmapClient:
    """A JMAP client for one Stalwart server set on the config page, logged in as
    Cisco PDM's account with its app password (kept in the database). The pause after a
    refused login is shared with the service."""
    password = stalwart_password(store, server)
    try:
        tls = ssl.create_default_context(cafile=str(server.ca_file) if server.ca_file else None)
    except (OSError, ssl.SSLError) as exc:
        raise ConfigError(f"Stalwart server {server.name}: cannot load ca_file {server.ca_file}: {exc}") from None
    return JmapClient(server.url, server.user, password, verify=tls, pause_file=stalwart_pause_file(cfg))


def configured_stalwart(store: Store) -> list[StalwartConfig]:
    """The Stalwart servers set on the config page."""
    return [row.config for row in store.stalwart_servers()]


def stalwart_servers(store: Store, name: str | None) -> list[StalwartConfig]:
    """The Stalwart servers set on the config page, or the one named; ConfigError when
    there is none, or none of that name."""
    servers = configured_stalwart(store)
    if not servers:
        raise ConfigError(NO_STALWART)
    if name is None:
        return servers
    found = [s for s in servers if s.name == name]
    if not found:
        raise ConfigError(f"no Stalwart server named {name!r} on the config page (there are: "
                          f"{', '.join(s.name for s in servers)}; see \"cisco-pdm stalwart servers\")")
    return found


def stalwart_sync(cfg: Config, store: Store, servers: Sequence[StalwartConfig]) -> StalwartSync:
    """The service's way of reading “Stalwart Address Book” sources, for the command line: its
    clients log in as the service's do, and share their pause after a refused login."""
    return StalwartSync(store, servers, lambda server: stalwart_client(cfg, server, store),
                        region=cfg.general.default_region, outside_prefix=cfg.phones.outside_prefix,
                        pause=stalwart_pause_file(cfg))


# What a Stalwart server cannot be read for (a missing secret, a refused login...), as a job's error.
STALWART_PROBLEMS = (StalwartError, SecretError, ConfigError, ValueError, httpx.InvalidURL)
PAUSE_HINT = ("nothing is sent to it for an hour, by the service either, so that it does not ban Cisco PDM's address; "
              f"a new app password saved on {STALWART_PAGE} ends the pause; once fixed in Stalwart otherwise: "
              "cisco-pdm stalwart reset")


def stalwart_problem(text: str, refused: bool) -> str:
    """Why a Stalwart server could not be read, with what to do after a refused login
    (the message of a login still paused already says it)."""
    if refused and "cisco-pdm stalwart reset" not in text:
        return f"{text}; {PAUSE_HINT}"
    return text


class Context:
    """Clients and storage, created only when a command needs them."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._axl: AxlClient | None = None
        self._ris: RisClient | None = None
        self._store: Store | None = None
        # The line services' runs (`directory-sync apply`): the engine's monotonic clock and its sleep,
        # and the wall time of the write log's rows (the tests give a fake clock: nothing sleeps).
        self.clock: Callable[[], float] = time.monotonic
        self.pause: Callable[[float], Any] = asyncio.sleep
        self.wall: Callable[[], float] = time.time

    def _cucm(self) -> None:
        self._axl, self._ris = cucm_clients(self.cfg, self.store)

    @property
    def axl(self) -> AxlClient:
        if self._axl is None:
            self._cucm()
        return self._axl

    @property
    def ris(self) -> RisClient:
        if self._ris is None:
            self._cucm()
        return self._ris

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(self.cfg.database.path)
        return self._store

    def cucm_missing(self) -> list[str]:
        """What CUCM lacks to be used (setup mode); empty when it can be."""
        return setup_needs(self.cfg, self.store)

    async def inventory(self) -> Inventory:
        return await load_inventory(self.axl, self.cfg.general.default_region)

    async def local_health(self) -> dict[str, Any] | None:
        """The local service's /health (local_health); None when it does not answer."""
        return await local_health(self.cfg)

    async def aclose(self) -> None:
        for client in (self._axl, self._ris):
            if client is not None:
                await client.aclose()
        if self._store is not None:
            self._store.close()


# ----- setup and settings ---------------------------------------------------

SETUP_MINUTES_MAX = 24 * 60


def _local_time(cfg: Config, when: datetime) -> str:
    """A time as the config page shows times: in web.timezone (else the server's)."""
    zone = ZoneInfo(cfg.web.timezone) if cfg.web.timezone else None
    return when.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z").strip()


async def cmd_setup_code(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """A one-time code that opens the config page's setup wizard: printed here once, kept
    only as a digest, never logged; a new code replaces the previous one. Run as the
    cisco-pdm user (the installer does). On a service that is set up, the code opens the
    wizard all the same: the way back in when nobody can log in any more."""
    if not 1 <= args.minutes <= SETUP_MINUTES_MAX:
        raise ConfigError(f"--minutes must be 1 to {SETUP_MINUTES_MAX}")
    needs = ctx.cucm_missing()
    if args.if_needed and not needs:  # an upgrade (deploy/install.sh): nothing to set up, config page or not
        print("CUCM is set up: no setup code needed (\"cisco-pdm setup-code\" prints one when nobody can log in to the "
              "config page any more)")
        return 0
    if not cfg.web.admin_base_url:
        raise ConfigError(f"web.admin_base_url is not set in {cfg.path}: the setup wizard is on the config page "
                          "(deploy/install.sh writes it)")
    had = ctx.store.setup_code_valid()
    code = ctx.store.new_setup_code(args.minutes * 60)
    log.warning("%s issued a one-time code for the config page's setup wizard, valid %d minute(s)%s", _operator(),
                args.minutes, "; the previous one no longer works" if had else "")
    until = _local_time(cfg, datetime.now().astimezone() + timedelta(minutes=args.minutes))
    print(f"Setup code: {code}")
    print(f"Open {setup_url(cfg)} and type it there before {until} ({args.minutes} min). It works until the setup is "
          "done; only the last code printed works.")
    print("Open it at exactly that address: its name must resolve from your browser (opened by IP address or by "
          "another name, its forms are refused).")
    print("The previous setup code no longer works: only this one does." if had else
          "Only one code works at a time: a new one replaces this one.")
    if needs:
        print(f"Setup mode: {', '.join(needs)} set nowhere yet.")
    else:
        print("CUCM is set up: the wizard starts from the current settings (to log in again when nobody can).")
    return 0


async def cmd_settings(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Every setting the config page sets, its value and where it comes from; CUCM's
    password: only where it comes from, never what it is. Nothing is asked of CUCM, and
    nothing is changed: settings are changed on the config page only."""
    info = ctx.store.setting_info()
    print(f"Configuration file  {cfg.path}")
    for note in cfg.notes:
        print(f"WARNING: {note}")
    print("Origins: database = set on the config page; default = Cisco PDM's own")
    print()
    print("In config.toml only (Cisco PDM needs them before its database and pages exist; the installer writes them):")
    for key in BOOTSTRAP:
        print(f"  {key:<38} {setting_text(cfg, key)}")
    for menu in SETTING_MENUS:
        print()
        print(menu)
        for key in PAGE_SETTINGS:
            if setting_menu(key) == menu:
                print(f"  {key:<38} {setting_text(cfg, key):<32} {origin_text(cfg, key, info)}")
        if menu == CUCM_MENU:
            print(f"  {'CUCM password':<38} {password_origin_text(cfg, ctx.store)}")
    print()
    needs = ctx.cucm_missing()
    if needs:
        print(f"Setup mode: yes, the service starts in setup mode: {', '.join(needs)} set nowhere; {setup_where(cfg)}")
    else:
        print("Setup mode: no, CUCM is set up: the service starts normally")
    if ctx.store.setup_code_valid():
        print("A setup code can still be used (\"cisco-pdm setup-code\" prints a new one, which replaces it).")
    return 0


# ----- CUCM commands ------------------------------------------------------


SETUP_MODE_LINE = "setup mode: CUCM not set up yet (cisco-pdm setup-code)"


async def cmd_check(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Test CUCM and the database. In setup mode (CUCM not set up yet), CUCM is not tested:
    it says so first, and how to set it up; 1 then."""
    needs = ctx.cucm_missing()
    if needs:
        print(SETUP_MODE_LINE)
        print(f"               {', '.join(needs)} set nowhere: {setup_where(cfg)}")
    print(f"Configuration  {cfg.path}")
    for note in cfg.notes:
        print(f"               WARNING: {note}")
    print(f"Settings       {settings_summary(cfg, ctx.store)}")
    if needs:
        print("CUCM           not checked (setup mode)")
        print(job_check_line(ctx.store, ctx.wall()))
        problems = []
    else:
        problems = await _check_cucm(cfg, ctx)
    for server in configured_stalwart(ctx.store):  # the servers set on the config page; none: no line
        print(f"Stalwart       {await stalwart_check_line(cfg, server, ctx.store)}")
    print(f"Database       {cfg.database.path}:{len(ctx.store.directories())} directories")
    if problems:
        print('\nRun "cisco-pdm report" to see the problems.')
    return 1 if needs else 0


async def _check_cucm(cfg: Config, ctx: Context) -> list:
    """cisco-pdm check's CUCM part: AXL, the inventory, phone services, the catalog,
    RisPort70, UDS and the admins. Returns the inventory's problems."""
    version = await ctx.axl.ccm_version()
    print(f"AXL            {ctx.axl.url}  OK, CUCM {version}")

    found = {(r.get("kind"), r.get("enum")): r.get("name") or "" for r in await ctx.axl.sql(CHECK_ENUMS_SQL)}
    unexpected = [
        f"{kind} {enum} = {found.get((kind, enum))!r} (expected something with {word!r})"
        for (kind, enum), word in EXPECTED_ENUMS.items()
        if word not in found.get((kind, enum), "").casefold()
    ]
    print(f"AXL SQL        OK{'' if not unexpected else ', but some values differ:'}")
    for text in unexpected:
        print(f"               WARNING: {text}")

    inv = await ctx.inventory()
    lines = sum(len(d.lines) for d in inv.devices.values())
    numbers = {line.e164 for d in inv.devices.values() for line in d.lines if line.e164}
    logged_in = sum(1 for d in inv.devices.values() if d.em_user)
    problems = inv.problems(cfg.cucm.device_ownership)
    print(
        f"Inventory      {len(inv.devices)} phones, {lines} lines, {len(numbers)} numbers, "
        f"{logged_in} Extension Mobility logins, {len(problems)} problems"
    )
    for note in inv.notes:
        print(f"               NOTE: {note}")
    print(f"User Locales   {user_locales_line(inv, cfg)}")

    url_warning = phone_url_warning(cfg)
    if url_warning:
        print(f"Phone URLs     WARNING: {url_warning}")

    try:
        services = await load_services(ctx.axl)
    except soap.CucmError as exc:
        print(f"Phone services WARNING: not read: {exc}")
    else:
        count = sum(len(found) for found in services.by_key.values())
        devices = sum(len(services.visible_devices(key)) for key in services.by_key)
        print(
            f"Phone services {count} CUCM service(s) open {len(services.by_key)} additional directories, "
            f"listed by {devices} subscribed device(s)"
        )
        print(f"               {subscription_check_line(cfg)}")
        shared_keys = {key for key in ctx.store.labels() if is_shared(key)}
        for key, found in sorted(services.by_key.items()):
            if key not in shared_keys:
                names = ", ".join(repr(s.name) for s in found)
                print(f"               WARNING: {names} open(s) {key}, an additional directory Cisco PDM does not have")
        try:
            plan, _ = await line_services_plan(cfg, ctx, services)
        except soap.CucmError as exc:
            print(f"Directory sync WARNING: the lines not read: {exc}")
        else:
            print(f"Directory sync {line_services_line(plan)}")
            for text in plan.held:
                print(f"               WARNING: {text}")
            try:
                print(f"               {await line_writes_line(cfg, ctx, plan, services)}")
            except soap.CucmError as exc:
                print(f"               WARNING: what holds the devices back not read: {exc}")
    print(job_check_line(ctx.store, ctx.wall()))  # from the database: also when CUCM's services were not read
    try:
        provisioning = await read_provisioning(ctx.axl)
    except soap.CucmError as exc:
        print(f"Provisioning   WARNING: Services Provisioning not read: {exc}")
    else:
        for i, text in enumerate(provisioning_lines(provisioning)):
            print(f"{'Provisioning' if i == 0 else '':<15}{text}")

    problems_found = await probe_catalog(ctx.axl)
    if problems_found:
        for text in problems_found:
            print(f"CUCM catalog   WARNING: {text}")
    else:
        print("CUCM catalog   OK: lines, users, Primary Extensions, partitions, LDAP directories (see \"cisco-pdm catalog\")")

    selection = await ctx.ris.select(d.name for d in inv.devices.values())
    registered = sum(1 for r in selection.devices.values() if r.registered)
    state = "OK" if selection.complete else "PARTIAL"
    print(f"RisPort70      {state}: {registered} of {len(inv.devices)} phones registered")
    for problem in selection.problems:
        print(f"               WARNING: {problem}")
    configured = {str(ip) for ip in cfg.phones.expressway_ips}
    for ip, names in sorted(shared_ips(selection.devices.values()).items()):
        if ip not in configured:
            print(
                f"               WARNING: {ip} is used by {len(names)} registered phones ({', '.join(names[:5])}"
                f"{', ...' if len(names) > 5 else ''}). If it is an Expressway-C, add it to phones.expressway_ips on "
                f"{set_on_page('phones.expressway_ips')}; directory requests from it are refused until then."
            )

    if cfg.web.admin_base_url:
        uds = UdsClient(cfg.cucm.publisher, verify=soap.tls_context(cfg.cucm.ca_pem))
        print(f"UDS            {uds.base}/  OK, version {await uds.version()} (login check of the config page)")
        admins = await load_admins(ctx.axl, cfg.web.admin_groups, cfg.web.admin_users)
        print(f'Admins         {len(admins)} account(s) may use the config page (see "cisco-pdm admins")')
        for note in admins.notes:
            print(f"               WARNING: {note}")
    return problems


def user_locales_line(inv: Inventory, cfg: Config) -> str:
    """cisco-pdm check: the User Locales installed on the cluster and the enterprise parameter
    Default User Locale, which the phones' screens follow (Inventory.user_locale)."""
    installed = ", ".join(sorted(set(inv.locales.values())))
    line = f"{installed} installed" if installed else "none read (see the note above)"
    if inv.default_locale:
        line += f"; Default User Locale {inv.default_locale}"
    else:
        line += f"; Default User Locale unknown: phones without a User Locale show {cfg.phones.language}"
    others = sorted({code for code in inv.locales.values() if screen_language(code, "") == ""})
    if others:
        line += (f"; Cisco PDM has no screens in {', '.join(others)}: such phones show the Default Screen Language "
                 f"({cfg.phones.language})")
    return line


def screen_language_line(inv: Inventory, cfg: Config, name: str) -> str:
    """cisco-pdm phone: the language of the phone's screens and why (Inventory.user_locale)."""
    locale, source = inv.user_locale(name)
    return language_reason(screen_language(locale, cfg.phones.language), locale, source)


async def stalwart_check_line(cfg: Config, server: StalwartConfig, store: Store) -> str:
    """One line for cisco-pdm check: can Cisco PDM log in, and how many books are shared with it."""
    try:
        client = stalwart_client(cfg, server, store)
    except (SecretError, ConfigError, ValueError) as exc:  # ConfigError: the pause file
        return f"{server.name} ({server.url}): ERROR {exc}"
    try:
        found = await shared_books(client, server.name)
    except (StalwartError, httpx.InvalidURL) as exc:
        problem = stalwart_problem(str(exc), isinstance(exc, StalwartAuthError))  # refused: what to do
        return f"{server.name} ({server.url}): ERROR {problem}"
    finally:
        await client.aclose()
    owners = len({b.account_id for b in found.books})
    line = (f"{server.name} ({server.url}): OK as {found.own_name}, {len(found.books)} book(s) shared by {owners} "
            "owner(s)")
    rights = sum(r.kind == "rights" for r in found.refused)
    unreadable = len(found.refused) - rights
    if rights:
        line += f"; WARNING: {rights} book(s) shared with more than read rights, not read"
    if unreadable:
        line += f"; WARNING: {unreadable} book(s) listed but not readable, not read"
    if found.unknown:
        line += f"; WARNING: the books of {len(found.unknown)} owner(s) could not be listed now"
    if found.notes:
        line += f"; {len(found.notes)} note(s)"
    if found.refused or found.unknown or found.notes:
        line += ' (see "cisco-pdm stalwart books")'
    return line


# ----- Stalwart commands ----------------------------------------------------


def _interval(seconds: int) -> str:
    """A reading interval as the config page sets it: in minutes."""
    return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds} s"


async def cmd_stalwart_servers(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """The Stalwart servers set on the config page, with whether Cisco PDM's app password is
    set (never what it is) and how many “Stalwart Address Book” sources each has. Nothing is
    asked of Stalwart, and nothing is changed: servers are set on the config page only."""
    rows = ctx.store.stalwart_servers()
    used: dict[str, list[int]] = defaultdict(list)
    for source in ctx.store.stalwart_sources():
        used[str(source.settings.get("server") or "?")].append(source.id)
    if not rows:
        print(NO_STALWART)
    for row in rows:
        server = row.config
        password = "no app password: set it on the config page"
        if row.password_set_at:  # when and by whom only: the value is never shown
            by = f" by {row.password_set_by}" if row.password_set_by else ""
            password = f"app password set {row.password_set_at}{by}"
        count = len(used.pop(server.name, []))
        print(f"{server.name:<16} {server.url}  Cisco PDM's account: {server.user}, read every "
              f"{_interval(server.refresh_seconds)}, {password}, {count} “Stalwart Address Book” source(s)")
    for name, ids in sorted(used.items()):  # no job reads them: they keep their entries, in error
        print(f"{name:<16} not on the config page: {len(ids)} “Stalwart Address Book” source(s) read by nothing "
              f"(source {', '.join(str(i) for i in ids)}): remove them, or add the server again")
    if rows:
        print(f"(set on {STALWART_PAGE}; the books shared with Cisco PDM: cisco-pdm stalwart books)")
    return 0


async def cmd_stalwart_books(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """The books shared with Cisco PDM on each server (or one), with their owners and the
    sources that use them."""
    status = 0
    labels = ctx.store.labels()
    for server in stalwart_servers(ctx.store, args.server):
        try:
            client = stalwart_client(cfg, server, ctx.store)
        except (SecretError, ConfigError, ValueError) as exc:
            print(f"{server.name}: {exc}", file=sys.stderr)
            status = 1
            continue
        try:
            found = await shared_books(client, server.name)
        except StalwartError as exc:
            problem = stalwart_problem(str(exc), isinstance(exc, StalwartAuthError))  # refused: what to do
            print(f"{server.name}: {problem}", file=sys.stderr)
            status = 1
            continue
        finally:
            await client.aclose()
        print(f"{server.name}  {server.url}  Cisco PDM's account: {found.own_name} (id {found.own_id}: owners share "
              "their books with this account, read only)")
        used = _sources_by_book(ctx.store, server.name)
        if not found.books:
            print("  no book shared with Cisco PDM yet")
        unused = 0
        for b in found.books:
            owner = f"{b.owner} ({b.owner_name})" if b.owner_name and b.owner_name != b.owner else b.owner
            extra = sorted(b.rights - {"mayRead"})
            print(f"  {b.account_id} {b.book_id:<10} {b.name!r:<34} {owner}" + (f"  rights also: {extra}" if extra else ""))
            sources = used.pop((b.account_id, b.book_id), [])
            _print_book_sources(sources, labels)
            unused += not sources
        for r in found.refused:
            book = f" {r.book_id} {r.book_name!r}" if r.book_id else ""
            print(f"  NOT READ {r.account_id}{book} {r.owner}: {r.reason}")
            for key in [k for k in used if k[0] == r.account_id and r.book_id in (k[1], None)]:
                _print_book_sources(used.pop(key), labels)
        for account_id, why in found.unknown.items():
            print(f"  UNKNOWN {account_id}: {why}")
            for key in [k for k in used if k[0] == account_id]:  # not known now: not "no longer shared"
                _print_book_sources(used.pop(key), labels)
        for note in found.notes:
            print(f"  NOTE {note}")
        if unused:
            print(f"  ({unused} book(s) used by no source: cisco-pdm source add-stalwart DIRECTORY {server.name} "
                  "ACCOUNT BOOK)")
        for (account_id, book_id), sources in sorted(used.items()):
            print(f"  NO LONGER SHARED {account_id} {book_id}: the service deletes the entries read from it (remove "
                  "these sources, or ask its owner to share it again)")
            _print_book_sources(sources, labels)
    return status


def _sources_by_book(store: Store, server: str) -> dict[tuple[str, str], list[SourceRow]]:
    """The “Stalwart Address Book” sources of a server by the book they read: (account, book)."""
    used: dict[tuple[str, str], list[SourceRow]] = defaultdict(list)
    for source in store.stalwart_sources(server):
        ref = book_ref(source.settings)
        if ref is not None and ref.server == server:
            used[(ref.account, ref.book)].append(source)
    return used


def _directory_text(key: str, labels: Mapping[str, str | None]) -> str:
    """A directory as the commands name it: its number or key, and its label."""
    label = labels.get(key)
    return f"{key} {label!r}" if label else key


def _print_book_sources(sources: Iterable[SourceRow], labels: Mapping[str, str | None]) -> None:
    """stalwart books: the sources that read a book (counts only: someone's own contacts)."""
    for s in sources:
        print(f"      source {s.id} of {_directory_text(s.number, labels)}: {s.contacts} entries ({s.status})")


async def cmd_stalwart_reset(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """End the pause after a refused login now (once fixed in Stalwart: a new app password
    saved on the config page ends it by itself)."""
    for server in stalwart_servers(ctx.store, args.server):
        had = reset_pause(stalwart_pause_file(cfg), server.url, server.user)
        print(f"{server.name}: " + ("the pause after a refused login is ended: the next request tries again"
                                    if had else "no pause"))
    return 0


async def cmd_stalwart_show(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """The entries a shared book would give (nothing is saved)."""
    server = stalwart_servers(ctx.store, args.server)[0]
    client = stalwart_client(cfg, server, ctx.store)
    try:
        read = await read_book(client, args.account, args.book, cfg.general.default_region, cfg.phones.outside_prefix)
    finally:
        await client.aclose()
    if isinstance(read, Gone):
        print(f"{server.name} {args.account} {args.book}: {read.reason}", file=sys.stderr)
        return 1
    print(f"{server.name} {args.account} {args.book}: {read.cards} card(s), {len(read.contacts)} entries, "
          f"{read.skipped} card(s) without a name or a number Cisco PDM can dial")
    for c in read.contacts:
        print(f"  {c.name:<32} {c.number:<16} {c.kind or ''}")
    return 0


async def cmd_device(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    inv = await ctx.inventory()
    device = inv.device(args.name)
    if device is None:
        print(f"{args.name}: no such phone in CUCM", file=sys.stderr)
        return 1
    try:
        selection = await ctx.ris.select([device.name])
    except (soap.CucmError, httpx.TransportError) as exc:
        _print_device(device, inv, None, cfg.cucm.device_ownership, ris_error=str(exc))
        return 0
    reg = selection.devices.get(device.key)
    error = "; ".join(selection.problems) if reg is None and selection.problems else None
    _print_device(device, inv, reg, cfg.cucm.device_ownership, ris_error=error)
    return 0


async def cmd_user(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    inv = await ctx.inventory()
    mode = cfg.cucm.device_ownership
    devices = inv.devices_of(args.userid, mode)
    print(f"User {args.userid}  (phones counted as theirs: {mode})")
    if not devices:
        print("  no phones")
        return 1
    user = args.userid.casefold()
    print("Phones:")
    for d in devices:
        if d.em_user:
            how = [f"Extension Mobility ({d.em_profile or 'profile'})"]
        else:
            how = []
            if d.owner and d.owner.casefold() == user:
                how.append("owner")
            if d.key in inv.controlled.get(user, ()):
                how.append("controlled")
        print(f"  {d.name:<16} {d.model or '':<22} {', '.join(how)}")
    print("Numbers on these phones:")
    for number, where in sorted(inv.numbers_of(args.userid, mode).items()):
        places = ", ".join(f"{d.name} line {line.index} ({_dn(line)})" for d, line in where)
        print(f"  {number:<14} {places}")
    return 0


async def cmd_number(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    number = to_e164(args.number, cfg.general.default_region)
    if number is None:
        print(f"{args.number!r} is not a usable phone number", file=sys.stderr)
        return 1
    inv = await ctx.inventory()
    where = inv.appearances(number)
    print(number)
    if not where:
        print("  not on any phone line")
        return 1
    mode = cfg.cucm.device_ownership
    for device, line in where:
        users = ", ".join(sorted(inv.users_of_device(device.key, mode))) or "no user"
        print(f"  {device.name:<16} line {line.index}  {_dn(line):<28} users: {users}")
    return 0


def line_services_line(plan: LinePlan) -> str:
    """cisco-pdm check: the line directories' services, and what the plan would change."""
    existing = plan.numbers_with_service
    line = f"{len(plan.numbers)} number(s) get a service, {existing} have Cisco PDM's in CUCM now"
    todo = _plan_counts(plan)
    line += f"; to do: {todo} (see \"cisco-pdm directory-sync plan\")" if todo else "; nothing to do"
    if plan.foreign:
        line += f"; {sum(len(v) for v in plan.foreign.values())} service(s) not Cisco PDM's open line numbers"
    if plan.not_numbers:
        line += f"; {len(plan.not_numbers)} number(s) of more than 15 digits (or fewer than 4) get none"
    return line


def _plan_counts(plan: LinePlan) -> str:
    parts = [
        (len(plan.add), "add"), (len(plan.update), "update"), (len(plan.remove), "remove"),
        (len(plan.subscribe), "subscribe"), (len(plan.unsubscribe), "unsubscribe"), (len(plan.rewrite), "rewrite"),
    ]
    return ", ".join(f"{verb} {count}" for count, verb in parts if count)


def _names(names: list[str], show_all: bool, limit: int = 8) -> str:
    if show_all or len(names) <= limit:
        return ", ".join(names)
    return ", ".join(names[:limit]) + f" (and {len(names) - limit} more: --all)"


async def line_services_plan(cfg: Config, ctx: Context, services=None) -> tuple[LinePlan, Carriers]:
    """The line services' plan from CUCM now (read only)."""
    carriers = await read_carriers(ctx.axl, cfg.general.default_region)
    services = services if services is not None else await load_services(ctx.axl)
    return plan_line_services(carriers, services, cfg.web.phone_base_url, ctx.store.labels(),
                              device_prefixes=cfg.phones.device_prefixes), carriers


LIST_MAX = 20  # numbers shown without --all


# ----- directory-sync: plan, apply, restore, stop (the design notes, 3.3, 3.9, 3.10, 3.13, 3.14) -----
#
# Copy names, directory labels and service names may be shown on these commands' stdout (they are
# in the run file too); never in a log line, whose texts name devices, numbers and 8-character
# uuids only.

LINE_LOG = logging.getLogger("ciscopdm.cli.lineservices")
# What `directory-sync apply`, `restore` and `stop` log at INFO whatever --verbose says (3.13): the
# engine's line per write and these commands' own lines, to stderr and to syslog (line_logging).
LINE_LOGGERS = ("ciscopdm.cucm.lineapply", LINE_LOG.name)
LOGGED_ACTIONS = ("apply", "restore", "stop")
SYSLOG_SOCKET = "/dev/log"
SYSLOG_IDENT = "cisco-pdm-cli"  # journalctl -t cisco-pdm-cli

# /health's lists of the service's CUCM jobs that a refused password paused or stopped (server.State.health).
HEALTH_STOPPED = "stopped (password refused, restart needed)"
HEALTH_PAUSED = "paused (CUCM refused the password, retried every 35 minutes)"
HEALTH_TIMEOUT = 5.0

NOTHING_SENT = "nothing sent"
NOTHING_READ = "nothing read"
JOB_STARTED = ("the directory sync job is started: Stop the job on System > Directory Sync Jobs, or with "
               "cisco-pdm directory-sync stop, first")
LOCK_TAKEN = ("the directory sync job's pass is writing, or another command-line run is (its lock, "
              "line-services.lock, is taken): try again once it ended")
NOT_APPLIED = "saved settings not applied yet: Restart Cisco PDM to Apply first"
LEFT_OUT_REFUSAL = ("{device} is left out on System > Phone Settings (Devices Left Out of Directory Sync): Cisco PDM "
                    "never writes it")
_DIGEST_RE = re.compile(r"[0-9a-f]{12}")


def os_user() -> str:
    """Who runs the command: SUDO_USER (sudo -u cisco-pdm ...), else the OS user."""
    user = os.environ.get("SUDO_USER")
    if not user:
        try:
            user = getpass.getuser()
        except (OSError, KeyError, ImportError):
            user = "?"
    return user


def line_actor() -> str:
    """Who writes, as the write log, the run file, the log and the job's state name it."""
    return f"command line ({os_user()})"


def line_logging() -> None:
    """`directory-sync apply`, `restore` and `stop` log their own lines at INFO, whatever --verbose
    says (3.13): to stderr, as every line of the command line, and to syslog with the identifier
    cisco-pdm-cli when /dev/log exists, so that `journalctl -t cisco-pdm-cli` keeps who wrote what.
    Those lines name devices, numbers and 8-character uuids only (never a label or a copy name)."""
    handler = None
    if os.path.exists(SYSLOG_SOCKET):
        try:
            handler = logging.handlers.SysLogHandler(address=SYSLOG_SOCKET)
        except OSError:
            handler = None
        else:
            handler.ident = f"{SYSLOG_IDENT}: "
            handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    for name in LINE_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        if handler is not None:
            logger.addHandler(handler)


def health_url(cfg: Config) -> tuple[str, str | None]:
    """The local service's /health, as the command line reaches it: its URL, and the Unix socket
    it goes through (web.listen_socket; None: TCP to web.listen_host, its loopback address when
    the service listens on every address)."""
    web = cfg.web
    if web.listen_socket:
        return "http://localhost/health", web.listen_socket
    ip = ipaddress.ip_address(web.listen_host)
    if ip.is_unspecified:
        ip = ipaddress.ip_address("::1" if ip.version == 6 else "127.0.0.1")
    host = f"[{ip}]" if ip.version == 6 else str(ip)
    return f"http://{host}:{web.listen_port}/health", None


async def local_health(cfg: Config) -> dict[str, Any] | None:
    """The local service's /health (its JSON, "ready" or not); None when it does not answer. Never
    through a proxy (trust_env=False): it is this host's own service."""
    url, socket_path = health_url(cfg)
    transport = httpx.AsyncHTTPTransport(uds=socket_path) if socket_path else None
    try:
        async with httpx.AsyncClient(transport=transport, timeout=HEALTH_TIMEOUT, trust_env=False) as client:
            response = await client.get(url)
        found = response.json()
    except (httpx.HTTPError, ValueError, OSError):
        return None
    return found if isinstance(found, dict) else None


def _job_names(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def health_refusal(cfg: Config, health: Mapping[str, Any] | None, *, apply: bool) -> tuple[str | None, list[str]]:
    """What the local service's /health says to a directory-sync command (3.3): why it does not start
    (None: it may), and the warnings `plan` prints instead.

    - A CUCM job of the service paused or stopped: CUCM refused Cisco PDM's password, and one more
      logon could lock the account it shares with the admins (axladmin). Both commands refuse.
    - /health does not answer, or its line_settings (the settings of the planner and the selection,
      the devices left out included, as the service started with them) is not linejob.line_settings
      of the saved ones: `apply` refuses (the remedy is the restart; no flag overrides it), `plan`
      warns. phones.line_writes_per_day and phones.line_sync_minutes are not in it: they limit or
      pace the job only, so those settings alone never refuse `apply`."""
    if health is None:
        text = ("the local service does not answer /health (is cisco-pdm running?): whether CUCM refuses its password, "
                "and whether the saved settings are applied, is not known")
        return (text, []) if apply else (None, [text])
    jobs = sorted({*_job_names(health.get(HEALTH_STOPPED)), *_job_names(health.get(HEALTH_PAUSED))})
    if jobs:
        return (f"the service's CUCM jobs are paused or stopped ({', '.join(jobs)}): CUCM refused Cisco PDM's "
                "password, and one more logon could lock its account; fix it on CUCM Settings and restart Cisco PDM "
                "first"), []
    if health.get("line_settings") != linejob.line_settings(cfg):
        if apply:
            return NOT_APPLIED, []
        return None, [f"{NOT_APPLIED} (this plan is made with the saved settings; the service and its job use the "
                      "running ones)"]
    return None, []


def _refused(text: str, tail: str = NOTHING_SENT) -> int:
    print(f"error: {text}: {tail}", file=sys.stderr)
    return 2


def line_setup_refusal(ctx: Context) -> str | None:
    """Setup mode: no AXL, or no web.phone_base_url (3.3)."""
    needs = ctx.cucm_missing()
    return f"{SETUP_MODE_LINE}: {', '.join(needs)} set nowhere" if needs else None


def refused_password_note(ctx: Context) -> None:
    """After CUCM refused the password to this command (its AuthGuard holds the refusal, 3.7), as
    the AuthGuard tells, not the run's stop (a 403 is not a refused password): every refused logon
    counts toward locking the account."""
    if ctx._axl is not None and ctx._axl.auth_retry_in() is not None:
        print(f"CUCM refused Cisco PDM's password: do not run any cisco-pdm command that contacts CUCM for the next "
              f"{soap.AUTH_RETRY_SECONDS // 60} minutes (each refused logon counts toward locking its account)",
              file=sys.stderr)


@dataclass(frozen=True)
class LineScope:
    """--number and --device (3.14): +E.164 numbers, device names in upper case."""

    numbers: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()

    def args(self) -> str:
        return " ".join([*(f"--number {n}" for n in self.numbers), *(f"--device {d}" for d in self.devices)])


def line_scope(cfg: Config, args: argparse.Namespace) -> LineScope:
    numbers = {_number_arg(cfg, n) for n in getattr(args, "number", None) or ()}
    devices = {d.strip().upper() for d in getattr(args, "device", None) or () if d.strip()}
    return LineScope(tuple(sorted(numbers)), tuple(sorted(devices)))


@dataclass(frozen=True)
class LineRead:
    """What a run's plan and selection are made from (3.3 step 2): CUCM's lines and services, the
    labels, the plan, the hold read (None: the plan writes nothing, so it is not made) and the models
    Cisco PDM has tried."""

    carriers: Carriers
    services: PhoneServices
    labels: Mapping[str, str | None]
    plan: LinePlan
    holds: HoldRead | None
    tried: frozenset[tuple[str, str]]

    def plan_read(self, cfg: Config) -> PlanRead:
        """What the engine checks each phone's own reads against (lineapply.PlanRead)."""
        holds = HoldRead("", {}) if self.holds is None else self.holds  # a plan that writes nothing: an empty one
        return PlanRead(self.carriers, self.services, holds, cfg.web.phone_base_url, cfg.general.default_region,
                        cfg.phones.device_prefixes, cfg.phones.line_services_excluded)


async def line_read(cfg: Config, ctx: Context) -> LineRead:
    """Fresh reads, as the job's pass makes them (3.3 step 2): the lines, the services, the labels,
    the plan, then the hold read when the plan writes anything. Any error raises: nothing is written
    from a read that failed."""
    carriers = await read_carriers(ctx.axl, cfg.general.default_region)
    services = await load_services(ctx.axl)
    labels = ctx.store.labels()
    plan = plan_line_services(carriers, services, cfg.web.phone_base_url, labels,
                              device_prefixes=cfg.phones.device_prefixes)
    holds = None if plan.empty else await lineapply.read_holds(ctx.axl, lineapply.plan_pkids(plan))
    tried = frozenset((t.model, t.protocol) for t in ctx.store.line_tried())
    return LineRead(carriers, services, labels, plan, holds, tried)


def line_selection(cfg: Config, read: LineRead, scope: LineScope) -> Selection:
    """What a command-line run writes (3.6): the plan with CUCM's holds and the devices left out on
    System > Phone Settings, the scope, the first phone of a model not tried alone, the cap. Never
    the job's holds: a person reads the list and its digest, so a removal goes with no 3-pass wait
    and the per-phone limit does not apply."""
    return lineapply.select(read.plan, read.services, read.holds.devices if read.holds is not None else {},
                            labels=read.labels, phone_base_url=cfg.web.phone_base_url,
                            device_prefixes=cfg.phones.device_prefixes, tried=read.tried, numbers=scope.numbers,
                            devices=scope.devices, excluded=cfg.phones.line_services_excluded)


async def line_writes_line(cfg: Config, ctx: Context, plan: LinePlan, services: PhoneServices) -> str:
    """cisco-pdm check's line (3.9): what the plan writes, the phones that restart and what is held,
    over all the runs it takes (no cap, every model as if tried): the counts, not the next run."""
    holds = {} if plan.empty else (await lineapply.read_holds(ctx.axl, lineapply.plan_pkids(plan))).devices
    tried = {(d.model, d.protocol) for d in holds.values() if d.model and d.protocol}
    selection = lineapply.select(plan, services, holds, labels=ctx.store.labels(),
                                 phone_base_url=cfg.web.phone_base_url, device_prefixes=cfg.phones.device_prefixes,
                                 tried=tried, cap=plan.writes(), excluded=cfg.phones.line_services_excluded)
    writes, phones, held = selection.writes(), len(selection.phones), len(selection.held)
    return (plural("1 write", "{n} writes", writes).format(n=writes) + ", "
            + plural("1 phone would restart", "{n} phones would restart", phones).format(n=phones)
            + f", {held} held (see \"cisco-pdm directory-sync plan\")")


def _ago(seconds: float) -> str:
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 1:
        return "less than a minute"
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


def _record_subject(record: LineInFlight) -> str:
    return WriteItem(record.op, number=record.number, device=record.device, service=record.service).subject


def line_job_text(state: LineJob, now: float) -> tuple[str, bool]:
    """The job's state in one line, from the database (3.19), and whether it is a warning (a brake).
    A write still in flight shows as in flight. Names devices, numbers, 8-character uuids, and who
    started or stopped it; never a label."""
    if state.started:
        text = f"Started (since {linejob.utc_text(state.started_at or state.changed_at)})"
        if state.running_since is not None:
            text += f"; a pass runs since {linejob.utc_text(state.running_since)}"
        last = state.last_pass
        if last is not None:
            text += f"; last pass {_ago(now - last.at)} ago: {last.written} written, {last.held} held"
            if last.waiting:
                text += ", " + plural("1 removal waiting", "{n} removals waiting", last.waiting).format(n=last.waiting)
            if last.run_file:
                text += f" (run file {last.run_file})"
        if state.running_since is None and state.next_pass_at is not None:
            due = state.next_pass_at - now
            text += "; next now" if due <= 0 else f"; next in {max(1, math.ceil(due / 60))} min"
    else:
        text = f"Stopped by {state.changed_by} at {linejob.utc_text(state.changed_at)}"
        if state.reason:
            text += f": {state.reason}"
        # Activate Selected while the job is stopped: one pass, which may be writing now.
        if state.run_once_at is not None:
            text += (f"; a pass asked by Activate Selected runs since {linejob.utc_text(state.running_since)}"
                     if state.running_since is not None else
                     f"; a pass asked by Activate Selected at {linejob.utc_text(state.run_once_at)}, not begun yet")
    record = state.in_flight
    if record is not None:
        text += f"; a write in flight: {_record_subject(record)} since {linejob.utc_text(record.at)}"
        if state.running_since is None:
            text += (" (cut by a shutdown of Cisco PDM)" if record.shutdown else " (cut by a restart of Cisco PDM?)")
            text += f": {linejob.SETTLED_AT_START}"
    if state.error and state.error_at is not None and (state.last_pass is None or state.error_at >= state.last_pass.at):
        text += f"; last error at {linejob.utc_text(state.error_at)}: {state.error}"
    return text, state.braked


def job_check_line(store: Store, now: float) -> str:
    """cisco-pdm check's job line (3.19), read from the database; a WARNING after a brake."""
    try:
        text, warning = line_job_text(store.line_job(), now)
    except (StoreError, sqlite3.Error) as exc:
        return f"Directory sync WARNING: the job's state not read: {exc}"
    return f"Directory sync {'WARNING: ' if warning else ''}job: {text}"


def _in_flight_refusal(record: LineInFlight) -> str:
    return (f"the job's write {_record_subject(record)} of {linejob.utc_text(record.at)} is not settled (a restart of "
            f"Cisco PDM cut it): {linejob.SETTLED_AT_START}; a write from here would change what it is compared with")


def _copy_name(services: PhoneServices, change: SubscriptionChange) -> str | None:
    """A rewrite's copy name as the plan's read saw it (stdout only: it may be a label)."""
    for sub in services.subscriptions_of(change.service or ""):
        if sub.pkid == change.subscription:
            return sub.name
    return None


def rename_lines(plan: LinePlan, services: PhoneServices, names: Mapping[str, str]) -> list[str]:
    """3.9's "renaming X restarts N phones": one line per number of `names` (number -> its
    service's wanted name) whose plan rewrites copies named otherwise (a directory renamed, Self
    Care names), N counting its phones with such a copy over the whole plan, every run it takes,
    not only the next one's (a device profile is not a phone: left out). Stdout only: a name can be
    a label."""
    renamed: dict[str, set[str]] = defaultdict(set)
    for change in plan.rewrite:
        name = names.get(change.number)
        old = _copy_name(services, change)
        if name is not None and old is not None and old != name and not change.profile:
            renamed[change.number].add(change.key)
    return [f"renaming {number} to {names[number]!r} restarts "
            + plural("1 phone", "{n} phones", len(keys)).format(n=len(keys))
            for number, keys in sorted(renamed.items())]


def _change_text(op: str, change: SubscriptionChange, selection: Selection, services: PhoneServices) -> str:
    number = change.number
    if op == UNSUBSCRIBE:
        return f"unsubscribe {number} (service {short(change.service or '')})"
    wanted = selection.wanted.get(number)
    name = wanted.name if wanted is not None else number
    if op == SUBSCRIBE:
        return f"subscribe {number}" + (f" as {name!r}" if name != number else "")
    old = _copy_name(services, change)
    if old is not None and old != name:
        return f"rename {number} {old!r} -> {name!r}"
    return f"rewrite {number}: its URL"


def _service_texts(selection: Selection) -> dict[str, list[str]]:
    """The selection's numbers, each with what happens to its service (stdout: names allowed)."""
    texts: dict[str, list[str]] = defaultdict(list)
    for change in selection.adds:
        texts[change.wanted.number].append(f"service to add: {change.wanted.name!r}")
    for change in selection.updates:
        texts[change.wanted.number].append(f"service {short(change.current.uuid)} to update: "
                                           f"{', '.join(change.fields)}")
    for removal in selection.removals:
        texts[removal.service.number or "?"].append(f"service {short(removal.service.uuid)} to remove "
                                                    f"({removal.reason})")
    for phone in selection.phones:
        for op, change in phone.changes():
            if op != UNSUBSCRIBE and change.service and change.number not in texts:
                texts[change.number].append(f"service {short(change.service)}: no change")
    return texts


def print_selection(selection: Selection, read: LineRead, digest: str, scope: LineScope) -> None:
    """The list a command-line run writes (3.9): each number's service, every phone that restarts
    with its model, protocol, usual downtime and why, the holds, the first of a model, what is left,
    then the digest and the command that writes it."""
    for number, texts in sorted(_service_texts(selection).items()):
        print(f"{number}  {'; '.join(texts)}")
    for text in rename_lines(read.plan, read.services, {n: w.name for n, w in selection.wanted.items()}):
        print(text)
    restarts = restart_list(selection)
    if restarts:
        print(f"Phones to write. Each restarts, and the run waits until it is registered again (at most "
              f"{RIS_WAIT_SECONDS // 60} min):")
        for phone, restart in zip(selection.phones, restarts, strict=True):
            down = f"about {restart.downtime} s down" if restart.downtime else "downtime not known"
            changes = "; ".join(_change_text(op, c, selection, read.services) for op, c in phone.changes())
            print(f"  {phone.device:<16} {restart.model + ' ' + restart.protocol:<18} {down:<17} {changes}")
    for hold in selection.held:
        print(f"Held: {hold.line()}")
    first = next((r for r in restarts if r.first), None)
    if first is not None:
        print(f"{first.device} ({first.model} {first.protocol}) is the first of its model: this run writes it alone")
    if selection.again:
        again = len(selection.again)
        print(plural("1 of these phones will restart again for other numbers",
                     "{n} of these phones will restart again for other numbers", again).format(n=again)
              + f": {', '.join(selection.again)}")
    if selection.left:
        print(plural("1 more write is left", "{n} more writes are left", selection.left).format(n=selection.left)
              + f" for the next run (at most {MAX_WRITES_PER_PASS} per run)")
    found = {p.key for p in selection.phones} | {h.device.upper() for h in selection.held if h.device}
    for device in scope.devices:
        if device not in found:
            print(f"NOTE: {device}: nothing to write for it")
    writes = selection.writes()
    if not writes:
        print("Nothing to write" + (" in this scope." if scope.args() else "."))
        return
    print(plural("1 write", "{n} writes", writes).format(n=writes) + ", "
          + plural("1 phone restarts", "{n} phones restart", len(restarts)).format(n=len(restarts))
          + (f", {run_minutes(restarts)} (at least {PACE_SECONDS} s between phones)" if restarts else "")
          + f". Digest {digest}")
    scoped = f"{scope.args()} " if scope.args() else ""
    print(f"To write them: {COMMAND} directory-sync apply {scoped}--confirm {digest}")


def print_job(store: Store, now: float) -> None:
    """`directory-sync plan`'s part on the job (3.14): its state, its holds until the next Start, the
    removals waiting at its last pass and the phones it wrote in the last 24 hours, from the
    database. A write still in flight shows as in flight."""
    try:
        state = store.line_job()
        holds = store.line_holds()
        writes = store.line_writes(now - linejob.DAY_SECONDS)
    except (StoreError, sqlite3.Error) as exc:
        print(f"\nDirectory sync job: WARNING: its state not read: {exc}")
        return
    text, warning = line_job_text(state, now)
    print(f"\nDirectory sync job: {'WARNING: ' if warning else ''}{text}")
    if holds:
        print(f"Held by the job until the next Start: {len(holds)}")
        for row in holds:
            print(f"  {linejob.item_line(row)} (since {linejob.utc_text(row.at)})")
    last = state.last_pass
    if last is not None and last.waiting:
        print(f"Removals waiting at its last pass ({linejob.utc_text(last.at)}): {last.waiting}")
        items = [item for item in last.items if item.kind == linejob.REMOVAL_WAITING]
        for item in items:
            print(f"  {linejob.item_line(item)}")
        if last.waiting > len(items):
            print(f"  and {last.waiting - len(items)} more")
    phones = linejob.written_phones(writes, now=now)
    flying = {w.device.upper() for w in writes
              if w.actor == linejob.JOB and w.outcome == LINE_IN_FLIGHT and w.op == PHONE_WRITE and w.device}
    print(f"Phones the job wrote in 24 hours: {len(phones)}")
    for phone in phones:
        times = plural("1 write", "{n} writes", phone.writes).format(n=phone.writes)
        print(f"  {phone.device:<16} {times}, the last at {linejob.utc_text(phone.last)}"
              + (" (in flight)" if phone.device.upper() in flying else ""))


async def cmd_line_services_plan(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """What Cisco PDM would write in CUCM for the line directories' services (lineservices.py), what
    `directory-sync apply` with the same scope would write now, with its digest, and the job's state
    (3.14). Reads CUCM; writes nothing, and never takes the file lock (it works during a pass)."""
    try:
        return await _line_services_plan(cfg, args, ctx)
    finally:
        refused_password_note(ctx)


async def _line_services_plan(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    scope = line_scope(cfg, args)
    refusal = line_setup_refusal(ctx)
    if refusal is not None:
        return _refused(refusal, NOTHING_READ)
    refusal, warnings = health_refusal(cfg, await ctx.local_health(), apply=False)
    if refusal is not None:
        return _refused(refusal, NOTHING_READ)
    read = await line_read(cfg, ctx)
    plan, carriers = read.plan, read.carriers
    show_all = bool(getattr(args, "all", False))
    print("Read only: nothing is written to CUCM.")
    for text in warnings:
        print(f"WARNING: {text}")
    print(f"Numbers        {len(carriers.by_number)} on {carriers.appearances} line appearance(s); "
          f"{len(plan.numbers)} get a service")
    why: dict[str, set[str]] = {}
    for left in plan.left_out.values():
        for holder, reason in left:
            why.setdefault(reason, set()).add(holder.name)
    for reason, names in sorted(why.items()):
        print(f"               left out, {reason}: {_names(sorted(names, key=str.upper), show_all)}")
    if plan.not_numbers:
        print(f"               no service, more than 15 digits (or fewer than 4): "
              f"{_names(list(plan.not_numbers), show_all)}")
    print(f"Services       add {len(plan.add)}, update {len(plan.update)}, remove {len(plan.remove)}"
          + (f" (with {plan.removed_subscriptions} subscription(s))" if plan.remove else "")
          + f"; each: Directories, XML Service, priority {PRIORITY}, not Enterprise Subscription")
    devices = {c.key for c in plan.subscribe}
    print(f"Subscriptions  subscribe {len(plan.subscribe)} on {len(devices)} device(s), unsubscribe "
          f"{len(plan.unsubscribe)}, rewrite {len(plan.rewrite)}; {plan.line_subscriptions} now")
    print(f"Writes         {plan.writes()} (at most {MAX_WRITES_PER_PASS} per pass)")
    for text in plan.held:
        print(f"               HELD: {text}")
    for text in plan.reported:
        print(f"               NOTE: {text}")
    for number, others in sorted(plan.foreign.items()):
        names = ", ".join(f"{s.name!r} ({s.uuid})" for s in others)
        print(f"               NOTE: {number} is also opened by {names}: not Cisco PDM's, left as they are")
    if plan.url_changes:
        phones = sum(u.subscribers for u in plan.url_changes)
        print("               URL change: "
              + plural("1 service", "{n} services", len(plan.url_changes)).format(n=len(plan.url_changes)) + ", "
              + plural("1 phone would restart", "{n} phones would restart", phones).format(n=phones)
              + " (each subscription keeps its copy of the old URL); held while they have subscribers")
    want = {c.wanted.number: c.wanted.name for c in (*plan.add, *plan.update)}
    names = {n: want.get(n) or wanted_service(n, read.labels.get(n), cfg.web.phone_base_url).name
             for n in {c.number for c in plan.rewrite}}
    for text in rename_lines(plan, read.services, names):
        print(f"               {text}")
    if plan.other_host:
        count = len(plan.other_host)
        print("               WARNING: "
              + plural("1 service points", "{n} services point", count).format(n=count)
              + " to another host: another Cisco PDM, or a changed base URL? ("
              + ", ".join(f"{s.number or '?'}: {s.uuid}" for s in plan.other_host)
              + "); the job holds their numbers")

    by_number: dict[str, list[str]] = {}
    for change in plan.add:
        by_number.setdefault(change.wanted.number, []).append(f"service to add: {change.wanted.name!r}, "
                                                               f"{change.wanted.url}")
    for change in plan.update:
        by_number.setdefault(change.wanted.number, []).append(
            f"service {change.current.name!r} ({change.current.uuid}) to update: {', '.join(change.fields)}")
    for removal in plan.remove:
        service = removal.service
        by_number.setdefault(service.number or "?", []).append(
            f"service {service.name!r} ({service.uuid}) to remove, with {removal.subscriptions} subscription(s)"
            + (f" and {removal.buttons} Service URL button(s)" if removal.buttons else "")
            + f": {removal.reason}")
    for what, changes in (("subscribe", plan.subscribe), ("unsubscribe", plan.unsubscribe),
                          ("rewrite", plan.rewrite)):
        grouped: dict[str, list[str]] = {}
        for c in changes:
            grouped.setdefault(c.number, []).append(c.device + (" (profile)" if c.profile else ""))
        for number, names in grouped.items():
            by_number.setdefault(number, []).append(f"{what}: {_names(names, show_all)}")
    for number, found in plan.held_adds.items():  # work left, not "nothing to do"
        by_number.setdefault(number, []).append(
            f"HELD: no service added while {', '.join(s.uuid for s in found)} has Cisco PDM's description for it")
    # The numbers with something to do first: the changes are never hidden behind "nothing to do".
    # With --number, only those numbers.
    in_scope = set(scope.numbers)
    changed = sorted(n for n in by_number if not in_scope or n in in_scope)
    quiet = sorted(n for n in set(plan.numbers) - set(by_number) if not in_scope or n in in_scope)
    shown = changed + quiet if show_all else (changed + quiet)[:max(LIST_MAX, len(changed))]
    directories = {d.number: d for d in ctx.store.directories()}
    for number in shown:
        found = directories.get(number)
        if found is None:
            about = "no directory in Cisco PDM: shows empty"
        else:
            about = (f"directory {found.label!r}" if found.label else "directory without a name") + (
                f", {found.contacts} contact(s)")
        print(f"\n{number}  ({about})")
        for text in by_number.get(number, ["nothing to do"]):
            print(f"    {text}")
        for holder, reason in plan.left_out.get(number, ()):
            print(f"    left out ({reason}): {holder.name}")
    hidden = len(changed) + len(quiet) - len(shown)
    if hidden:
        print(f"\n({hidden} more number(s) with nothing to do: --all)")

    selection = line_selection(cfg, read, scope)
    command = f"{COMMAND} directory-sync apply" + (f" {scope.args()}" if scope.args() else "")
    print(f"\nWhat \"{command}\" would write now (read only: nothing sent):")
    print_selection(selection, read, lineapply.digest(selection), scope)
    print_job(ctx.store, ctx.wall())
    return 0


class LineWriteLog:
    """`directory-sync apply`'s on_write (3.10, 3.18): each POST's row in the database's write log,
    committed "in flight" before it and settled after it, by this command line's actor. The job's
    60-minute spacing counts these rows (never its per-phone limit: they are not the job's). One
    write is in flight at a time; any failure raises: the engine then sends nothing (before) or
    stops (after)."""

    def __init__(self, store: Store, actor: str, wall: Callable[[], float]) -> None:
        self.store, self.actor, self.wall = store, actor, wall
        self.row: int | None = None

    def __call__(self, item: WriteItem, phase: str) -> None:
        if phase == BEFORE:
            self.row = self.store.record_line_write(self.actor, item.op, device=item.device, number=item.number,
                                                    service=item.service, now=self.wall())
            return
        row, self.row = self.row, None
        if row is None:
            raise StoreError(f"{item.subject}: its {item.op} was settled with no row in the write log")
        self.store.settle_line_write(row, phase, service=item.service if item.op == ADD else None)


def _entry_line(entry: Any) -> str:
    return (f"{short(entry.uuid or '?')} {entry.name!r} {entry.url} button {entry.button}"
            + (f" ascii {entry.ascii!r}" if entry.ascii else ""))


def print_result(result: ItemResult) -> None:
    """One settled write, as `directory-sync apply` prints it (3.14): the engine's reason, the
    error's whole text, and a phone's lists when it is not as sent (stdout only: they hold copy
    names and labels)."""
    item = result.item
    text = f"  {item.op} {item.subject}: {result.outcome}" + (f": {result.reason}" if result.reason else "")
    if result.back is not None:
        text += f"; restarted, back after {result.back:.0f} s"
    elif item.op == PHONE_WRITE and result.outcome == DONE and item.seen is not None and not item.seen.registered:
        text += "; not registered before: not waited for"
    if result.seconds is not None:
        text += f" ({result.seconds:.2f} s)"
    print(text)
    if result.detail and result.detail != result.reason:
        print(f"      {result.detail}")
    if item.op == PHONE_WRITE and result.outcome in (DIFFERS, MAYBE_DONE, UNCHECKED, NOT_BACK, NOT_CONFIRMED):
        for name, entries in (("before", result.phone_before), ("sent", result.phone_sent),
                              ("after", result.phone_after)):
            print(f"      {name}:" + ("" if entries is not None else " not read"))
            for entry in entries or ():
                print(f"        {_entry_line(entry)}")


async def cmd_line_services_apply(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Write what the plan selects (3.3, 3.14). Without --confirm: the list and its digest, nothing
    sent. With --confirm DIGEST: fresh reads, and the writes only if the digest is the same.

    It takes the file lock first (refused while the job's pass, or another run, holds it), and only
    then reads the job's state, so that no Start slips in between: it refuses while the job is
    started, and while a write of the job is still in flight (a restart cut it: the job's next pass
    settles it against the run file's lists, which a write from here would change). Then the local
    /health: a paused service, or saved settings not applied, refuse it. Exit codes: 0 everything
    done and checked; 1 something held, refused by a fault or left; 2 the run stopped, or it refused
    to start. A confirmed run's row in the run history is submitted when the command started."""
    submitted = ctx.wall()  # when the command started: its run's Submit Date Time
    confirm = getattr(args, "confirm", None)
    if confirm is not None and not _DIGEST_RE.fullmatch(confirm):
        return _refused(f"--confirm {confirm!r}: a digest is 12 hex characters, as this command prints it")
    scope = line_scope(cfg, args)
    refusal = line_setup_refusal(ctx)
    if refusal is not None:
        return _refused(refusal)
    return await with_line_lock(ctx, lambda: _line_services_apply(cfg, ctx, scope, confirm, submitted))


async def with_line_lock(ctx: Context, work: Callable[[], Awaitable[int]]) -> int:
    """`apply`'s and `restore`'s work under the writers' file lock (3.11), taken before anything
    else they read, held to their end: refused (2) while the job's pass, or another command-line
    run, holds it. After it, the note on a password CUCM refused to this command, if it did."""
    lock = FileLock(lineapply.lock_path(ctx.store.path))
    try:
        lock.acquire()
    except LockTaken:
        return _refused(LOCK_TAKEN)
    except OSError as exc:
        return _refused(f"the lock {lock.path} cannot be taken ({exc})")
    try:
        return await work()
    finally:
        lock.release()
        refused_password_note(ctx)


async def writer_refusal(cfg: Config, ctx: Context) -> str | None:
    """Why `apply` or `restore` does not write (3.3), asked once the file lock is taken, so that
    no Start slips in between; None: it may. The job's state cannot be read; the job is started; a
    write of the job is still in flight (a restart cut it: Cisco PDM settles it as it starts, CUCM
    against the run file's lists, which a write from here would upset); or the local /health refuses
    (health_refusal: a paused service, saved settings not applied)."""
    try:
        state = ctx.store.line_job()
    except (StoreError, sqlite3.Error) as exc:
        return f"the directory sync job's state cannot be read ({exc})"
    if state.started:
        return JOB_STARTED
    if state.in_flight is not None:
        return _in_flight_refusal(state.in_flight)
    refusal, _ = health_refusal(cfg, await ctx.local_health(), apply=True)
    return refusal


async def _line_services_apply(cfg: Config, ctx: Context, scope: LineScope, confirm: str | None,
                               submitted: float) -> int:
    refusal = await writer_refusal(cfg, ctx)
    if refusal is not None:
        return _refused(refusal)
    try:
        read = await line_read(cfg, ctx)
    except (soap.CucmError, httpx.HTTPError) as exc:
        return _refused(f"cannot read CUCM ({exc})")
    selection = line_selection(cfg, read, scope)
    digest = lineapply.digest(selection)
    if confirm is None:
        print("Read only until --confirm: nothing sent.")
        print_selection(selection, read, digest, scope)
        return 0
    if digest != confirm:
        print(f"CUCM or Cisco PDM changed since the list was shown (digest {confirm}): {NOTHING_SENT}. The list now:")
        print_selection(selection, read, digest, scope)
        return 2
    return await _line_services_run(cfg, ctx, read, selection, digest, submitted)


async def _line_services_run(cfg: Config, ctx: Context, read: LineRead, selection: Selection, digest: str,
                             submitted: float) -> int:
    """The confirmed run (3.3 steps 5 and 6): the engine's Run, made here so that its results stay
    readable when something not foreseen escapes it (exit 2); then a fresh plan, for what is left.
    `submitted`: when the command started (its row's Submit Date Time)."""
    actor = line_actor()
    run_file = RunFile(lineapply.runs_folder(ctx.store.path), actor=actor, digest=digest, numbers=selection.numbers,
                       devices=selection.devices)
    restarts = len(selection.phones)
    print(f"Digest {digest} confirmed: "
          + plural("1 write", "{n} writes", selection.writes()).format(n=selection.writes()) + ", "
          + plural("1 phone restarts", "{n} phones restart", restarts).format(n=restarts) + ".")
    for hold in selection.held:
        print(f"Held: {hold.line()}")
    # Its name is final only once the file is written: another run's file may have this one.
    print(f"Run file (expected): {run_file.path}, once its first write is recorded")
    run = Run(ctx.axl, asyncio.Lock(), on_write=LineWriteLog(ctx.store, actor, ctx.wall), report=print_result,
              actor=actor, sleep=True, clock=ctx.clock, ris=ctx.ris, pause=ctx.pause, run_file=run_file)
    started, launched = ctx.clock(), ctx.wall()
    failed: Exception | None = None
    try:
        report = await run.apply(selection, read.plan_read(cfg))
    except Exception as exc:  # not foreseen: the run stops; what it did is in run.results and the run file
        failed = exc
        LINE_LOG.error("line services: %s: the run stopped on an error not foreseen (%s): see its run file", actor,
                       linejob.error_words(exc))
        print(f"The run stopped on an error not foreseen: {type(exc).__name__}: {exc}")
        report = Report(tuple(run.results), (*selection.held, *run.held),
                        run.stopped or Stop(BUG, f"an error not foreseen ({linejob.error_words(exc)})"),
                        selection.left, run_file.path if run_file.written else None, ctx.clock() - started)
    print(f"Run: {report.line()}")
    if report.stopped is not None:
        print(f"Stopped: {report.stopped.reason}")
    for hold in report.held[len(selection.held):]:
        print(f"Held while writing: {hold.line()}")
    print(f"Run file: {report.run_file}" if report.run_file is not None else "No run file: nothing was written.")
    record_line_run(ctx, linejob.APPLY, launched, report, actor, submitted=submitted)
    stored = first_tried(ctx, actor, selection, report.results)
    waiting = ""
    refused = report.stopped is not None and report.stopped.kind == lineapply.REFUSED  # a 401 or a 403
    if failed is None and not refused and ctx.axl.auth_retry_in() is None:
        try:
            after, _ = await line_services_plan(cfg, ctx)
        except Exception as exc:  # read only, and only for what is left: the run's summary line still comes
            print(f"WARNING: the plan after the run not read: {type(exc).__name__}: {exc}")
        else:
            todo = _plan_counts(after)
            print(f"Left now: {todo} (see \"{COMMAND} directory-sync plan\")" if todo else "Left now: nothing to do")
            removals = len(linejob.planned_removals(after))
            waiting = "; " + plural("1 removal waiting", "{n} removals waiting", removals).format(n=removals)
    LINE_LOG.info("line services: %s: run: %s%s", actor, report.line(), waiting)
    return 2 if failed is not None or not stored else report.exit_code


def record_line_run(ctx: Context, kind: str, launched: float, report: Report, actor: str, *,
                    submitted: float | None = None) -> None:
    """A confirmed `apply` or `restore` run in the run history (System > Directory Sync Jobs: a job of
    Find and List Jobs, and its own page), with the OS user who ran it: its Job Result Status and its counts
    (linejob.run_result, run_counts), its run file's name, when it was launched (its writes began)
    and when it was submitted (`submitted`: when the command started). One that cannot be stored
    is a warning: the run itself is over, and its exit code stays."""
    result = linejob.run_result(report)
    processed, failed, total = linejob.run_counts(report, len(report.held))
    try:
        ctx.store.add_line_run(kind, launched, result, processed=processed, failed=failed, total=total,
                               who=os_user(), run_file=None if report.run_file is None else report.run_file.name,
                               submitted=submitted)
    except (StoreError, sqlite3.Error) as exc:
        LINE_LOG.warning("line services: %s: the run's result could not be stored in the run history (%s)", actor,
                         type(exc).__name__)
        print(f"WARNING: the run's result could not be stored for System > Directory Sync Jobs ({exc})",
              file=sys.stderr)


def first_tried(ctx: Context, actor: str, selection: Selection, results: Sequence[ItemResult]) -> bool:
    """The first phone of a model not tried yet (3.6), which the run wrote alone: once it is
    written, checked and seen back, its model and protocol count as tried (a line_tried row, as
    the job adds one), so that the next run goes on with the rest of that model, once you have
    checked its screen. Not seen back (it was not registered before its write), the model stays
    untried: the next run writes one more phone of it alone. False when the row could not be stored
    (the database could not be written: exit 2)."""
    key = (selection.first or "").upper()
    phone = next((p for p in selection.phones if p.key == key), None)
    done = [r for r in results if r.item.op == PHONE_WRITE and (r.item.device or "").upper() == key
            and r.outcome == DONE]
    if phone is None or not done:
        return True
    model = f"{phone.model} {phone.protocol}"
    if done[0].back is None:
        print(f"{phone.device} ({model}), the first of its model, was not registered before its write, so it was not "
              f"seen back: {model} is not tried yet, and the next run writes one more phone of it alone")
        return True
    try:
        ctx.store.add_line_tried(phone.model, phone.protocol, phone.device, now=ctx.wall())
    except (StoreError, sqlite3.Error) as exc:
        LINE_LOG.warning("line services: %s: %s: %s could not be stored as tried (%s)", actor, phone.device, model,
                         type(exc).__name__)
        print(f"error: {phone.device} was written, checked and seen back, but {model} could not be stored as tried "
              f"(the database could not be written: {exc}): the next run writes one more phone of it alone",
              file=sys.stderr)
        return False
    LINE_LOG.info("line services: %s: %s: tried: %s written, checked and back", actor, model, phone.device)
    print(f"{phone.device} ({model}), the first of its model, was written, checked and seen back: {model} counts as "
          "tried from now on. Check its screen before the next run, which writes the other phones of that model.")
    return True


def restore_path(ctx: Context, given: str) -> Path:
    """--from: the run file as given, made absolute (the restore's own run file names it); a name
    alone that is not in the current folder is looked for in the run files' folder beside the
    database (check names the job's last one so)."""
    path = Path(given)
    if not path.exists() and path.name == given:
        found = lineapply.runs_folder(ctx.store.path) / given
        if found.exists():
            path = found
    return Path(os.path.abspath(path))


def _added_notes(target: lineapply.RestoreTarget) -> list[str]:
    """What restore says of the services that run added whose entry leaves the phone (3.10): it
    leaves them as they are, and the removal of one is a step of its own."""
    return [f"NOTE: service {short(uuid)}, which that run added for {number}, leaves this phone: restore puts phones "
            "back only. Once no phone lists it, it can be removed (removeIpPhoneServices, with the job stopped) as a "
            f"step of its own; while a line has {number}, plan subscribes its phones to it again."
            for uuid, number in target.added_taken_off()]


def print_restore(target: lineapply.RestoreTarget, entries: Sequence[Any] | None, holds: Sequence[Any],
                  digest: str) -> None:
    """What `directory-sync restore` would send (3.10): the phone and its write in the run file, the
    list sent back with its names (stdout only: copy names and labels), what keeps it from going
    now, then the digest and the command that sends it."""
    print(f"{target.device}  {target.model} {target.protocol}: its write in {target.run_file.name} "
          f"({target.outcome}, {target.at})")
    print(f"To send back, its list before that write ("
          + plural("1 entry", "{n} entries", len(target.before)).format(n=len(target.before)) + "):")
    for entry in target.before:
        print(f"  {_entry_line(entry)}")
    for hold in holds:
        print(f"Held: {hold.line()}")
    if holds or entries is None:
        print("Nothing to send now.")
        return
    for note in _added_notes(target):
        print(note)
    downtime = lineapply.usual_downtime(target.protocol)
    down = f"about {downtime} s down" if downtime else "downtime not known"
    print(f"CUCM has it as that write left it (the run file's {target.left_kind} list). Sending its list back "
          f"({lineapply.list_counts(entries, target.before)}) restarts it ({down}), and the command waits until it is "
          f"registered again (at most {RIS_WAIT_SECONDS // 60} min). Digest {digest}")
    print(f"To send it: {COMMAND} directory-sync restore --from {target.run_file} --device {target.device} "
          f"--confirm {digest}")


async def cmd_line_services_restore(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Put one phone's list back from a run file (3.10): its list before that file's write,
    sent back as one updatePhone, and only while CUCM has the phone as that write left it (its
    after list; its sent list when a crash, or a read that failed, left none). A write CUCM did not
    take (a SOAP fault, a refusal, recorded and not sent) gives nothing to put back. Without
    --confirm: what it would send and its digest, nothing sent. With --confirm DIGEST: the same
    list from the run file, the digest checked before anything is read from CUCM, then the write
    with a phone's checks (Run.restore): the fresh reads under the lock, the after-check and the
    RisPort wait.

    It puts phones back only: a service that run added, updated or removed is left as it is, and
    it says which added service leaves the phone. It takes the file lock first, then refuses as
    apply does (the job started, a write of the job in flight, a paused service, saved settings
    not applied). Its write has its row in the write log (the job's 60-minute spacing counts it),
    and its own run file, which can be restored from in turn. Exit codes: 0 put back, checked and
    seen back (or not registered before: not waited for); 1 held (already as before, CUCM changed
    since that write, a copy CUCM may refuse...) or refused by a SOAP fault; 2 the run stopped, or
    it refused to start (a run file that cannot give that phone's list included, and a device left
    out on System > Phone Settings: Cisco PDM never writes it). A confirmed restore's row in the
    run history is submitted when the command started."""
    submitted = ctx.wall()  # when the command started: its run's Submit Date Time
    confirm = getattr(args, "confirm", None)
    if confirm is not None and not _DIGEST_RE.fullmatch(confirm):
        return _refused(f"--confirm {confirm!r}: a digest is 12 hex characters, as this command prints it")
    device = (getattr(args, "device", None) or "").strip().upper()
    given = getattr(args, "run_file", None) or ""
    if not device or not given:
        return _refused("--from FILE --device D: the run file, and the phone whose list it puts back")
    if lineapply.left_out(device, cfg.phones.line_services_excluded):
        return _refused(LEFT_OUT_REFUSAL.format(device=device))
    refusal = line_setup_refusal(ctx)
    if refusal is not None:
        return _refused(refusal)
    return await with_line_lock(ctx, lambda: _line_services_restore(cfg, ctx, given, device, confirm, submitted))


async def _line_services_restore(cfg: Config, ctx: Context, given: str, device: str, confirm: str | None,
                                 submitted: float) -> int:
    refusal = await writer_refusal(cfg, ctx)
    if refusal is not None:
        return _refused(refusal)
    path = restore_path(ctx, given)
    try:
        doc = await asyncio.to_thread(lineapply.read_run_file, path)
    except (OSError, ValueError) as exc:
        return _refused(f"the run file {path} cannot be read ({exc})")
    try:
        target = lineapply.restore_target(doc, device, path)
    except lineapply.RestoreError as exc:
        return _refused(f"{path.name}: {exc}")
    digest = lineapply.restore_digest(target)
    if confirm is not None and confirm != digest:
        # The digest it has now is not given: it approves a list you have seen, so it is shown only
        # with that list (without --confirm).
        return _refused(f"the list {target.device} gets back from {path.name} is not the one shown (digest {confirm}): "
                        "run it without --confirm to see it and its digest")
    try:
        column = lineapply.parameter_column(await ctx.axl.sql(lineapply.PARAMETER_COLUMNS_SQL))
    except (soap.CucmError, httpx.HTTPError) as exc:
        return _refused(f"cannot read CUCM ({exc})")
    if confirm is not None:
        return await _restore_run(cfg, ctx, target, column, digest, submitted)
    try:  # what the write would find now: read, as Run.restore reads it, and checked; nothing sent
        found = await lineapply.read_phone(ctx.axl, target.pkid, column)
        hold = lineapply.restore_device_hold(target, found, cfg.phones.device_prefixes,
                                             cfg.phones.line_services_excluded)
        entries, holds = None, (() if hold is None else (hold,))
        if hold is None:
            entries = await ctx.axl.get_phone_services(found.name)
            holds = lineapply.restore_holds(target, found, entries,
                                            await lineapply.services_of(ctx.axl, target.before))
    except (soap.CucmError, httpx.HTTPError) as exc:
        return _refused(f"cannot read CUCM ({exc})")
    print("Read only until --confirm: nothing sent.")
    print_restore(target, entries, holds, digest)
    return 0


async def _restore_run(cfg: Config, ctx: Context, target: lineapply.RestoreTarget, column: str, digest: str,
                       submitted: float) -> int:
    """The confirmed restore: the engine's Run.restore, made here so that what it did stays
    readable when something not foreseen escapes it (exit 2). `submitted`: when the command
    started (its row's Submit Date Time)."""
    actor = line_actor()
    run_file = RunFile(lineapply.runs_folder(ctx.store.path), actor=actor, digest=digest, devices=(target.device,),
                       restored_from=str(target.run_file))
    print(f"Digest {digest} confirmed: {target.device} gets its list before that write back from "
          f"{target.run_file.name} (one write: it restarts).")
    print(f"Run file (expected): {run_file.path}, once its write is recorded")
    run = Run(ctx.axl, asyncio.Lock(), on_write=LineWriteLog(ctx.store, actor, ctx.wall), report=print_result,
              actor=actor, sleep=True, clock=ctx.clock, ris=ctx.ris, pause=ctx.pause, run_file=run_file)
    started, launched = ctx.clock(), ctx.wall()
    failed: Exception | None = None
    try:
        report = await run.restore(target, column, cfg.phones.device_prefixes, cfg.phones.line_services_excluded)
    except Exception as exc:  # not foreseen: what it did is in run.results and the run file
        failed = exc
        LINE_LOG.error("line services: %s: the restore stopped on an error not foreseen (%s): see its run file", actor,
                       linejob.error_words(exc))
        print(f"The restore stopped on an error not foreseen: {type(exc).__name__}: {exc}")
        report = Report(tuple(run.results), tuple(run.held),
                        run.stopped or Stop(BUG, f"an error not foreseen ({linejob.error_words(exc)})"),
                        0, run_file.path if run_file.written else None, ctx.clock() - started)
    print(f"Restore: {report.line()}")
    if report.stopped is not None:
        print(f"Stopped: {report.stopped.reason}")
    for hold in report.held:
        print(f"Held: {hold.line()}")
    print(f"Run file: {report.run_file}" if report.run_file is not None else "No run file: nothing was written.")
    record_line_run(ctx, linejob.RESTORE, launched, report, actor, submitted=submitted)
    if any(r.outcome == DONE for r in report.results):
        for note in _added_notes(target):
            print(note)
        print("NOTE: the job's next pass, once it is started, and the next apply write the plan again, which may "
              "change this phone again: Start the job on System > Directory Sync Jobs only once the cause is "
              "fixed.")
    LINE_LOG.info("line services: %s: restore of %s from %s: %s", actor, target.device, target.run_file.name,
                  report.line())
    return 2 if failed is not None else report.exit_code


def line_stop(store: Store, user: str, now: float | None = None) -> tuple[bool, LineJob | None]:
    """The shell's Stop (3.14): Stopped by "command line (<user>)" in the database, logged when it
    changed. The job reads its state before each item and again before each POST, so a phone already
    written finishes and nothing more is sent. Gives whether it changed, and the state read after it
    (None: not read). The database's errors on the stop itself raise."""
    changed = store.stop_line_job(f"command line ({user})", now=now)
    if changed:
        LINE_LOG.info("line services: stopped from the command line by %s", user)
    try:
        return changed, store.line_job()
    except (StoreError, sqlite3.Error):
        return changed, None


async def cmd_line_services_stop(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Stop the directory sync job from the shell (3.14): no CUCM, no admin login, no file lock, so it
    works while the admin site cannot be used. It never starts it: Start is on the page. 0 once the
    job is stopped (or already was); 2 when the database could not be written."""
    try:
        changed, state = line_stop(ctx.store, os_user(), ctx.wall())
    except (StoreError, sqlite3.Error) as exc:
        print(f"error: the directory sync job could not be stopped: the database could not be written ({exc})",
              file=sys.stderr)
        return 2
    if state is None:
        print("Directory sync job: Stopped.")
    else:
        text, warning = line_job_text(state, ctx.wall())
        print(f"Directory sync job: {'' if changed else 'already '}{'WARNING: ' if warning else ''}{text}")
        if changed and state.running_since is not None:
            print("Its pass in progress sends nothing more: a phone already written finishes first (its RisPort wait: "
                  f"{RIS_WAIT_SECONDS // 60} minutes at most), then the pass ends.")
    print("Start it again on System > Directory Sync Jobs (there is no start command).")
    return 0


async def cmd_report(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    inv = await ctx.inventory()
    problems = inv.problems(cfg.cucm.device_ownership)
    for p in problems:
        print(p)
    print(f"\n{len(problems)} problem(s), {len(inv.devices)} phones checked")
    return 0


async def cmd_catalog(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """What generated sources can be built from: partitions with their DNs, LDAP
    directories with their users (read in full, as a source would)."""
    catalog = await load_catalog(ctx.axl, need_lines=True, need_users=True)
    dns = catalog.dn_counts()
    print(f"Partitions ({len(catalog.partitions)}; DNs per partition):")
    for name in catalog.partitions:
        if dns.get(name) or args.all:
            print(f"  {name:<40} {dns.get(name, 0):>5} DN(s)")
    if dns.get(None):
        print(f"  {'<None>':<40} {dns[None]:>5} DN(s)")
    hidden = sum(1 for name in catalog.partitions if not dns.get(name))
    if hidden and not args.all:
        print(f"  ({hidden} partition(s) without DNs not shown: --all)")
    nowhere = sum(1 for record in catalog.dns if not record.appearances)
    shared = sum(1 for record in catalog.dns if len(record.appearances) > 1)
    print(f"DNs: {len(catalog.dns)}, {shared} shared by several devices, {nowhere} on no device")
    users = catalog.user_counts()
    print(f"LDAP directories ({len(catalog.ldap_names)}; active users each):")
    for name in catalog.ldap_names:
        print(f"  {name:<40} {users.get(name, 0):>5} user(s)")
    print(f"  {'local users (not from LDAP)':<40} {users.get(None, 0):>5} user(s)")
    inactive = sum(1 for user in catalog.users if not user.active)
    print(f"Users: {len(catalog.users)} ({inactive} inactive), {len(catalog.primary)} with a Primary Extension")
    return 0


async def cmd_admins(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Who may use the config page, as Cisco PDM reads it from CUCM, and how each
    password will be checked. Read-only; no password is checked here."""
    web = cfg.web
    for title, key, names in (("Groups", "web.admin_groups", web.admin_groups),
                              ("Accounts", "web.admin_users", web.admin_users)):
        origin = ORIGIN_WORDS[cfg.origins.get(key, "default")]
        print(f"{title:<9} {', '.join(names) or 'none'}   ({key}, {origin}; {ACCESS_MENU})")
    if not web.admin_base_url:
        print(f"          The config page is off (web.admin_base_url is empty in {cfg.path}).")
    admins = await load_admins(ctx.axl, web.admin_groups, web.admin_users)
    roles: dict[str, tuple[str, ...]] | None = {}
    if len(admins):
        try:  # only hints: the list is shown without them if they cannot be read
            roles = await admin_roles(ctx.axl, admins, web.admin_groups, web.admin_users)
        except (soap.CucmError, httpx.HTTPError) as exc:
            roles = None
            print(f"          (roles could not be read, so no role hints: {exc})")
    print()
    if not len(admins):
        print(f"Nobody may use the config page: choose who may on {ACCESS_MENU}, or, when nobody can log in any more, "
              "with the setup wizard (a code from \"cisco-pdm setup-code\").")
    for admin in admins:
        via = [*admin.groups, *(["web.admin_users"] if admin.named else [])]
        name = f"  {admin.display_name}" if admin.kind == END and admin.display_name != admin.userid else ""
        print(f"{admin.userid}{name}")
        print(f"    {KIND_NAMES[admin.kind]}, password checked by {admin.check}, admin through: {', '.join(via)}")
        warning = None if roles is None else role_warning(admin, roles.get(admin.key, ()))
        if warning:
            print(f"    WARNING: {warning}")
        if not valid_userid(admin.userid):
            print(f"    WARNING: {UNCHECKABLE_ID}")
        if admin.key == cfg.cucm.api_user.casefold():
            print("    NOTE: also Cisco PDM's own CUCM account (cucm.api_user)")
    for note in admins.notes:
        print(f"WARNING: {note}")
    return 0


LOCKOUT_WARNINGS = {
    APPLICATION: (
        "This sends the password to CUCM once, as the login page will. A wrong password counts as a\n"
        "failed logon of the account in CUCM's credential policy (the Default Credential Policy locks\n"
        "an account after 5 failures within 30 minutes, for 30 minutes)."
    ),
    END: (
        "This sends the password to CUCM once, as the login page will. CUCM checks an LDAP user's\n"
        "password with the directory (AD or LDS): a wrong one counts toward that directory's lockout\n"
        "policy, which may lock after fewer failures. A local end user follows CUCM's credential policy."
    ),
}


UNCHECKABLE_ID = (
    'Cisco PDM cannot check this CUCM user ID ("/", ":", "\\" or control characters, or too long), '
    "so this account cannot log in to the config page"
)


def _password_checker(cfg: Config, kind: str):
    """The check the login page uses for this kind of account: AXL or UDS."""
    tls = soap.tls_context(cfg.cucm.ca_pem)
    if kind == APPLICATION:
        return AxlLogin(cfg.cucm.publisher, version=cfg.cucm.axl_version, verify=tls)
    return UdsClient(cfg.cucm.publisher, verify=tls)


async def cmd_admins_test(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Check one admin's password with CUCM, exactly as the login page will:
    only for an account in the admin list, with the check of its kind, once."""
    admins = await load_admins(ctx.axl, cfg.web.admin_groups, cfg.web.admin_users)
    admin = admins.get(args.userid)
    if admin is None:
        print(
            f"{args.userid}: not an admin (see \"cisco-pdm admins\"). The login page refuses it without asking CUCM,"
            " so no password is asked here either.",
            file=sys.stderr,
        )
        return 1
    if not valid_userid(admin.userid):
        print(f"{admin.userid}: {UNCHECKABLE_ID}. Nothing asked, nothing sent.", file=sys.stderr)
        return 1
    if not sys.stdin.isatty():
        raise ConfigError("run this command in a terminal: it asks for the password")
    print(f"{admin.userid}: {KIND_NAMES[admin.kind]}, password checked by {admin.check}.")
    try:  # a hint only, as in "cisco-pdm admins"
        roles = await admin_roles(ctx.axl, admins, cfg.web.admin_groups, cfg.web.admin_users)
        warning = role_warning(admin, roles.get(admin.key, ()))
    except (soap.CucmError, httpx.HTTPError):
        warning = None
    if warning:
        print(f"WARNING: {warning}")
    print(LOCKOUT_WARNINGS[admin.kind])
    if admin.key == cfg.cucm.api_user.casefold():
        print(
            f"{admin.userid} is also Cisco PDM's own CUCM account: if CUCM locks it, Cisco PDM pauses its CUCM\n"
            "reads and tries again every 35 minutes, and nobody can log in to the config page meanwhile."
        )
    try:
        password = getpass.getpass(f"Password of {admin.userid} (empty: cancel): ")
    except (EOFError, KeyboardInterrupt):
        password = ""
    if not password:
        print("\ncancelled: nothing sent")
        return 1
    checker = _password_checker(cfg, admin.kind)
    outcome, detail = INVALID, ""
    try:
        if not valid_password(password):
            pass  # not sent, for either kind
        elif admin.kind == APPLICATION:
            result = await checker.check(admin.userid, password)
            outcome = result.outcome
            detail = f", CUCM {result.cucm_version}" if result.accepted else ""
        else:
            try:
                user = await checker.authenticate(admin.userid, password)
            except UdsNoAccess:
                outcome = NO_ROLE
            else:
                outcome = REFUSED if user is None else ACCEPTED
                detail = f" ({user.display_name})" if user is not None else ""
    finally:
        del password
    messages = {
        ACCEPTED: f"accepted by CUCM{detail}: this account can log in to the config page",
        REFUSED: "refused by CUCM: wrong password, account locked, or password expired"
        + (" (or, if CUCM answers so, no AXL role)" if admin.kind == APPLICATION else ""),
        NO_ROLE: "the password is right, but CUCM refuses the check: the account lacks the role "
        + ("\"Standard AXL API Access\" (or another AXL role)" if admin.kind == APPLICATION
           else "\"Standard CCM End Users\""),
        INVALID: "not sent: this password cannot be a CUCM password (control characters or too long)",
    }
    print(messages[outcome])
    return 0 if outcome == ACCEPTED else 1


def _line_listed(services: PhoneServices, number: str, holder: str) -> str:
    """Does CUCM list this line directory's service on the device (`holder`: the phone, or the
    Extension Mobility profile logged in on it), as Cisco PDM read CUCM's subscriptions?"""
    if any(s.enabled and s.enterprise for s in services.line_services(number)):
        return "yes (Enterprise Subscription)"
    for sub in services.line_subscribers(number):
        service = services.service(sub.service)
        if service is not None and service.enabled and sub.device.upper() == holder.upper():
            return "yes (subscribed)"
    return "no" if services.line_services(number) or services.line_subscribers(number) else "no (not in CUCM)"


async def cmd_phone(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    inv = await ctx.inventory()
    mode = cfg.cucm.device_ownership
    device = inv.device(args.name)
    if device is None:
        print(f"{args.name}: no such phone in CUCM", file=sys.stderr)
        return 1
    rows = ctx.store.directories()
    counts = {r.number: r.contacts for r in rows}
    labels = ctx.store.labels()
    found = phone_lines(inv, device.name)
    holder = device.em_profile if device.em_user and device.em_profile else device.name
    shared = ctx.store.shared_directories()  # by name, as on the config page
    services, unread = None, None
    if shared:  # CUCM's subscriptions are read for the additional directories only
        try:
            services = await load_services(ctx.axl)
        except (soap.CucmError, httpx.HTTPError) as exc:
            unread = exc
    print(f"{device.name}  {device.model or ''}".rstrip())
    print(f"Users:        {', '.join(sorted(inv.users_of_device(device.key, mode))) or '-'}")
    print(f"Screen language: {screen_language_line(inv, cfg, device.name)}")
    if found.lines:
        print("Line directories (in button order; each its own CUCM IP Phone Service):")
        for number in found.lines:
            listed = "" if services is None else f"  listed by CUCM: {_line_listed(services, number, holder)}"
            print(f"  {number:<20} label {labels.get(number) or '-'!r:<24} {counts.get(number, 0)} contacts{listed}")
    else:
        print(f"Line directories: none ({found.reason})")
    if shared:
        if services is None:
            print(f"Additional directories (CUCM's subscriptions could not be read: {unread}):")
        else:
            check = "on" if cfg.phones.check_subscriptions else "off: any registered phone may open them"
            via = f" (through Extension Mobility profile {holder})" if holder != device.name else ""
            print(f"Additional directories this phone may open{via}, subscription check {check}:")
        for r in shared:
            if services is None:
                listed = "?"
            elif services.allows(r.number, holder):
                listed = "yes (Enterprise Subscription)" if services.everywhere(r.number) else "yes (subscribed)"
            else:
                listed = "no" if services.services(r.number) or services.subscribers(r.number) else "no (not in CUCM)"
            state = listed if cfg.phones.check_subscriptions else f"yes (check off; listed by CUCM: {listed})"
            print(f"  {r.number:<12} {r.label or '':<32} {r.contacts:>4} contacts  {state}")
    return 0


# ----- directory and source commands --------------------------------------


def _number_arg(cfg: Config, text: str) -> str:
    number = to_e164(text, cfg.general.default_region)
    if number is None:
        raise ConfigError(f"{text!r} is not a full phone number (use +E.164, e.g. +33199002627)")
    return number


def _directory_arg(cfg: Config, ctx: Context, text: str) -> str:
    """A number, or an existing additional directory's key ("k7m2q9x4tz3b")."""
    key = text.strip().lower()
    if is_shared(key):
        if key not in {r.number for r in ctx.store.shared_directories()}:
            raise ConfigError(f"there is no additional directory {key} (see: cisco-pdm additional list)")
        return key
    # Letters mean a key, never a number: the phone number library would read a
    # mistyped key as a vanity number (letters as keypad digits) and pick an
    # unrelated directory. What to_e164 itself accepts is set aside first.
    body = key.removeprefix("tel:").split(";", 1)[0].replace("(0)", "")
    if re.search("[a-z]", body):
        hint = " (additional directories have random keys now)" if OLD_SHARED_RE.fullmatch(key) else ""
        raise ConfigError(f"{text.strip()!r} is not an additional directory's key{hint}: see cisco-pdm additional list")
    return _number_arg(cfg, text)


def _kind(key: str) -> str:
    """What a directory is, for directory list: a line's or additional."""
    return "additional" if is_shared(key) else "line"


def _name(key: str) -> str:
    return key


def _operator() -> str:
    """Who ran the command, as sources show it ("Modified By")."""
    return f"{os.environ.get('SUDO_USER') or os.environ.get('USER') or '?'} (command line)"


async def cmd_directory_list(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    rows = ctx.store.directories()
    if not rows:
        print("no directories yet")
    for r in rows:
        print(f"{_name(r.number):<20} {_kind(r.number):<10} {r.label or '-':<24} {r.sources} source(s), "
              f"{r.contacts} contacts")
    return 0


async def cmd_directory_label(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    number = _directory_arg(cfg, ctx, args.number)  # an additional directory needs a name: set_label refuses none
    ctx.store.set_label(number, (args.label or "").strip() or None)
    label = ctx.store.labels().get(number)  # as saved: without control characters (Store.set_label)
    print(f"{number}: label {'set to ' + repr(label) if label else 'removed'}")
    return 0


def _read_csv_file(name: str) -> bytes:
    """Read at most MAX_BYTES + 1 bytes from a file, or from standard input for "-"."""
    if name == "-":
        return sys.stdin.buffer.read(MAX_CSV_BYTES + 1)
    path = Path(name)
    try:
        with path.open("rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise ConfigError(f"{path} is not a regular file")
            return fh.read(MAX_CSV_BYTES + 1)
    except PermissionError:
        raise ConfigError(
            f"cannot read {path}: permission denied (as the cisco-pdm user, pass the file on standard input: "
            "cisco-pdm csv import NUMBER - < FILE)"
        ) from None
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from None


async def cmd_csv_import(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    number = _directory_arg(cfg, ctx, args.number)
    if args.file == "-" and not args.name and args.replace is None:
        raise ConfigError("give the source a name with --name when reading standard input")
    data = _read_csv_file(args.file)
    result = parse_csv(data, cfg.general.default_region, cfg.phones.outside_prefix)
    message = skipped_note(result.skipped)  # the source's “Note”
    # The source page shows the last file imported: its real name, none for standard input.
    file_name = None if args.file == "-" else Path(args.file).name
    if args.replace is not None:
        source = ctx.store.source(args.replace)
        if source is None or source.kind != "csv" or source.number != number:
            raise ConfigError(f"source {args.replace} is not a CSV source of {_name(number)}")
        source_id = source.id
        before = ctx.store.source_numbers(source_id)
        settings = {k: v for k, v in source.settings.items() if k != "file"}
        if file_name:
            settings["file"] = file_name
        stored = ctx.store.replace_contacts(
            source_id, result.contacts, message=message, by=_operator(), settings=settings
        )
    else:
        before = set()
        label = args.name or Path(args.file).name
        source_id = ctx.store.add_source(
            number,
            "csv",
            label,
            owner=_operator(),
            settings={"file": file_name} if file_name else {},
            contacts=result.contacts,
            message=message,
        )
        stored = len(result.contacts)
    if is_shared(number):  # many phones may dial it: keep a trace, as the config page does
        after = {c.number for c in result.contacts}
        added, removed = sorted(after - before), sorted(before - after)
        log.warning(
            "%s changed additional directory %s: %d number(s) added %s, %d removed %s",
            _operator(), number, len(added), added[:20], len(removed), removed[:20],
        )
    print(f"{_name(number)}: source {source_id}, {stored} contacts imported, {result.skipped} line(s) skipped")
    for warning in result.warnings:
        print(f"  {warning}")
    premium = sorted({c.number for c in result.contacts if c.e164 and premium_rate(c.number)})
    if premium:
        print(f"warning: {len(premium)} premium-rate number(s): {', '.join(premium[:10])}")
    return 0


async def cmd_source_list(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    number = _directory_arg(cfg, ctx, args.number) if args.number else None
    rows = ctx.store.sources(number)
    if not rows:
        print("no sources")
    for s in rows:
        print(
            f"{s.id:>4}  {_name(s.number):<20} {s.kind:<9} {s.label!r:<28} {s.contacts:>5} contacts  "
            f"{s.status}{' - ' + s.message if s.message else ''}"
        )
    return 0


MANUAL_ERRORS = {
    "empty": "no entry: one per line, Name;Number[;type]",
    "lines": f"more than {manual.MAX_LINES} lines",
    "chars": f"more than {manual.MAX_CHARS} characters",
}
MANUAL_PROBLEMS = {
    "fields": "not Name;Number or Name;Number;type",
    "name": "no name",
    "number": "not a phone number",
    "kind": "unknown type (mobile, home or work)",
}


async def cmd_source_add_manual(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """A “Manual Entries” source from a text file: added, or replacing the text of --replace."""
    number = _directory_arg(cfg, ctx, args.number)
    data = _read_csv_file(args.file)
    if len(data) > 4 * manual.MAX_CHARS:
        raise ConfigError(MANUAL_ERRORS["chars"])
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ConfigError(f"{args.file}: not UTF-8 text") from None
    try:
        result = manual.parse_manual(text, cfg.general.default_region, cfg.phones.outside_prefix)
    except manual.ManualError as exc:
        raise ConfigError(f"{args.file}: {MANUAL_ERRORS[exc.code]}") from None
    if result.problem_count:
        offset = manual.leading_lines(text)  # numbers in the file, not in the text as stored
        print(f"{result.problem_count} line(s) to correct, nothing saved:", file=sys.stderr)
        for p in result.problems:
            print(f"  line {p.line + offset}: {p.value!r}: {MANUAL_PROBLEMS[p.code]}", file=sys.stderr)
        return 1
    if args.replace is not None:
        source = ctx.store.source(args.replace)
        if source is None or source.kind != "manual" or source.number != number:
            raise ConfigError(f"source {args.replace} is not a “Manual Entries” source of {_name(number)}")
        rev = source.settings.get("rev", 0)
        before = ctx.store.source_numbers(source.id)
        ctx.store.update_source(
            source.id, settings=manual.settings_for(text), contacts=result.contacts,
            revision=rev if isinstance(rev, int) else 0, label=args.name or None, by=_operator(),
        )
        source_id = source.id
    else:
        before = set()
        source_id = ctx.store.add_source(
            number, "manual", args.name or "Manual Entries", owner=_operator(),
            settings=manual.settings_for(text), contacts=result.contacts,
        )
    if is_shared(number):  # many phones may dial it: keep a trace, as the config page does
        after = {c.number for c in result.contacts}
        added, removed = sorted(after - before), sorted(before - after)
        log.warning(
            "%s changed additional directory %s: %d number(s) added %s, %d removed %s",
            _operator(), number, len(added), added[:20], len(removed), removed[:20],
        )
    print(f"{_name(number)}: source {source_id}, {len(result.contacts)} entries")
    premium = sorted({c.number for c in result.contacts if c.e164 and premium_rate(c.number)})
    if premium:
        print(f"warning: {len(premium)} premium-rate number(s): {', '.join(premium[:10])}")
    return 0


async def cmd_source_show(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    source = ctx.store.source(args.id)
    if source is None:
        print(f"no source {args.id}", file=sys.stderr)
        return 1
    print(f"Source {source.id}: {source.label!r} ({source.kind}) of {_name(source.number)}")
    print(f"  {source.contacts} entries, changed by {source.owner or '-'}, {source.synced_at or source.created_at}")
    if source.message:
        print(f"  {source.message}")
    if source.kind == "csv" and source.settings.get("file"):
        print(f"  last file imported: {source.settings['file']}")
    if source.kind == "manual":
        text = manual.text_of(source.settings)
        if text is None:
            print("  its text was saved by another version of Cisco PDM and cannot be read here")
        else:
            print("  text:")
            for line in text.split("\n"):  # control characters shown as escapes, never sent to the terminal
                print("    " + "".join(c if c == "\t" or c.isprintable() else repr(c)[1:-1] for c in line))
    if source.kind == STALWART_KIND:
        _print_book(ctx.store, source)
    return 0


def _print_book(store: Store, source: SourceRow) -> None:
    """source show: the book a “Stalwart Address Book” source reads (its entries are not shown:
    they are someone's own contacts; "cisco-pdm stalwart show" reads them on purpose)."""
    ref = book_ref(source.settings)
    if ref is None:
        print("  its book was saved by another version of Cisco PDM and cannot be read here")
        return
    configured = store.stalwart_server(ref.server) is not None
    print(f"  Stalwart server {ref.server}"
          + ("" if configured else f" (not on {STALWART_PAGE} now: nothing reads it)")
          + f", account {ref.account}, book {ref.book}" + (f", owner {ref.owner}" if ref.owner else ""))
    print(f"  what it gives now: cisco-pdm stalwart show {ref.server} {ref.account} {ref.book}")


def _lines_state(cfg: Config, ctx: Context):
    """The service's way of computing a generated source, for the command line."""
    from ciscopdm.server import State

    return State(cfg, store=ctx.store, axl=ctx.axl)


def _fixes_arg(name: str | None) -> str:
    """The text of a --fixes file ("" without one)."""
    try:
        return _read_csv_file(name).decode("utf-8-sig") if name else ""
    except UnicodeDecodeError:
        raise ConfigError(f"{name}: not UTF-8 text") from None


def _add_generated(cfg: Config, ctx: Context, number: str, kind: str, name: str, settings, catalog) -> int:
    """Store a generated source and compute it now, as the service would."""
    for problem in settings.fix_problems:
        print(f"  fixes line {problem.line}: {problem.text}", file=sys.stderr)
    if settings.fix_problems:
        return 1
    source_id = ctx.store.add_source(number, kind, name, owner=_operator(), settings=settings.to_json())
    if getattr(settings, "personal", ()):
        log.warning("%s switched on personal numbers (%s) in source %d of %s: readable on every phone that opens this "
                    "directory", _operator(), ", ".join(settings.personal), source_id, number)
        print(f"warning: personal numbers ({', '.join(settings.personal)}) are readable on every phone that can open "
              "this directory", file=sys.stderr)
    source = ctx.store.source(source_id)
    _lines_state(cfg, ctx).sync_source(source, catalog)
    source = ctx.store.source(source_id)
    print(f"{_name(number)}: source {source_id}, {source.contacts} entries ({source.status})"
          + (f": {source.message}" if source.message else ""))
    return 0


async def cmd_source_add_users(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    from ciscopdm.sources import generated, naming

    number = _directory_arg(cfg, ctx, args.number)
    fixes = _fixes_arg(args.fixes)
    ldap = args.ldap or []
    try:
        settings = generated.users_settings(
            generated.ALL_LDAP if generated.ALL_LDAP in ldap else ldap, local=args.local,
            numbers=args.number_kind or ["telephone"],
            line_partitions=[None if p == "<None>" else p for p in args.line_partition or []],
            line_dial=args.line_dial, names=args.template or None, fixes=fixes,
        )
    except (generated.SettingsError, naming.NamingError) as exc:
        raise ConfigError(str(exc)) from None
    catalog = await load_catalog(ctx.axl, need_lines=True, need_users=True)
    if settings.ldap is not None and "ldap" not in catalog.refused:
        missing = [n for n in settings.ldap if n not in catalog.ldap_names]
        if missing:
            raise ConfigError(f"no such LDAP directory in CUCM: {', '.join(missing)} (see \"cisco-pdm catalog\")")
    if "lines" in settings.numbers and "partitions" not in catalog.refused:
        missing = [p for p in settings.line_partitions if p is not None and p not in catalog.partitions]
        if missing:
            raise ConfigError(f"no such partition in CUCM: {', '.join(missing)} (see \"cisco-pdm catalog\")")
    return _add_generated(cfg, ctx, number, "cucm_users", args.name or "CUCM Users", settings, catalog)


async def cmd_source_add_lines(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    from ciscopdm.sources import generated, naming

    number = _directory_arg(cfg, ctx, args.number)
    fixes = _fixes_arg(args.fixes)
    try:
        settings = generated.lines_settings(
            [None if p == "<None>" else p for p in args.partition], unassigned=args.unassigned, dial=args.dial,
            names=args.template or None, fixes=fixes,
        )
    except (generated.SettingsError, naming.NamingError) as exc:
        raise ConfigError(str(exc)) from None
    catalog = await load_catalog(ctx.axl, need_lines=True, need_users=False)
    missing = [p for p in settings.partitions if p is not None and p not in catalog.partitions]
    if missing and "partitions" not in catalog.refused:
        raise ConfigError(f"no such partition in CUCM: {', '.join(missing)} (see \"cisco-pdm catalog\")")
    return _add_generated(cfg, ctx, number, "cucm_lines", args.name or "CUCM Lines", settings, catalog)


async def cmd_source_preview(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    from ciscopdm.numbers import dial_string
    from ciscopdm.sources import generated

    source = ctx.store.source(args.id)
    if source is not None and source.kind == STALWART_KIND:
        ref = book_ref(source.settings)
        show = f"cisco-pdm stalwart show {ref.server} {ref.account} {ref.book}" if ref else "cisco-pdm stalwart show"
        raise ConfigError(f"source {args.id} is not generated from CUCM: a “Stalwart Address Book” source; what its "
                          f"book gives now: {show}")
    if source is None or source.kind not in GENERATED_KINDS:
        raise ConfigError(f"source {args.id} is not generated from CUCM")
    catalog = await load_catalog(ctx.axl, need_lines=True, need_users=source.kind == "cucm_users")
    phones = cfg.phones
    try:
        built = generated.build_source(source.kind, source.settings, catalog, cfg.general.default_region,
                                       dial_format=phones.dial_format, outside_prefix=phones.outside_prefix)
    except generated.SettingsError as exc:
        raise ConfigError(str(exc)) from None
    if built.contacts is None:
        print(f"source {source.id}: no entries now: {built.error}")
        return 1
    if not built.contacts and source.contacts:
        print(f"source {source.id}: gives no entries now: its {source.contacts} stored entries are kept (delete the "
              "source to empty it)")
    counts = ", ".join(f"{k} {v}" for k, v in sorted(built.counts.items()))
    print(f"source {source.id} ({source.label!r}): {counts}")
    for note in built.notes:
        print(f"  note: {note}")
    marks = {"dn": "  [named by its DN]", "userid": "  [named by its user ID]", "fix": "  [named by a correction]"}
    for row in built.rows[: args.limit]:
        contact = row.contact
        dialed = dial_string(contact.number, contact.e164, phones.dial_format, phones.outside_prefix,
                              cfg.general.default_region)
        if isinstance(row, generated.UserRow):
            where = f"{row.userid} ({row.ldap or 'local'}): {row.origin}"
        else:
            where = f"{row.dn} / {row.partition or '<None>'}  {row.device or '(no device)'}"
        print(f"  {contact.name:<34} {dialed:<16} {where}" + marks.get(row.named_by, ""))
    if len(built.rows) > args.limit:
        print(f"  ... {len(built.rows) - args.limit} more (--limit)")
    return 0


async def cmd_source_refresh(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Compute the sources generated from CUCM, then read the “Stalwart Address Book” sources,
    now. CUCM's errors end the command as before, once the Stalwart books are read."""
    try:
        await _refresh_generated(cfg, ctx)
    except (soap.CucmError, SecretError, httpx.HTTPError, httpx.InvalidURL) as exc:
        cucm_error = exc
    else:
        cucm_error = None
    status = await _refresh_stalwart(cfg, ctx)
    if cucm_error is not None:
        raise cucm_error  # main says it, as before
    return status


async def _refresh_generated(cfg: Config, ctx: Context) -> None:
    """source refresh: every source generated from CUCM, as the service's "sources" job."""
    kinds = ctx.store.source_kinds()
    if not kinds & set(GENERATED_KINDS):
        print("no source generated from CUCM")
        return
    catalog = await load_catalog(ctx.axl, need_lines=True, need_users="cucm_users" in kinds)
    state = _lines_state(cfg, ctx)
    for source in ctx.store.generated_sources():
        changed = state.sync_source(source, catalog)
        after = ctx.store.source(source.id)
        if after is None:
            continue
        print(f"source {source.id} ({source.label!r}) of {_name(source.number)}: {after.contacts} entries, "
              f"{'changed' if changed else 'unchanged'} ({after.status})"
              + (f": {after.message}" if after.message else ""))


async def _refresh_stalwart(cfg: Config, ctx: Context) -> int:
    """source refresh: the “Stalwart Address Book” sources, as the service's "stalwart <name>"
    jobs, server by server. 1 when a server could not be read (its sources keep their
    entries). Counts only: these books are someone's own contacts."""
    configured = configured_stalwart(ctx.store)  # as set on the config page now
    names = {s.name for s in configured}
    mark_unconfigured(ctx.store, names)  # no job reads them: they say so
    for source in ctx.store.stalwart_sources():
        ref = book_ref(source.settings)
        if ref is None or ref.server not in names:
            _print_stalwart_source(ctx.store.source(source.id))
    servers = [s for s in configured if ctx.store.stalwart_sources(s.name)]
    if not servers:
        if configured:
            print("no “Stalwart Address Book” source")
        return 0
    try:  # as root, before any source is touched: files root would leave could stop the service
        stalwart_pause_file(cfg)
    except ConfigError as exc:
        print(f"Stalwart: ERROR {exc}", file=sys.stderr)
        return 1
    sync = stalwart_sync(cfg, ctx.store, servers)
    status = 0
    try:
        for server in servers:
            try:
                await sync.refresh(server.name)
            except STALWART_PROBLEMS as exc:
                refused = isinstance(exc, StalwartAuthError)
                print(f"Stalwart {server.name}: ERROR {stalwart_problem(str(exc), refused)}", file=sys.stderr)
                status = 1
            else:
                print(f"Stalwart {server.name}: OK, the books shared with Cisco PDM read")
            for source in ctx.store.stalwart_sources(server.name):
                if book_ref(source.settings) is not None:  # the others are said above
                    _print_stalwart_source(source)
    finally:
        await sync.aclose()
    return status


def _print_stalwart_source(source: SourceRow | None) -> None:
    if source is not None:
        print(f"source {source.id} ({source.label!r}) of {_name(source.number)}: {source.contacts} entries "
              f"({source.status})" + (f": {source.message}" if source.message else ""))


async def cmd_source_add_stalwart(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """A “Stalwart Address Book” source: a book shared with Cisco PDM read-only, checked and read
    now (then by the service's job). Nothing is added when the book cannot be read."""
    number = _directory_arg(cfg, ctx, args.number)
    server = stalwart_servers(ctx.store, args.server)[0]
    stalwart_password(ctx.store, server)  # none set: said now, before Stalwart is asked
    for source in ctx.store.sources(number):
        ref = book_ref(source.settings) if source.kind == STALWART_KIND else None
        if ref is not None and (ref.server, ref.account, ref.book) == (server.name, args.account, args.book):
            raise ConfigError(f"source {source.id} of {_name(number)} already reads this book")
    sync = stalwart_sync(cfg, ctx.store, [server])
    try:
        book = await _readable_book(sync, server.name, args.account, args.book)
        source_id = ctx.store.add_source(
            number, STALWART_KIND, args.name or book.name, owner=_operator(),
            settings=book_settings(server.name, book.account_id, book.book_id, book.owner),
        )
        log.warning("%s added the Stalwart book %s %s of %s (source %d) to %s: readable on every phone that "
                    "opens this directory", _operator(), book.account_id, book.book_id, book.owner, source_id,
                    number)
        who = ("an additional directory: subscribe only its owner's phones to its service in CUCM" if is_shared(number)
               else f"every phone with the line {number}")
        print("warning: someone's own address book: its entries are readable on every phone that can open this "
              f"directory ({who})", file=sys.stderr)
        try:
            await sync.fill(source_id)
        except STALWART_PROBLEMS as exc:
            problem = stalwart_problem(str(exc), isinstance(exc, StalwartAuthError))
        else:
            problem = None
    finally:
        await sync.aclose()
    source = ctx.store.source(source_id)
    if source is None:
        print(f"source {source_id} was removed meanwhile", file=sys.stderr)
        return 1
    print(f"{_name(number)}: source {source_id} ({source.label!r}, book {book.book_id} of {book.owner}), "
          f"{source.contacts} entries ({source.status})"
          + (f": {source.message}" if source.message else ""))
    if problem:
        print(f"not read now: {problem} (the service reads it every {_interval(server.refresh_seconds)})",
              file=sys.stderr)
    return 0


async def _readable_book(sync: StalwartSync, server: str, account: str, book: str):
    """The book (a SharedBook) shared with Cisco PDM read-only, read now; ConfigError (or
    StalwartError when the server cannot be read) saying why it cannot be used."""
    found = await sync.discover(server)
    state = sync.servers[server]
    if found is None or state.error is not None:  # discover() logs the reason too
        raise StalwartError(f"{server}: the books shared with Cisco PDM could not be read "
                            f"({stalwart_problem(state.error or '?', state.paused)}): nothing added")
    shared = next((b for b in found.books if (b.account_id, b.book_id) == (account, book)), None)
    if shared is None:
        raise ConfigError(_book_problem(found, account, book) + ": nothing added")
    return shared


def _book_problem(found: Discovery, account: str, book: str) -> str:
    """Why a book is not among the books shared with Cisco PDM read-only: its owner's
    books are not known now, more rights than reading, not readable, or not shared."""
    where = f"{found.server}: book {book} of account {account}"
    if account in found.unknown:
        return f"{where}: its owner's books could not be listed now ({found.unknown[account]}); try again later"
    refused = next((r for r in found.refused if r.account_id == account and r.book_id in (book, None)), None)
    if refused is not None:
        what = "is shared with more than read rights" if refused.kind == "rights" else "cannot be read by Cisco PDM"
        return f"{where} ({refused.owner}) {what}: {refused.reason}"
    return f"{where} is not shared with Cisco PDM (see: cisco-pdm stalwart books --server {found.server})"


async def cmd_source_move(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    source = ctx.store.source(args.id)
    if source is None:
        print(f"no source {args.id}", file=sys.stderr)
        return 1
    moved = ctx.store.move_source(source.id, args.direction == "up")
    if moved is None:
        print(f"no source {args.id}", file=sys.stderr)
        return 1
    if not moved:
        print(f"source {source.id} is already {'first' if args.direction == 'up' else 'last'}")
        return 0
    order = [s.id for s in ctx.store.sources(source.number)]
    print(f"{_name(source.number)}: sources now in this order: {', '.join(str(i) for i in order)}")
    return 0


async def cmd_directory_sort(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    number = _directory_arg(cfg, ctx, args.number)
    ctx.store.set_sort(number, args.sort)
    print(f"{_name(number)}: entries sorted by {args.sort}")
    return 0


async def cmd_source_remove(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    if not ctx.store.remove_source(args.id):
        print(f"no source {args.id}", file=sys.stderr)
        return 1
    print(f"source {args.id} removed")
    return 0


# ----- additional directories -----------------------------------------------


async def cmd_shared_list(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    rows = ctx.store.shared_directories()
    if not rows:
        print("no additional directories yet")
    for r in rows:
        print(f"{r.number:<6} {r.label or '-':<34} {r.sources} source(s), {r.contacts} contacts")
    return 0


async def cmd_shared_add(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    key = ctx.store.add_shared(args.label)
    log.info("additional directory %s %r created from the command line", key, args.label)
    print(f"{key}: additional directory {args.label.strip()!r} created; publish it in CUCM: cisco-pdm additional url {key}")
    return 0


async def cmd_shared_label(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    key = _directory_arg(cfg, ctx, args.key)
    if not is_shared(key):
        raise ConfigError(f"{args.key!r} is not an additional directory (for a number: cisco-pdm directory label)")
    ctx.store.set_label(key, args.label)
    print(f"{key}: now named {args.label.strip()!r}")
    return 0


def shared_service_url(cfg: Config, key: str) -> str:
    """The Service URL of an additional directory's CUCM IP Phone Service."""
    return service_url(cfg.web.phone_base_url, key)


async def cmd_shared_url(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    key = _directory_arg(cfg, ctx, args.key)
    if not is_shared(key):
        raise ConfigError(f"{args.key}: not an additional directory's key (see \"cisco-pdm additional list\")")
    if not cfg.web.phone_base_url:
        raise ConfigError(f"web.phone_base_url is not set: phones cannot reach Cisco PDM; set it on "
                          f"{set_on_page('web.phone_base_url')}")
    label = ctx.store.labels().get(key) or key
    print(shared_service_url(cfg, key))
    print(f"""
To list “{label}” on phones: “Publish to CUCM” on its page of the config page creates its
service; or by hand, in Cisco Unified CM Administration:
  1. Device > Device Settings > Phone Services > Add New.
  2. Service Name: {label!r} (what the phones list); ASCII Service Name: the same without accents.
  3. Service URL: the URL above. Secure-Service URL: empty. Service Category: XML Service.
     Service Type: Directories. Enable: checked.
  4. Enterprise Subscription: check it for every phone (it can only be chosen when the service is
     created), or leave it unchecked and subscribe phones one by one (Device > Phone > Subscribe/
     Unsubscribe Services) or with Bulk Administration; for Extension Mobility, subscribe the device
     profiles.
  5. Save, then Apply Config (or reset) the phones.""")
    return 0


async def cmd_shared_remove(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    key = _directory_arg(cfg, ctx, args.key)
    if not is_shared(key):
        raise ConfigError(f"{args.key!r} is not an additional directory")
    row = next((r for r in ctx.store.shared_directories() if r.number == key), None)
    if row is None:
        raise ConfigError(f"there is no additional directory {key}")
    if not args.yes:
        if not sys.stdin.isatty():
            raise ConfigError("add --yes to remove an additional directory without a question")
        try:
            answer = input(f"Remove {key} {row.label!r} and its {row.contacts} contacts? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("\nnothing removed")
            return 1
    if not ctx.store.remove_shared(key):
        raise ConfigError(f"there is no additional directory {key}")
    log.info("additional directory %s %r removed from the command line", key, row.label)
    print(f"{key}: removed")
    return 0


# ----- output helpers ------------------------------------------------------


def _print_device(
    device: Device, inv: Inventory, reg: Registration | None, mode: str, *, ris_error: str | None = None
) -> None:
    print(f"{device.name}  {device.model or ''}  {device.description}".rstrip())
    print(f"Owner User ID:    {device.owner or '-'}")
    controlled = sorted(u for u, keys in inv.controlled.items() if device.key in keys)
    print(f"Controlled by:    {', '.join(controlled) or '-'}")
    if device.em_user:
        print(f"Logged in (EM):   {device.em_user} with profile {device.em_profile or '?'}")
    print(f"Belongs to:       {', '.join(sorted(inv.users_of_device(device.key, mode))) or '-'}  (mode: {mode})")
    print("Lines:" + ("  (from the Extension Mobility profile)" if device.em_user else ""))
    if not device.lines:
        print("  none")
    for line in device.lines:
        number = line.e164 or "no +E.164 number"
        print(f"  {line.index:>2}  {_dn(line):<28} mask {line.mask or '-':<16} -> {number}")
    if ris_error:
        print(f"Registration:     RisPort70 could not tell ({ris_error})")
    elif reg is None:
        print("Registration:     unknown to RisPort70")
    else:
        since = datetime.fromtimestamp(reg.timestamp).strftime("%Y-%m-%d %H:%M") if reg.timestamp else "?"
        ips = ", ".join(reg.ips) or "no IP"
        print(f"Registration:     {reg.status} from {ips} on {reg.node or '?'} (last change {since})")


def _dn(line: Line) -> str:
    return f"{line.dn} / {line.partition or '<None>'}"


# ----- serve ----------------------------------------------------------------


def serve(cfg: Config) -> int:
    import uvicorn

    from ciscopdm.server import RESTART_EXIT, State, create_app

    for note in cfg.notes:
        log.warning("%s", note)
    store = Store(cfg.database.path)
    # Setup mode: CUCM's address, account or password, or Cisco PDM's address for phones, is set
    # nowhere (setup_needs). No CUCM job runs; the config page's setup wizard (opened with
    # "cisco-pdm setup-code") sets them.
    needs = setup_needs(cfg, store)
    setup_mode = bool(needs)
    if setup_mode:
        axl = ris = None
        log.warning("setup mode: CUCM is not set up yet (%s set nowhere). Open %s with a code from "
                    "\"cisco-pdm setup-code\" (run as the cisco-pdm user)", ", ".join(needs),
                    setup_url(cfg) or "the config page")
    else:
        axl, ris = cucm_clients(cfg, store)
    if setup_mode and not cfg.web.admin_base_url:
        raise ConfigError(f"setup mode needs the config page: set web.admin_base_url in {cfg.path} (deploy/install.sh "
                          "writes it)")
    # The servers come from the database (the "stalwart servers" job); the "stalwart <name>" jobs
    # build their clients on first use: a missing app password is that job's error, not the service's.
    state = State(cfg, store=store, axl=axl, ris=ris, setup_mode=setup_mode,
                  stalwart_client=lambda server: stalwart_client(cfg, server, store))
    admin = None
    if cfg.web.admin_base_url:
        from ciscopdm.web.views import AdminViews

        if setup_mode:  # nobody can log in yet: the setup wizard only
            admin = AdminViews(state, None, None)
        else:
            tls = soap.tls_context(cfg.cucm.ca_pem)
            admin = AdminViews(
                state,
                UdsClient(cfg.cucm.publisher, verify=tls),
                AxlLogin(cfg.cucm.publisher, version=cfg.cucm.axl_version, verify=tls),
            )
        log.info("config page enabled at %s", cfg.web.admin_base_url)
    where = (
        {"uds": cfg.web.listen_socket}
        if cfg.web.listen_socket
        else {"host": cfg.web.listen_host, "port": cfg.web.listen_port}
    )
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(state, admin=admin),
            **where,
            proxy_headers=False,  # the client IP is taken from X-Forwarded-For by Cisco PDM itself
            server_header=False,
            timeout_keep_alive=75,
            access_log=False,  # Apache logs requests; Cisco PDM logs refusals and errors
            log_config=None,
        )
    )
    def restart() -> None:  # the config page saved settings: stop, and let systemd start Cisco PDM again
        server.should_exit = True

    state.on_restart = restart
    server.run()
    return RESTART_EXIT if state.restart_requested else 0


# ----- argument parsing -----------------------------------------------------

SERVER_HELP = 'a Stalwart server\'s name, as set on the config page (see "cisco-pdm stalwart servers")'
COMMAND = "cisco-pdm"


class _HelpFormatter(argparse.HelpFormatter):
    """argparse's own, except that wrapping a help text never cuts "cisco-pdm" (the command,
    its user, its paths) at its hyphen: it is wrapped as one word, with a non-breaking hyphen."""

    HELD = COMMAND.replace("-", "‑")

    def _split_lines(self, text: str, width: int) -> list[str]:
        lines = super()._split_lines(text.replace(COMMAND, self.HELD), width)
        return [line.replace(self.HELD, COMMAND) for line in lines]

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        return super()._fill_text(text.replace(COMMAND, self.HELD), width, indent).replace(self.HELD, COMMAND)


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser with _HelpFormatter; add_subparsers makes the subcommands' parsers
    of this class too."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", _HelpFormatter)
        super().__init__(*args, **kwargs)


def _line_scope_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--number", action="append", metavar="NUMBER",
                   help="only this number's changes, its service's and its phones' (repeat)")
    p.add_argument("--device", action="append", metavar="DEVICE",
                   help="only this phone's changes, with the service adds they need (repeat)")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="cisco-pdm", description="Cisco PDM")
    parser.add_argument("-c", "--config", help="the bootstrap file (default: $CISCO_PDM_CONFIG or /etc/cisco-pdm/config.toml)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show progress messages")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "setup-code", help="print a one-time code that opens the config page's setup wizard (as the cisco-pdm user)",
        description="A one-time code for the config page's setup wizard (<web.admin_base_url>/setup), printed once and "
                    "kept only as a digest; the previous code stops working. It also opens the wizard on a service "
                    "that is set up: the way back in when nobody can log in any more.",
    )
    p.add_argument("--minutes", type=int, default=60, help="how long it works (default: 60)")
    p.add_argument("--if-needed", action="store_true",
                   help="only while CUCM is not set up yet (setup mode): the installer uses it")
    p.set_defaults(func=cmd_setup_code)
    sub.add_parser(
        "settings", help="every setting the config page sets: its value and where it comes from (never a password)"
    ).set_defaults(func=cmd_settings)
    sub.add_parser("check", help="test CUCM and the database").set_defaults(func=cmd_check)
    p = sub.add_parser("device", help="show a phone: users, lines, numbers, registration")
    p.add_argument("name")
    p.set_defaults(func=cmd_device)
    p = sub.add_parser("user", help="show a user's phones and numbers")
    p.add_argument("userid")
    p.set_defaults(func=cmd_user)
    p = sub.add_parser("number", help="show the phone lines that carry a number")
    p.add_argument("number")
    p.set_defaults(func=cmd_number)
    sub.add_parser("report", help="list inventory problems").set_defaults(func=cmd_report)
    p = sub.add_parser("phone", help="show the directories a phone would get, and its screens' language")
    p.add_argument("name")
    p.set_defaults(func=cmd_phone)
    p = sub.add_parser("catalog", help="what generated sources can use: partitions, LDAP directories, DNs, users")
    p.add_argument("--all", action="store_true", help="also list the partitions without DNs")
    p.set_defaults(func=cmd_catalog)
    a = sub.add_parser("admins", help="who may use the config page (read from CUCM)")
    a.set_defaults(func=cmd_admins)
    p = a.add_subparsers(dest="action").add_parser(
        "test", help="check one admin's password with CUCM, as the login page will (asks for it)"
    )
    p.add_argument("userid")
    p.set_defaults(func=cmd_admins_test)

    ls = sub.add_parser("directory-sync", help="the line directories' CUCM IP Phone Services").add_subparsers(
        dest="action", required=True
    )
    p = ls.add_parser("plan", help="what Cisco PDM would write in CUCM so that each phone lists its lines' directories "
                                   "(writes nothing), what apply would write now with its digest, and the job's state")
    _line_scope_args(p)
    p.add_argument("--all", action="store_true", help="every number and device, not the first ones")
    p.set_defaults(func=cmd_line_services_plan)
    p = ls.add_parser(
        "apply", help="write the plan's changes to CUCM, with the job stopped: without --confirm, show them and their "
                      "digest (nothing sent)",
        description="Writes what the directory sync's plan selects (50 writes at most, whole numbers; the first phone "
                    "of a model not tried yet alone), each phone waited for until it is registered again. Without "
                    "--confirm it shows the list and its digest, and sends nothing; with --confirm DIGEST it reads "
                    "CUCM again and writes only if the digest is the same. It refuses while the directory sync job "
                    "is started (System > Directory Sync Jobs) or its pass is writing.",
    )
    _line_scope_args(p)
    p.add_argument("--confirm", metavar="DIGEST", help="write the list whose digest this is (as printed without it)")
    p.set_defaults(func=cmd_line_services_apply)
    p = ls.add_parser(
        "restore", help="put one phone's list back as a run file has it before its write, with the job stopped: "
                        "without --confirm, show it and its digest (nothing sent)",
        description="Sends one phone's list back as it was before a write of a run file (one updatePhone: the phone "
                    "restarts, and is waited for until it is registered again), only while CUCM has the phone as "
                    "that write left it. Without --confirm it shows the list and its digest, and sends nothing; with "
                    "--confirm DIGEST it reads CUCM again and sends it. It puts phones back only: a service the run "
                    "added, updated or removed is left as it is. It refuses while the directory sync job is "
                    "started (System > Directory Sync Jobs) or its pass is writing.",
    )
    p.add_argument("--from", dest="run_file", required=True, metavar="FILE",
                   help="the run file (a name alone: in the line-services-runs folder beside the database)")
    p.add_argument("--device", required=True, metavar="DEVICE", help="the phone whose list goes back")
    p.add_argument("--confirm", metavar="DIGEST", help="send the list whose digest this is (as printed without it)")
    p.set_defaults(func=cmd_line_services_restore)
    p = ls.add_parser(
        "stop", help="stop the directory sync job (System > Directory Sync Jobs) from the shell; Start is on the "
                     "page only",
        description="Stops the directory sync job: a phone already written finishes, then nothing more is sent. "
                    "It needs no CUCM and no admin login. There is no start command: Start is on System > "
                    "Directory Sync Jobs.",
    )
    p.set_defaults(func=cmd_line_services_stop)
    d = sub.add_parser("directory", help="directories").add_subparsers(dest="action", required=True)
    d.add_parser("list", help="list directories").set_defaults(func=cmd_directory_list)
    p = d.add_parser("label", help="set (or with no label, remove) a line directory's name: the name of its CUCM IP "
                                   "Phone Service, which the phones show")
    p.add_argument("number")
    p.add_argument("label", nargs="?")
    p.set_defaults(func=cmd_directory_label)
    p = d.add_parser("sort", help="sort a directory's entries by name (the default) or by number")
    p.add_argument("number")
    p.add_argument("sort", choices=("name", "number"))
    p.set_defaults(func=cmd_directory_sort)

    c = sub.add_parser("csv", help="CSV sources").add_subparsers(dest="action", required=True)
    p = c.add_parser("import", help="import a CSV file into a directory")
    p.add_argument("number")
    p.add_argument("file", help="CSV file, or - for standard input")
    p.add_argument("--name", help="source name (default: the file name)")
    p.add_argument("--replace", type=int, metavar="SOURCE_ID", help="replace the contacts of this CSV source")
    p.set_defaults(func=cmd_csv_import)

    s = sub.add_parser("source", help="sources of directories").add_subparsers(dest="action", required=True)
    p = s.add_parser("list", help="list sources")
    p.add_argument("number", nargs="?")
    p.set_defaults(func=cmd_source_list)
    p = s.add_parser("show", help="show a source (and the text of a “Manual Entries” source)")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_source_show)
    p = s.add_parser("add-manual", help="add a “Manual Entries” source from a text file (Name;Number[;type])")
    p.add_argument("number")
    p.add_argument("file", help="text file, or - for standard input")
    p.add_argument("--name", help='source name (default: "Manual Entries")')
    p.add_argument("--replace", type=int, metavar="SOURCE_ID", help="replace the text of this “Manual Entries” source")
    p.set_defaults(func=cmd_source_add_manual)
    p = s.add_parser("add-lines", help="add a “CUCM Lines” source: the DNs of some partitions")
    p.add_argument("number")
    p.add_argument("--partition", action="append", required=True, help="a partition (repeat; <None>: no partition)")
    p.add_argument("--unassigned", action="store_true", help="also the DNs on no device")
    p.add_argument("--dial", choices=("dn", "e164"), default="dn", help="dial the DN (default) or the external number")
    p.add_argument("--name", help='source name (default: "CUCM Lines")')
    p.add_argument("--template", action="append", help="a line of the name template (repeat; default: the usual one)")
    p.add_argument("--fixes", metavar="FILE", help="corrections, one per line Number;Name (or Number;- to hide)")
    p.set_defaults(func=cmd_source_add_lines)
    p = s.add_parser("add-users", help="add a “CUCM Users” source: CUCM's users and their numbers")
    p.add_argument("number")
    p.add_argument("--ldap", action="append", help="an LDAP directory as CUCM names it (repeat; all: every one)")
    p.add_argument("--local", action="store_true", help="also the users not synced from LDAP")
    p.add_argument("--number", dest="number_kind", action="append", choices=("telephone", "mobile", "homephone", "lines"),
                   help="a number to give (repeat; default: telephone; mobile and homephone are personal)")
    p.add_argument("--line-partition", action="append", help="with --number lines: a partition (repeat; <None>)")
    p.add_argument("--line-dial", choices=("dn", "e164"), default="dn", help="dial the lines' DN or external number")
    p.add_argument("--name", help='source name (default: "CUCM Users")')
    p.add_argument("--template", action="append", help="a line of the name template (repeat; default: the usual one)")
    p.add_argument("--fixes", metavar="FILE", help="corrections, one per line Number;Name (or Number;- to hide)")
    p.set_defaults(func=cmd_source_add_users)
    p = s.add_parser("add-stalwart",
                     help="add a “Stalwart Address Book” source: a book shared with Cisco PDM, read only")
    p.add_argument("number", metavar="directory", help="a number, or an additional directory's key")
    p.add_argument("server", help=SERVER_HELP)
    p.add_argument("account", help='the owner\'s account id (from "cisco-pdm stalwart books")')
    p.add_argument("book", help="the book's id")
    p.add_argument("--name", help="source name (default: the book's name)")
    p.set_defaults(func=cmd_source_add_stalwart)
    p = s.add_parser("preview", help="what a source generated from CUCM gives now (nothing is saved)")
    p.add_argument("id", type=int)
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_source_preview)
    p = s.add_parser("refresh", help="compute the sources generated from CUCM and read the Stalwart books now")
    p.set_defaults(func=cmd_source_refresh)
    p = s.add_parser("move", help="move a source up or down in its directory's order")
    p.add_argument("id", type=int)
    p.add_argument("direction", choices=("up", "down"))
    p.set_defaults(func=cmd_source_move)
    p = s.add_parser("remove", help="remove a source and its contacts")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_source_remove)

    sh = sub.add_parser("additional", help="additional directories (each a CUCM IP Phone Service)").add_subparsers(
        dest="action", required=True
    )
    sh.add_parser("list", help="list additional directories").set_defaults(func=cmd_shared_list)
    p = sh.add_parser("add", help="create an additional directory")
    p.add_argument("label", help="the name phones show (32 characters at most)")
    p.set_defaults(func=cmd_shared_add)
    p = sh.add_parser("label", help="rename an additional directory")
    p.add_argument("key", help="its key, from \"cisco-pdm additional list\"")
    p.add_argument("label")
    p.set_defaults(func=cmd_shared_label)
    p = sh.add_parser("url", help="the URL of its CUCM IP Phone Service, and the steps in CUCM")
    p.add_argument("key", help="its key, from \"cisco-pdm additional list\"")
    p.set_defaults(func=cmd_shared_url)
    p = sh.add_parser("remove", help="remove an additional directory, its sources and contacts")
    p.add_argument("key", help="its key, from \"cisco-pdm additional list\"")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p.set_defaults(func=cmd_shared_remove)

    st = sub.add_parser(
        "stalwart", help="Stalwart address books shared with Cisco PDM (servers: set on the config page)",
        description=f"Stalwart address books shared with Cisco PDM. The Stalwart servers and Cisco PDM's app password "
                    f"on each are set on {STALWART_PAGE}: no command adds or changes a server.",
    ).add_subparsers(dest="action", required=True)
    p = st.add_parser("servers", help="list the Stalwart servers set on the config page (no command changes them)",
                      description=f"The Stalwart servers set on {STALWART_PAGE}: address, Cisco PDM's account, reading "
                                  "interval, whether an app password is set (never what it is), and their “Stalwart "
                                  "Address Book” sources. Servers are added and changed on the config page only.")
    p.set_defaults(func=cmd_stalwart_servers)
    p = st.add_parser("books", help="list the books shared with Cisco PDM, their owners, and the sources that use them")
    p.add_argument("--server", help=SERVER_HELP + " (default: every server)")
    p.set_defaults(func=cmd_stalwart_books)
    p = st.add_parser("reset", help="after a refused login, try again now (once fixed in Stalwart; a new app password "
                                    "saved on the config page does it by itself)")
    p.add_argument("--server", help=SERVER_HELP + " (default: every server)")
    p.set_defaults(func=cmd_stalwart_reset)
    p = st.add_parser("show", help="the entries a shared book gives (nothing is saved)")
    p.add_argument("server", help=SERVER_HELP)
    p.add_argument("account", help='the owner\'s account id (from "cisco-pdm stalwart books")')
    p.add_argument("book", help="the book's id")
    p.set_defaults(func=cmd_stalwart_show)

    sub.add_parser("serve", help="run the service").set_defaults(func=None)
    return parser


async def _run(cfg: Config, args: argparse.Namespace) -> int:
    ctx = Context(cfg)
    try:
        return await args.func(cfg, args, ctx)
    finally:
        await ctx.aclose()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose or args.command == "serve" else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s" if args.command == "serve" else "%(levelname)s %(message)s",
    )
    # httpx logs every request URL at INFO; keep that out of normal output.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.command == "directory-sync" and args.action in LOGGED_ACTIONS:
        line_logging()  # their lines at INFO, whatever --verbose says, and to syslog
    try:
        cfg = effective_config(args.config)
        if args.command == "serve":
            return serve(cfg)
        return asyncio.run(_run(cfg, args))
    except (ConfigError, SecretError, soap.CucmError, StoreError, CsvError, StalwartError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except httpx.TransportError as exc:
        print(f"error: cannot reach CUCM: {exc}", file=sys.stderr)
        return 2
    except httpx.InvalidURL as exc:
        print(f"error: invalid CUCM address (cucm.publisher, cucm.risport_nodes: {CUCM_MENU}): {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"error: database {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
