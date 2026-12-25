"""The settings pages (System menu): every setting of config.PAGE_SETTINGS, set from the page.

    GET  /ui/settings/cucm, POST .../save      “CUCM Refresh Settings”
    GET  /ui/settings/phones, POST .../save    “Phone Settings”
    POST /ui/settings/restart                  “Restart Cisco PDM to Apply”

CUCM's address and account, the administrators and the time zone are the same for every application of the host: they
are set on Cisco Apps Administration, not here.

Each field shows its value and where it comes from: “database” (set on these pages, kept in the
database) or “default” (these settings are never read from config.toml). “Save” writes only the
settings changed on the page (“Revert to the Default Value” unsets one), after checking
them as Cisco PDM checks its configuration at start. New RisPort70 nodes are tested LIVE: they get
CUCM's password, so they must be servers of this CUCM cluster, and answer. A page saved over settings
another admin changed since it was shown is refused (409) with the current values.

Saved settings apply when Cisco PDM restarts (every reader of the configuration keeps the one
it started with): “Restart Cisco PDM to Apply” asks systemd to start it again. Nobody is logged out
(the login is cisco-apps').
"""

from __future__ import annotations

import asyncio
import logging
import socket
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import Response

from ciscopdm import config as config_mod
from ciscopdm.config import Config, ConfigError
from ciscopdm.store import StoreError
from ciscopdm.web import fields
from ciscopdm.web.fields import FIELDS
from ciscopdm.web.status import UPDATE, succeeded

if TYPE_CHECKING:
    from ciscoapps_client import Session

    from ciscopdm.server import State

log = logging.getLogger(__name__)

RIS_NODES = "cucm.risport_nodes"
# CUCM's servers (System > Server), as an administrator may name them in “RisPort70 Nodes”.
SERVERS_SQL = "SELECT name FROM processnode WHERE name <> 'EnterpriseWideData'"


@dataclass(frozen=True)
class Page:
    name: str
    path: str
    title: str
    legend: str
    keys: tuple[str, ...]


PAGES = {p.name: p for p in (
    Page("cucm", "/settings/cucm", "CUCM Refresh Settings", "Reading CUCM",
         ("cucm.inventory_refresh_seconds", "cucm.registration_refresh_seconds", "cucm.registration_max_age_seconds",
          "cucm.risport_nodes", "cucm.device_ownership")),
    Page("phones", "/settings/phones", "Phone Settings", "Phones",
         ("web.phone_base_url", "general.default_region", "phones.language", "phones.dial_format",
          "phones.outside_prefix", "phones.check_subscriptions", "phones.device_prefixes",
          "phones.line_sync_minutes", "phones.line_writes_per_day", "phones.line_services_excluded",
          "phones.mra_policy",
          "phones.expressway_ips")),
)}
assert sorted(k for p in PAGES.values() for k in p.keys) == sorted(config_mod.PAGE_SETTINGS), "one page per setting"

# What the pages say.
NOTHING_CHANGED = "Nothing changed."  # after CUCM's "Update successful" (web/status.py)
NOT_SAVED = "Nothing was saved."
CHANGED_MEANWHILE = ("These settings were changed meanwhile by {by}: nothing was saved. The page shows their "
                     "current values: make your changes again, then “Save”.")
SAVED = "Settings saved ({count}): they will apply when Cisco PDM restarts (“Restart Cisco PDM to Apply”, below)."
RESTART_FAILED = ("Cisco PDM cannot restart by itself here: restart the service (systemctl restart cisco-pdm) to "
                  "apply the saved settings.")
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
    info: dict[str, tuple[str, str | None]]  # store.setting_info()
    default_cfg: Config | None  # without the database's settings: the defaults (“Revert to the Default Value”)
    problem: str | None = None  # why the saved settings could not be read (the running ones are shown)


