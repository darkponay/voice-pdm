"""The settings pages (System menu): every setting of config.PAGE_SETTINGS, set from the page.

    GET  /ui/settings/cucm, POST .../save      “CUCM Refresh Settings”
    GET  /ui/settings/phones, POST .../save    “Phone Settings”
    POST /ui/settings/restart                  “Restart Cisco PDM to Apply”

CUCM's address and account, the administrators and the time zone are the same for every application of the host: they
are set on Cisco Apps Administration, not here.

The database keeps only the settings that are not the default ones. “Set to Default” puts the defaults on the page and
saves nothing. “Save” writes only the settings changed on the page, after checking them as Cisco PDM checks its
configuration at start; one that is saved equal to its default leaves the database. New RisPort70 nodes are tested LIVE:
they get CUCM's password, so they must be servers of this CUCM cluster, and answer. A page saved over settings another
administrator changed since it was shown is refused (409) with the current values.

Saved settings apply when Cisco PDM restarts (every reader of the configuration keeps the one
it started with): “Restart Cisco PDM to Apply” asks systemd to start it again. Nobody is logged out
(the login is cisco-apps').
"""

from __future__ import annotations

import asyncio
import logging
import socket
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ciscoapps_client import forms, texts
from ciscoapps_client.forms import Cell, Field, Grid, Group, Row
from ciscoapps_client.pages import SAVE, SET_TO_DEFAULT, Button
from starlette.requests import Request
from starlette.responses import Response

from ciscopdm import config as config_mod
from ciscopdm.config import Config, ConfigError
from ciscopdm.store import StoreError
from ciscopdm.web import fields
from ciscopdm.web.fields import CHECK_SUBSCRIPTIONS, FIELDS

if TYPE_CHECKING:
    from ciscoapps_client import Session

    from ciscopdm.server import State

log = logging.getLogger(__name__)

RIS_NODES = "cucm.risport_nodes"
# CUCM's servers (System > Server), as an administrator may name them in “RisPort70 Nodes”.
SERVERS_SQL = "SELECT name FROM processnode WHERE name <> 'EnterpriseWideData'"
MAX_FIELDS = 40  # of a settings page's form: each field once (the check box twice), the hidden ones and the button


@dataclass(frozen=True)
class Page:
    name: str
    path: str
    title: str
    topic: str  # of the online help
    groups: tuple[tuple[str, tuple[str, ...]], ...]
    notes: tuple[str, ...] = ()

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(key for _legend, keys in self.groups for key in keys)


PAGES = {p.name: p for p in (
    Page("cucm", "/settings/cucm", "CUCM Refresh Settings", "cucm-refresh", (
        ("Phone and Line Information", ("cucm.inventory_refresh_seconds", "cucm.device_ownership")),
        ("Registration Settings", ("cucm.registration_refresh_seconds", "cucm.registration_max_age_seconds", RIS_NODES)),
    ), ("New RisPort70 nodes are tested in CUCM before being saved: nothing is saved if one does not answer.",)),
    Page("phones", "/settings/phones", "Phone Settings", "phone-settings", (
        ("Phone Service Information", ("web.phone_base_url",)),
        ("Screen Settings", ("phones.language",)),
        ("Dialing Settings", ("general.default_region", "phones.dial_format", "phones.outside_prefix")),
        ("Access Settings", (CHECK_SUBSCRIPTIONS, "phones.device_prefixes")),
        ("Directory Sync Settings", ("phones.line_sync_minutes", "phones.line_writes_per_day",
                                     "phones.line_services_excluded")),
        ("Mobile and Remote Access Settings", ("phones.mra_policy", "phones.expressway_ips")),
    )),
)}
assert sorted(k for p in PAGES.values() for k in p.keys) == sorted(config_mod.PAGE_SETTINGS), "one page per setting"

# What the pages say.
WHAT = "This configuration"  # texts.changed_meanwhile()
NOT_APPLIED = "Some saved settings are not in use yet: Cisco PDM applies them when it restarts."
RESTART = Button("Restart Cisco PDM to Apply", "restart", post="/settings/restart")
RESTART_COST = "Restart Cisco PDM to Apply logs nobody out. The phones wait a few seconds."
RESTART_FAILED = ("Cisco PDM cannot restart by itself here: restart the service (systemctl restart cisco-pdm) to "
                  "apply the saved settings.")
RESTART_REFUSED = "Cisco PDM was not restarted: it could not start with the saved settings."
DATABASE = "The settings could not be saved (database)."
NODES_NO_CUCM = "CUCM is not set up yet in Cisco Apps Administration: these nodes cannot be tested."
NODES_BUSY = "CUCM is not answering yet: these nodes could not be tested. Try again."
NODES_UNKNOWN = ("{names}: not a server of this CUCM cluster (Cisco Unified CM Administration > System > Server). Cisco "
                 "PDM sends CUCM's password to these nodes: type their names as CUCM has them, or with the publisher's "
                 "domain.")
