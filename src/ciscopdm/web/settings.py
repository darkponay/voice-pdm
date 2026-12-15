"""The settings pages (System menu): every setting of config.PAGE_SETTINGS, set from the page.

    GET  /ui/settings/cucm, POST .../save      “CUCM Settings” (and the AXL password, write-only)
    GET  /ui/settings/phones, POST .../save    “Phone Settings”
    GET  /ui/settings/access, POST .../save    “Configuration Site Access”
    POST /ui/settings/restart                  “Restart Cisco PDM to Apply”

Each field shows its value and where it comes from: “database” (set on these pages, kept in the
database) or “default” (these settings are never read from config.toml). “Save” writes only the
settings changed on the page (“Revert to the Default Value” unsets one), after checking
them as Cisco PDM checks its configuration at start, and after testing LIVE what needs it:
CUCM's address, account, password or certificate (as the setup wizard), the admin groups
(read in CUCM: refused if nobody would be an admin, and the admin saving is warned when they
would lose access). A page saved over settings another admin changed since it was shown is
refused (409) with the current values.

Saved settings apply when Cisco PDM restarts (every reader of the configuration keeps the one
it started with): “Restart Cisco PDM to Apply” asks systemd to start it again; that
logs everyone out (sessions live in memory). CUCM's password is never shown, logged or put
in a page: the page says when and by whom it was set.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import Response

from ciscopdm import config as config_mod
from ciscopdm.config import MAX_PEM, Config, ConfigError
from ciscopdm.cucm.admins import load_admins
from ciscopdm.plural import plural
from ciscopdm.store import StoreError
from ciscopdm.web import certs, fields
from ciscopdm.web.cucmcheck import admin_note, explain, params_of
from ciscopdm.web.fields import FIELDS
from ciscopdm.web.status import UPDATE, succeeded

if TYPE_CHECKING:
    from ciscopdm.server import State
    from ciscopdm.web.certs import CertInfo
    from ciscopdm.web.sessions import Session

log = logging.getLogger(__name__)

CUCM_PASSWORD = "cucm_password"  # the secret's name (cli.CUCM_PASSWORD)
SETTINGS_BODY = MAX_PEM + 16 * 1024  # “CUCM Settings”: a pasted certificate chain and the other fields
CONNECTION_KEYS = ("cucm.publisher", "cucm.api_user", "cucm.axl_version", "cucm.risport_nodes", "cucm.ca_pem")
ADMIN_KEYS = ("web.admin_groups", "web.admin_users")


@dataclass(frozen=True)
class Page:
    name: str
    path: str
    title: str
    legend: str
    keys: tuple[str, ...]
    password: bool = False  # the AXL password's field (“CUCM Settings”)


PAGES = {p.name: p for p in (
    Page("cucm", "/settings/cucm", "CUCM Settings", "CUCM Connection",
         ("cucm.publisher", "cucm.api_user", "cucm.axl_version", "cucm.risport_nodes", "cucm.ca_pem",
          "cucm.device_ownership", "cucm.inventory_refresh_seconds", "cucm.registration_refresh_seconds",
          "cucm.registration_max_age_seconds"), password=True),
    Page("phones", "/settings/phones", "Phone Settings", "Phones",
         ("web.phone_base_url", "general.default_region", "phones.language", "phones.dial_format",
          "phones.outside_prefix", "phones.check_subscriptions", "phones.device_prefixes",
          "phones.line_sync_minutes", "phones.line_writes_per_day", "phones.line_services_excluded",
          "phones.mra_policy",
          "phones.expressway_ips")),
    Page("access", "/settings/access", "Configuration Site Access", "Configuration Site Access",
         ("web.admin_groups", "web.admin_users", "web.timezone", "web.admin_refresh_seconds")),
)}
assert sorted(k for p in PAGES.values() for k in p.keys) == sorted(config_mod.PAGE_SETTINGS), "one page per setting"

# What the pages say.
NOTHING_CHANGED = "Nothing changed."  # after CUCM's "Update successful" (web/status.py)
NOT_SAVED = "Nothing was saved."
CHANGED_MEANWHILE = ("These settings were changed meanwhile by {by}: nothing was saved. The page shows their "
                     "current values: make your changes again, then “Save”.")
SAVED = "Settings saved ({count}): they will apply when Cisco PDM restarts (“Restart Cisco PDM to Apply”, below)."
PASSWORD_SAVED = "New AXL account password saved (it will never be shown)."
PASSWORD_AGAIN = ("For another publisher, another account or other RisPort70 nodes, type the password again: "
                  "Cisco PDM never sends a saved password to another address or for another account.")
PASSWORD_NEEDED = "No password is set for the AXL account: type it."
PASSWORD_NOT_KEPT = "The password typed was not kept (it is never shown again): type it again."
NO_AXL = "Cisco PDM has no AXL access to CUCM to read these groups now: nothing was saved. Try again in a moment."
NOBODY = ("Nobody could log in to the configuration site: no active CUCM account is in these groups or among these "
          "accounts. Nothing was saved.")
LOCKOUT = ("Warning: with these settings, your account {user} will no longer be able to log in to the "
           "configuration site after the restart. Check the list below; to save anyway, click “Save” again.")
LOCKOUT_AFTER = ("Warning: with this CUCM or this account, your account {user} will no longer be a Cisco PDM "
                 "administrator after the restart (it is no longer in the administration groups or among the "
                 "administration accounts).")
READ_BUSY = "CUCM is not answering yet: the groups are still being read, but nothing was saved. Try again."
RESTART_FAILED = ("Cisco PDM cannot restart by itself here: restart the service (systemctl restart cisco-pdm) to "
                  "apply the saved settings.")
CERT_NOTE = ("Compare the SHA-256 fingerprint of the first line below with the one Cisco Unified OS Administration "
             "> Security > Certificate Management shows (“tomcat” certificate of {host}) before saving: if they "
             "are identical, the certificate is CUCM's; it is the only one Cisco PDM trusts. It is now in “CUCM "
             "Certificate” (not saved yet).")
PASSWORD_LABEL = "AXL Account Password"


@dataclass
class Saved:
    """The settings as saved now: what a restart applies."""

    cfg: Config  # the bootstrap file, with the database's settings
    settings: dict[str, Any]  # store.settings()
    info: dict[str, tuple[str, str | None]]  # store.setting_info()
    default_cfg: Config | None  # without the database's settings: the defaults (“Revert to the Default Value”)
    password_info: tuple[str, str | None] | None  # when and by whom the AXL password was set in the database
    password_origin: str  # "database" or "" (cli.cucm_password_origin)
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
    password_info = store.secret_info(CUCM_PASSWORD)
    origin = "database" if password_info else ""  # as cli.cucm_password_origin: only ever in the database
    return Saved(cfg, settings, info, default_cfg, password_info, origin, problem)


def _log_value(key: str, value: Any) -> str:
    if value is None:
        return f"{key} back to its default"
    if key == "cucm.ca_pem":
        return f"{key} = {value.count('-----BEGIN CERTIFICATE-----')} certificate(s)" if value else f"{key} = (none)"
    return f"{key} = {value!r}"


def _changed_by(page: Page, saved: Saved) -> str:
    """Who last set one of the page's settings (or the password): who changed them meanwhile."""
    changed = [saved.info[k] for k in page.keys if k in saved.info]
    if page.password and saved.password_info is not None:
        changed.append(saved.password_info)
    by = max(changed)[1] if changed else None  # (set_at, set_by): the latest
    return by or "another admin"