def load_saved(state: State) -> Saved:
    """The saved settings (in a worker thread: it reads the database and the file)."""
    store = state.store
    problem = None
    try:
        settings = store.settings()
    except StoreError as exc:
        settings, problem = {}, "The database's settings are not readable ({reason}).".format(reason=exc)
    info = store.setting_info()
    try:
        cfg = fields.whole(state.cfg.path, settings)
    except ConfigError as exc:
        cfg = state.cfg
        key, text = fields.whole_problem(exc)
        if key is not None:  # a rule the pages word themselves (fields.WHOLE_PROBLEMS)
            problem = ("The saved settings do not give a valid configuration: {problem} The page shows the ones in "
                       "service.").format(problem=text)
        else:
            problem = ("The saved settings do not give a valid configuration ({reason}): the page shows the ones in "
                       "service.").format(reason=exc)
    try:
        default_cfg = config_mod.load(state.cfg.path)
    except ConfigError:
        default_cfg = None
    return Saved(cfg, settings, info, default_cfg, problem)


def _log_value(key: str, value: Any) -> str:
    if value is None:
        return f"{key} back to its default"
    return f"{key} = {value!r}"


def _changed_by(page: Page, saved: Saved) -> str:
    """Who last set one of the page's settings: who changed them meanwhile."""
    changed = [saved.info[k] for k in page.keys if k in saved.info]
    by = max(changed)[1] if changed else None  # (set_at, set_by): the latest
    return by or "another admin"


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

    def _pending(self, saved: Saved) -> list[str]:
        """The settings saved but not applied yet (labels)."""
        return [FIELDS[k].label for k in config_mod.PAGE_SETTINGS
                if fields.shown(saved.cfg, k) != fields.shown(self.state.cfg, k)]

    def _digest(self, page: Page, saved: Saved) -> str:
        return fields.digest(saved.settings, page.keys)

    def _rows(self, page: Page, saved: Saved, values: dict[str, Any] | None, reverts: set[str]) -> list[dict]:
        rows = []
        for key in page.keys:
            spec = FIELDS[key]
            value = fields.shown(saved.cfg, key) if values is None or key not in values else values[key]
            default_cfg = saved.default_cfg
            running = fields.as_text(spec, fields.shown(self.state.cfg, key))
            stored = fields.as_text(spec, fields.shown(saved.cfg, key))
            rows.append({
                "field": fields.filled(spec),
                "text": fields.as_text(spec, value),
                "origin": saved.cfg.origins.get(key, "default"),
                "info": saved.info.get(key),
                "default_text": fields.as_text(spec, fields.shown(default_cfg, key)) if default_cfg is not None
                else None,
                "running": running if running != stored else None,
                "revert": key in reverts,
            })
        return rows

    def _settings_page(
        self, session: Session, page: Page, saved: Saved, status: int = 200, *, values: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None, error: str | None = None, reverts: set[str] | None = None,
        digest: str | None = None,
    ) -> Response:
        if saved.problem:
            session.flash.append(("warning", saved.problem))
        return self._render(
            "settings.html",
            session,
            status,
            title=page.title,
            page=page,
            pages=PAGES,
            rows=self._rows(page, saved, values, reverts or set()),
            errors=errors or {},
            error=error,
            digest=digest or self._digest(page, saved),
            pending=self._pending(saved),
        )

    async def settings_view(self, request: Request) -> Response:
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        page = self._page_of(request)
        saved = await asyncio.to_thread(load_saved, self.state)
        return self._settings_page(session, page, saved)

    async def settings_save(self, request: Request) -> Response:
        """“Save” of a settings page."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        page = self._page_of(request)
        form, refused = await self._form(request, session, max_files=0, max_fields=60, back=page.path)
        if refused is not None:
            return refused
        saved = await asyncio.to_thread(load_saved, self.state)
        reverts = {k for k in form.getlist("revert") if k in page.keys and saved.cfg.origins.get(k) == "database"}
        if str(form.get("digest") or "") != self._digest(page, saved):
            log.warning("%s saved “%s” over settings changed meanwhile: refused", session.userid, page.title)
            return self._settings_page(session, page, saved, 409, error=CHANGED_MEANWHILE.format(
                by=_changed_by(page, saved)))

        # What was typed, as it would be stored; the fields the form does not have keep their value.
        values: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for key in page.keys:
            spec = FIELDS[key]
            raw = form.get(spec.name)
            if raw is None or key in reverts:
                values[key] = fields.shown(saved.cfg, key)
                continue
            try:
                values[key] = fields.parse(spec, str(raw))
            except fields.FieldProblem as problem:
                errors[key] = problem.message
                values[key] = fields.parse_lenient(spec, str(raw))

        def again(status: int, **context) -> Response:
            context.setdefault("values", values)
            context.setdefault("errors", errors)
            context.setdefault("reverts", reverts)
            return self._settings_page(session, page, saved, status, digest=str(form.get("digest") or ""), **context)

        changes = {k: v for k, v in values.items() if k not in reverts and k not in errors
                   and v != fields.shown(saved.cfg, k)}
        changes.update({k: None for k in reverts})
        errors.update(fields.problems({k: v for k, v in changes.items() if v is not None}, self.state.cfg.path))
        if errors:
            return again(400, error=fields.refused(len(errors)) + " " + NOT_SAVED)
        if not changes:
            succeeded(session.flash, UPDATE, NOTHING_CHANGED, kind="info")
            return self._redirect(page.path)
        merged = {k: v for k, v in {**saved.settings, **changes}.items() if v is not None}
        try:
            candidate = fields.whole(self.state.cfg.path, merged)
        except ConfigError as exc:
            key, text = fields.whole_problem(exc)
            return again(400, errors={key: text} if key in page.keys else {}, error=text + " " + NOT_SAVED)
        if changes.get(RIS_NODES):
            problem = await self._nodes_problem(session, candidate.cucm.risport_nodes)
            if problem:
                return again(400 if problem != NODES_BUSY else 503, errors={RIS_NODES: problem},
                             error=problem + " " + NOT_SAVED)

        written = await asyncio.to_thread(self._write_settings, page, str(form.get("digest") or ""), changes,
                                          session.userid)
        if written is None:
            return again(500, error="The settings could not be saved (database)." + " " + NOT_SAVED)
        if not written:
            fresh = await asyncio.to_thread(load_saved, self.state)
            return self._settings_page(session, page, fresh, 409,
                                       error=CHANGED_MEANWHILE.format(by=_changed_by(page, fresh)))
        log.info("%s saved “%s”: %s", session.userid, page.title, "; ".join(_log_value(k, v) for k, v in changes.items()))
        succeeded(session.flash, UPDATE, SAVED.format(count=len(changes)))
        return self._redirect(page.path)

    def _write_settings(self, page: Page, shown_digest: str, changes: dict[str, Any], by: str) -> bool | None:
        """Write, unless the page's settings changed since the check (False), in one worker
        thread right after reading them again. None: the database refused."""
        store = self.state.store
        try:
            if fields.digest(store.settings(), page.keys) != shown_digest:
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

        found = await self._bounded(session, test(), busy=None)
        return NODES_BUSY if found is None else str(found) or None

    async def settings_restart(self, request: Request) -> Response:
        """“Restart Cisco PDM to Apply”: Cisco PDM stops and systemd starts it again
        with the saved settings. The login goes on (cisco-apps')."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        form, refused = await self._form(request, session, max_files=0, max_fields=4, back="/settings/cucm")
        if refused is not None:
            return refused
        back = str(form.get("back") or "")
        back = back if back in {p.path for p in PAGES.values()} else "/settings/cucm"
        log.warning("%s asked for a restart from the config page", session.userid)
        if not self.state.request_restart():
            session.flash.append(("error", RESTART_FAILED))
            return self._redirect(back)
        return self._render("restart.html", session, title="Restarting Cisco PDM", back=back,
                            at=datetime.now(UTC).isoformat())