NODES_FAILED = ("These nodes cannot be used ({reason}): check their names (as in their Tomcat certificates), and that the "
                "service “SOAP - Real-Time Service APIs” is running there.")


@dataclass
class Saved:
    """The settings as saved now: what a restart applies."""

    cfg: Config  # the bootstrap file, with the database's settings
    settings: dict[str, Any]  # store.settings()
    default_cfg: Config | None  # without the database's settings: the defaults
    problem: str = ""  # why the database's cannot be used: somebody changed it by hand
    wrong: Mapping[str, str] = field(default_factory=dict)  # {the page whose settings cannot be used: why}

    def notice(self, page: Page) -> str:
        """What the page says when the saved settings cannot be used."""
        start = "The saved settings do not give a valid configuration"
        if page.name in self.wrong:
            return f"{start}: {self.wrong[page.name]} The page shows the ones in service."
        if self.wrong:
            return f"{start}: correct them on {', '.join(f'“{PAGES[name].title}”' for name in self.wrong)}."
        return self.problem and f"{start}: {self.problem}"

    def digest(self, page: Page) -> str:
        """The page's settings as they are saved, and as the page shows them: a page saved over settings changed since it was
        shown is refused."""
        return forms.digest(self.stored_of(page), {key: fields.shown(self.cfg, key) for key in page.keys})

    def stored_of(self, page: Page) -> dict[str, Any]:
        return {key: self.settings.get(key) for key in page.keys}

    @property
    def fields(self) -> dict[str, Field]:
        """The settings' fields, with their defaults here (the phones' address follows the pages' own)."""
        return fields.with_defaults_of(self.default_cfg)


def load_saved(state: State) -> Saved:
    """The saved settings (in a worker thread: it reads the database and the file)."""
    path, settings = state.cfg.path, state.store.settings()
    try:
        return Saved(fields.whole(path, settings), settings, default_config(state))
    except ConfigError as exc:
        problem, wrong, usable = fields.whole_problem(exc)[1], {}, {}
    for page in PAGES.values():
        try:
            _own(page, path, settings)
            usable.update({key: settings[key] for key in page.keys if key in settings})
        except ConfigError as exc:  # its settings in service, and not those of the other page
            wrong[page.name] = fields.whole_problem(exc)[1]
            usable.update({key: fields.shown(state.cfg, key) for key in page.keys})
    try:
        cfg = fields.whole(path, usable)
    except ConfigError:  # the file, changed since the start
        cfg = state.cfg
    return Saved(cfg, settings, default_config(state), problem, wrong)


def _own(page: Page, path: Path, settings: Mapping[str, Any]) -> Config:
    """The configuration that the settings of this page alone give: those of the other page may be wrong, and each page must
    be able to repair its own. Raises ConfigError."""
    return fields.whole(path, {key: value for key, value in settings.items() if key in page.keys})


def default_config(state: State) -> Config | None:
    """The configuration without any saved setting (None: the file cannot be read any more)."""
    try:
        return config_mod.load(state.cfg.path)
    except ConfigError:
        return None


def _log_value(key: str, value: Any) -> str:
    if value is None:
        return f"{key} back to its default"
    return f"{key} = {value!r}"


def foreign_nodes(nodes: Iterable[str], servers: Iterable[str], publisher: str) -> list[str]:
    """The nodes that are not servers of the CUCM cluster: neither named as CUCM has them (`servers`), nor with the
    publisher's domain after that name."""
    domain = publisher.casefold().partition(".")[2]
    known = {publisher.casefold()}
    for server in servers:
        name = server.casefold()
        known.add(name)
        if domain and "." not in name:
            known.add(f"{name}.{domain}")
    return [n for n in nodes if n.casefold() not in known]