def admins_can_log_in(count: int) -> str:
    """How many accounts will be able to log in to the configuration site (a save, the setup wizard)."""
    return plural("{count} account will be able to log in to the configuration site.",
                  "{count} accounts will be able to log in to the configuration site.", count).format(count=count)


class SettingsPages:
    """“CUCM Settings”, “Phone Settings”, “Configuration Site Access”
    (a mixin of AdminViews)."""

    def _page_of(self, request: Request) -> Page:
        return PAGES[request.url.path.split("/")[3]]

    def _pending(self, saved: Saved) -> list[str]:
        """The settings saved but not applied yet (labels), and a new password."""
        out = [FIELDS[k].label for k in config_mod.PAGE_SETTINGS
               if fields.shown(saved.cfg, k) != fields.shown(self.state.cfg, k)]
        if saved.password_info != self._password_at_start:
            out.append(PASSWORD_LABEL)
        return out

    def _digest(self, page: Page, saved: Saved) -> str:
        return fields.digest(saved.settings, page.keys, saved.password_info if page.password else None)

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
        errors: dict[str, str] | None = None, error: str | None = None, typed: bool = False,
        reverts: set[str] | None = None, chain: list[CertInfo] | None = None, admins=None, notes=(),
        confirm_lockout: bool = False, digest: str | None = None,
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
            typed=typed,
            typed_note=PASSWORD_NOT_KEPT,
            password_info=saved.password_info,
            password_origin=saved.password_origin,
            digest=digest or self._digest(page, saved),
            pending=self._pending(saved),
            chain=chain or [],
            admins=list(admins) if admins is not None else None,
            notes=list(notes),
            confirm_lockout=confirm_lockout,
            api_user=saved.cfg.cucm.api_user.casefold(),
        )

    async def settings_view(self, request: Request) -> Response:
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        page = self._page_of(request)
        saved = await asyncio.to_thread(load_saved, self.state)
        return self._settings_page(session, page, saved)

    async def settings_save(self, request: Request) -> Response:
        """“Save” (action=save), “Test Connection” (test) and “Use the Certificate Presented by CUCM”
        (fetch) of a settings page."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        page = self._page_of(request)
        form, refused = await self._form(request, session, max_files=0, max_fields=60, back=page.path,
                                         max_part_size=MAX_PEM + 1024)
        if refused is not None:
            return refused
        action = str(form.get("action") or "save")
        action = action if action in ("save", "test", "fetch") and (page.password or action == "save") else "save"
        saved = await asyncio.to_thread(load_saved, self.state)
        typed = str(form.get("password") or "") if page.password else ""
        reverts = {k for k in form.getlist("revert") if k in page.keys and saved.cfg.origins.get(k) == "database"}
        if action == "save" and str(form.get("digest") or "") != self._digest(page, saved):
            log.warning("%s saved “%s” over settings changed meanwhile: refused", session.userid, page.title)
            return self._settings_page(session, page, saved, 409, error=CHANGED_MEANWHILE.format(
                by=_changed_by(page, saved)), typed=bool(typed))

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
            context.setdefault("typed", bool(typed))
            context.setdefault("reverts", reverts)
            return self._settings_page(session, page, saved, status, digest=str(form.get("digest") or ""), **context)

        if action == "fetch":
            host = values.get("cucm.publisher")
            if "cucm.publisher" in errors or fields.problems({"cucm.publisher": host}, self.state.cfg.path):
                return again(400, errors={"cucm.publisher": fields.field_text(FIELDS["cucm.publisher"].error)})
            chain, problem = await self._fetch_chain(session, host)
            if chain is None:
                return again(502, error=problem)
            values["cucm.ca_pem"] = certs.chain_pem(chain).strip()
            session.flash.append(("warning", CERT_NOTE.format(host=host)))
            return again(200, chain=chain, errors={})

        changes = {k: v for k, v in values.items() if k not in reverts and k not in errors
                   and v != fields.shown(saved.cfg, k)}
        changes.update({k: None for k in reverts})
        errors.update(fields.problems({k: v for k, v in changes.items() if v is not None}, self.state.cfg.path))
        if errors:
            return again(400, error=fields.refused(len(errors)) + " " + NOT_SAVED)
        if action == "save" and not changes and not typed:
            succeeded(session.flash, UPDATE, NOTHING_CHANGED, kind="info")
            return self._redirect(page.path)
        merged = {k: v for k, v in {**saved.settings, **changes}.items() if v is not None}
        try:
            candidate = fields.whole(self.state.cfg.path, merged)
        except ConfigError as exc:
            key, text = fields.whole_problem(exc)
            return again(400, errors={key: text} if key in page.keys else {}, error=text + " " + NOT_SAVED)
        problem = fields.startable(candidate)
        if problem:
            return again(400, error=problem + " " + NOT_SAVED)

        admins = None
        notes: list[str] = []
        lockout = None
        needs_test = page.password and (typed or action == "test" or any(k in changes for k in CONNECTION_KEYS))
        if needs_test:
            params = params_of(candidate)
            password = typed
            if not password:
                if params.binding != params_of(saved.cfg).binding and saved.password_origin:
                    return again(400, errors={"password": PASSWORD_AGAIN},
                                 error=PASSWORD_AGAIN + " " + NOT_SAVED)
                password = await self._stored_password(saved)
                if not password:
                    return again(400, errors={"password": PASSWORD_NEEDED},
                                 error=PASSWORD_NEEDED + " " + NOT_SAVED)
            result = await self._live_check(session, self._ip(request), params, password, who=session.userid,
                                            groups=candidate.web.admin_groups, users=candidate.web.admin_users)
            del password
            if not result.ok:
                status = 503 if result.busy else 429 if result.detail == "throttled" else 400
                where = {result.field: result.text} if result.field in (*page.keys, "password") else {}
                return again(status, errors=where, error=result.text + " " + NOT_SAVED)
            admins, notes = result.admin_list, result.notes
            if not admins:
                return again(400, error=NOBODY, admins=admins, notes=notes)
            if action == "test":
                session.flash.append(("ok", result.text + " " + plural(
                    "{count} account could log in to the configuration site. Nothing was saved.",
                    "{count} accounts could log in to the configuration site. Nothing was saved.",
                    len(admins)).format(count=len(admins))))
                return again(200, admins=admins, notes=notes, errors={})
            if not self._still_admin(session, admins):
                lockout = LOCKOUT_AFTER.format(user=session.userid)
        elif any(k in changes for k in ADMIN_KEYS):
            read = await self._read_admins(session, candidate)
            if isinstance(read, str):
                return again(400 if read != READ_BUSY else 503, error=read)
            admins, notes = list(read), [admin_note(n) for n in read.notes]
            if not admins:
                return again(400, error=NOBODY, admins=admins, notes=notes)
            if not self._still_admin(session, admins) and form.get("confirm_lockout") != "1":
                return again(200, error=LOCKOUT.format(user=session.userid), admins=admins, notes=notes,
                             confirm_lockout=True)

        secrets = {CUCM_PASSWORD: typed} if typed else None
        written = await asyncio.to_thread(self._write_settings, page, str(form.get("digest") or ""), changes, secrets,
                                          session.userid)
        if written is None:
            return again(500, error="The settings could not be saved (database)." + " " + NOT_SAVED)
        if not written:
            fresh = await asyncio.to_thread(load_saved, self.state)
            return self._settings_page(session, page, fresh, 409, typed=bool(typed),
                                       error=CHANGED_MEANWHILE.format(by=_changed_by(page, fresh)))
        log.info("%s saved “%s”: %s", session.userid, page.title,
                 "; ".join([*(_log_value(k, v) for k, v in changes.items()), *(["a new AXL password"] if typed else [])]))
        if changes:
            succeeded(session.flash, UPDATE, SAVED.format(count=len(changes)))
        if typed:
            succeeded(session.flash, UPDATE, PASSWORD_SAVED)
        if admins is not None:
            session.flash.append(("info", admins_can_log_in(len(admins))))
        if lockout:
            session.flash.append(("warning", lockout))
        return self._redirect(page.path)

    def _write_settings(self, page: Page, shown_digest: str, changes: dict[str, Any], secrets: dict | None,
                        by: str) -> bool | None:
        """Write, unless the page's settings changed since the check (False), in one worker
        thread right after reading them again. None: the database refused."""
        store = self.state.store
        try:
            current = fields.digest(store.settings(), page.keys,
                                    store.secret_info(CUCM_PASSWORD) if page.password else None)
            if current != shown_digest:
                return False
            store.set_settings(changes, by, secrets)
        except (StoreError, sqlite3.Error) as exc:
            log.error("%s: saving “%s” failed: %s", by, page.title, exc)
            return None
        return True

    async def _stored_password(self, saved: Saved) -> str | None:
        from ciscopdm import cli  # noqa: PLC0415

        if not saved.password_origin:
            return None
        try:
            return await asyncio.to_thread(cli.cucm_password, saved.cfg, self.state.store)
        except Exception:  # noqa: BLE001 - not readable now: it must be typed
            return None

    @staticmethod
    def _still_admin(session: Session, admins) -> bool:
        return any(a.key == session.userid.casefold() and a.kind == session.kind for a in admins)

    async def _read_admins(self, session: Session, candidate: Config):
        """Who would be an admin with the candidate's groups and accounts, read now with the
        service's own AXL account. The admin list, or what to say instead."""
        axl = self.state.axl
        if axl is None:
            return NO_AXL

        async def read():
            try:
                return await load_admins(axl, candidate.web.admin_groups, candidate.web.admin_users)
            except Exception as exc:  # said on the page; the job keeps reading the saved groups
                log.warning("%s: reading the admin groups to save failed: %s", session.userid, exc)
                return explain(exc, "admins", params_of(self.state.cfg)).text + " " + NOT_SAVED

        found = await self._bounded(session, read(), busy=None)
        return READ_BUSY if found is None else found

    async def settings_restart(self, request: Request) -> Response:
        """“Restart Cisco PDM to Apply”: Cisco PDM stops and systemd starts it again
        with the saved settings. Everyone is logged out (sessions live in memory)."""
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
        from ciscopdm.web.views import COOKIE  # noqa: PLC0415 - views imports this module

        self.sessions.end(session.id)  # as every session, at the restart
        response = self._render("restart.html", None, title="Restarting Cisco PDM",
                                at=datetime.now(UTC).isoformat())
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response