async def addresses(name: str) -> set[str]:
    """A host name's IP addresses (an address: itself); none when it is unknown."""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(name, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return set()
    return {info[4][0] for info in found}


async def at_other_addresses(nodes: Iterable[str], servers: Iterable[str]) -> list[str]:
    """The nodes that no server of the cluster has the address of: CUCM may know its servers by their addresses only,
    while a node needs the name of its certificate (TLS checks it before the password is sent)."""
    known = set().union(*await asyncio.gather(*(addresses(s) for s in servers if s)))
    return [n for n in nodes if not known & await addresses(n)]


class SettingsPages:
    """“CUCM Refresh Settings” and “Phone Settings” (a mixin of AdminViews)."""

    def _page_of(self, request: Request) -> Page:
        return PAGES[request.url.path.split("/")[3]]

    def _waiting(self, saved: Saved) -> list[list[str]]:
        """The settings saved but not in use yet, of both pages: their name, the value in use, the saved one. None while some
        of them cannot be used: Cisco PDM would not start with them."""
        if saved.problem:
            return []

        def words(key: str, value: Any) -> str:
            return forms.in_words(FIELDS[key], value) or "(empty)"

        return [[FIELDS[key].label, words(key, used), words(key, new)] for key in config_mod.PAGE_SETTINGS
                if (used := fields.shown(self.state.cfg, key)) != (new := fields.shown(saved.cfg, key))]

    def _described(self, page: Page) -> list[tuple[str, list[Field]]]:
        """The page's groups with their fields, for its topic of the online help."""
        known = fields.with_defaults_of(default_config(self.state))
        return [(legend, [known[key] for key in keys]) for legend, keys in page.groups]

    def _settings_page(
        self, session: Session, page: Page, saved: Saved, status: int = 200, *, shown: Mapping[str, Any] | None = None,
        errors: Mapping[str, str] | None = None, messages: Iterable[tuple[str, str]] = (), digest: str = "",
    ) -> Response:
        """`shown`: what the fields show, instead of the saved values; `errors`: what is wrong with it."""
        shown, errors, known = shown or {}, errors or {}, saved.fields

        def row(key: str) -> Row:
            text = shown[key] if key in shown else forms.as_text(known[key], fields.shown(saved.cfg, key))
            return Row(known[key], text, errors.get(key, ""))

        waiting = self._waiting(saved)
        notices = [("warning", saved.notice(page))] if saved.problem else []
        groups = [Group(legend, [row(key) for key in keys], parameters=True) for legend, keys in page.groups]
        if page.name in saved.wrong:
            groups += forms.unusable([FIELDS[key] for key in page.keys], saved.settings,
                                     {key: fields.shown(saved.cfg, key) for key in page.keys})
        if waiting:
            notices.append(("warning", NOT_APPLIED))
            groups.append(Group("Settings to Apply", grid=Grid(("Setting", "Value in Use", "Saved Value"), waiting),
                                text=[RESTART_COST]))
        restart = [replace(RESTART, hidden={"back": page.path})] if waiting else []
        return self.page(
            "ciscoapps/form.html", session, status, title=page.title, topic=page.topic,
            buttons=[SAVE, SET_TO_DEFAULT, *restart],
            related=[*((f"settings_{name}", other.title) for name, other in PAGES.items() if other is not page),
                     ("jobs", "Directory Sync Jobs")],
            messages=messages, notices=[*notices, *self.notices(session)], groups=groups, notes=page.notes,
            save=f"{page.path}/save", digest=digest or saved.digest(page))

    async def settings_view(self, request: Request) -> Response:
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        return self._settings_page(session, self._page_of(request), await asyncio.to_thread(load_saved, self.state))

    async def settings_save(self, request: Request) -> Response:
        """The buttons of a settings page: “Save”, and “Set to Default”, which writes nothing."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        page = self._page_of(request)
        form, refused = await self.read_form(request, session, back=page.path, max_fields=MAX_FIELDS)
        if refused is not None:
            return refused
        saved = await asyncio.to_thread(load_saved, self.state)
        known, path = saved.fields, self.state.cfg.path
        shown_digest = str(form.get("digest") or "")

        def why(field: Field, value: Any) -> str:
            return fields.problem(field, fields.normal(field.key, value), path)

        # A field that the form does not have keeps its value.
        typed = forms.read([known[key] for key in page.keys], form, check=why)

        def again(status: int, **more: Any) -> Response:
            """The page with what was typed."""
            return self._settings_page(session, page, saved, status, digest=shown_digest, **{"shown": typed.texts, **more})

        if form.get("action") == SET_TO_DEFAULT.action:
            # What has no default stays as typed, even when it is wrong.
            suggested = {key: forms.as_text(known[key], known[key].default) for key in page.keys if known[key].has_default}
            return again(200, shown={**typed.texts, **suggested}, messages=[("warning", texts.SUGGESTED)])

        def newer(now: Saved) -> Response:
            """Somebody saved this page meanwhile: the page again, with their values. Not by whom: a value put back to its
            default leaves nothing in the database, and the newest name there may be another one."""
            log.warning("%s saved “%s” over settings changed meanwhile: refused", session.userid, page.title)
            return self._settings_page(session, page, now, 409, messages=[
                ("error", texts.changed_meanwhile(WHAT))])

        def refuse(status: int, errors: Mapping[str, str]) -> Response:
            return again(status, errors=errors, messages=[("error", forms.refused(errors, known.values()))])

        if shown_digest != saved.digest(page):
            return newer(saved)
        if typed.errors:
            return refuse(400, typed.errors)
        changes = forms.to_write({key: fields.normal(key, value) for key, value in typed.values.items()}, saved.settings,
                                 {key: field.default for key, field in known.items() if field.has_default})
        if not changes:
            session.flash.append(("info", texts.NO_CHANGE))
            return self._redirect(page.path)
        merged = {k: v for k, v in {**saved.settings, **changes}.items() if v is not None}
        try:
            candidate = _own(page, path, merged)
            if not saved.problem:
                candidate = fields.whole(path, merged)
        except ConfigError as exc:
            key, text = fields.whole_problem(exc)
            return refuse(400, {key or "": text})
        if changes.get(RIS_NODES):
            problem = await self._nodes_problem(session, candidate.cucm.risport_nodes)
            if problem:
                return refuse(400 if problem != NODES_BUSY else 503, {RIS_NODES: problem})

        written = await asyncio.to_thread(self._write_settings, page, saved, changes, session.userid)
        if written is None:
            return refuse(500, {"": DATABASE})
        if not written:
            return newer(await asyncio.to_thread(load_saved, self.state))
        log.info("%s saved “%s”: %s", session.userid, page.title, "; ".join(_log_value(k, v) for k, v in changes.items()))
        session.flash.append(("info", texts.UPDATED))
        return self._redirect(page.path)

    def _write_settings(self, page: Page, saved: Saved, changes: dict[str, Any], by: str) -> bool | None:
        """Write, unless the page's settings changed since the check (False), in one worker
        thread right after reading them again. None: the database refused."""
        store = self.state.store
        try:
            if replace(saved, settings=store.settings()).digest(page) != saved.digest(page):
                return False
            store.set_settings(changes, by)
        except (StoreError, sqlite3.Error) as exc:
            log.error("%s: saving “%s” failed: %s", by, page.title, exc)
            return None
        return True

    async def _nodes_problem(self, session: Session, nodes: tuple[str, ...]) -> str | None:
        """Why these RisPort70 nodes cannot be used, tested now with the service's own clients (so a password CUCM
        refused is not sent again), or None."""
        axl, ris = self.state.axl, self.state.ris
        if axl is None or ris is None:
            return NODES_NO_CUCM

        async def test() -> str:
            try:
                servers = [row.get("name") or "" for row in await axl.sql(SERVERS_SQL)]
                foreign = foreign_nodes(nodes, servers, self.state.shared.publisher)
                if foreign:
                    foreign = await at_other_addresses(foreign, servers)
                if foreign:
                    return NODES_UNKNOWN.format(names=", ".join(foreign))
                for node in nodes:
                    await ris.probe([node])
            except Exception as exc:  # said on the page
                log.warning("%s: testing the RisPort70 nodes %s failed: %s", session.userid, ", ".join(nodes), exc)
                return NODES_FAILED.format(reason=str(exc) or type(exc).__name__)
            return ""

        found = await self.bounded(session, test())
        return NODES_BUSY if found is None else str(found) or None

    async def settings_restart(self, request: Request) -> Response:
        """“Restart Cisco PDM to Apply”: Cisco PDM stops and systemd starts it again
        with the saved settings. The login goes on (cisco-apps')."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        form, refused = await self.read_form(request, session, back="/settings/cucm", max_fields=4)
        if refused is not None:
            return refused
        page = next((p for p in PAGES.values() if p.path == form.get("back")), PAGES["cucm"])
        if (await asyncio.to_thread(load_saved, self.state)).problem:  # changed by hand since the page: it would not start again
            session.flash.append(("error", RESTART_REFUSED))
            return self._redirect(page.path)
        log.warning("%s asked for a restart from the config page", session.userid)
        if not self.state.request_restart():
            session.flash.append(("error", RESTART_FAILED))
            return self._redirect(page.path)
        asked = self.when(datetime.now(UTC).isoformat())
        # No menu: for a few seconds its pages would only give an error. The login goes on.
        return self.page(
            "ciscoapps/form.html", session, title="Restarting Cisco PDM", topic=page.topic, menus=[],
            messages=[("info", f"Cisco PDM is restarting to apply the saved settings (asked {asked}).")],
            groups=[Group("Restarting", text=[
                "You stay logged in. In a few seconds, go back to the settings:", Cell(page.title, to=page.path),
                "If the page does not answer after a minute, see the service's log on the server (journalctl -u cisco-pdm)."])])
