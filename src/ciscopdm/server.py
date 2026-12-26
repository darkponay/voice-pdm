"""The running service: data kept in memory, refreshed in the background, served over HTTP.

Background jobs (each keeps the last good data if a refresh fails; if CUCM refuses
its password, the jobs pause and soap.AuthGuard tries one request again every
35 minutes, so the account is never locked by Cisco PDM):
- settings:      what cisco-apps shares with the applications of this host: CUCM's address,
                 account and certificate, and the time zone. The last ones are kept in the
                 database: the phones do not need cisco-apps, a restart of Cisco PDM either
- inventory:     phones, lines, users and the phones' User Locales (their screens'
                 language) from AXL                       (cucm.inventory_refresh_seconds)
- registrations: phones' IPs from RisPort70              (cucm.registration_refresh_seconds)
- services:      the CUCM IP Phone Services of the additional directories, and the
                 phones subscribed to them                (cucm.inventory_refresh_seconds)
- sources:       what generated sources are built from (cucm/catalog.py): the
                 partitions and LDAP directories, and the lines and users only
                 when a generated source needs them      (cucm.inventory_refresh_seconds)
- stalwart (servers): the Stalwart servers set on the config page, every 5 s: their jobs
                 start, restart and stop as they are added, changed and removed
- stalwart <name>: the address books shared with Cisco PDM on that Stalwart server,
                 and the “Stalwart Address Book” sources read from them (stalwart/sync.py;
                 its reading interval). A refused login pauses it for an hour; it
                 never makes the service "not ready": phones work without Stalwart.
- index:         directories and contacts from the database, reloaded when they change (every 5 s)
- line services: the job that writes the line services' plan to CUCM (cucm/linejob.py), on its
                 own loop (phones.line_sync_minutes between passes, 10 by default), once the
                 inventory was read. Stopped after install until an admin clicks Start
                 Processing on System > Directory Sync Jobs
                 (Activate Selected: one pass now, the job started or not); at service start a
                 Started job comes up Stopped when its database moved or it has not run for 24
                 hours. It never makes the service "not ready": phones work without it.

Phone requests only read this in-memory data, so they never wait for CUCM
(except one rate-limited RisPort query when a phone's IP does not match).
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

from ciscoapps_client import CiscoApps, Settings
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from ciscopdm.config import Config, StalwartConfig
from ciscopdm.cucm import linejob, soap
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.catalog import Catalog, load_catalog
from ciscopdm.cucm.lineapply import lock_path
from ciscopdm.sources.generated import SettingsError, build_source
from ciscopdm.cucm.inventory import EM_LOGINS_SQL, Device, Inventory, Line, load_inventory
from ciscopdm.cucm.registrations import RegistrationCache
from ciscopdm.cucm.risport import RisClient
from ciscopdm.cucm.services import PhoneServices, load_services
from ciscopdm.filelock import FileLock, LockTaken
from ciscopdm.phone.index import DirectoryIndex, build_index, merge_sources
from ciscopdm.phone.texts import screen_language
from ciscopdm.phone.views import PhoneViews
from ciscopdm.secrets import SecretRefused
from ciscopdm.shared import APP, kept_settings, usable
from ciscopdm.stalwart.client import JmapClient
from ciscopdm.stalwart.sync import StalwartSync, mark_unconfigured, pause_file
from ciscopdm.store import LINE_BY_INSTALL, LineJob, Store

if TYPE_CHECKING:
    from ciscopdm.web.views import AdminViews

log = logging.getLogger(__name__)

INDEX_CHECK_SECONDS = 5
RESTART_EXIT = 75  # the exit status of a restart asked for by the config page (systemd restarts it)
STALWART_CHECK_SECONDS = 5  # the servers set on the config page: read this often
RETRY_SECONDS = 30
SERVICES_RELOAD_SECONDS = 10  # at most one on-demand read of the phone services this often (a page's “Refresh”)
SOURCES_WAKE_SECONDS = 60  # “Read CUCM Again”: the sources job runs again at most this often on demand
# A phone refused for an additional directory makes Cisco PDM read CUCM's subscriptions again
# (it may have been subscribed a moment ago), at most this often, waiting this long at most.
RECHECK_SECONDS = 60
RECHECK_WAIT_SECONDS = 5.0
# Who is logged in where (Extension Mobility) is read again on demand (fresh_em_logins). For
# the phone screens' language warning: when older than this, at most this often.
EM_FRESH_SECONDS = 60
# For the line-directory gate (PhoneViews: a phone asks for a number its lines do not have, or its
# logins read since the inventory disagree with it): when older than this, at most this often.
# The logins then decide the phone's lines (the line directories it may open), so a gate that could not read
# them recently enough asks the phone to try again (CUCM unreachable: says so) rather than
# deciding on old data.
GATE_EM_MAX_AGE_SECONDS = 5
GATE_EM_EVERY_SECONDS = 5
# A generated source's “Note”.
EMPTY_KEPT = ("The source no longer gives any entry: the previous entries are kept. Check its definition in "
              "CUCM and in Cisco PDM (to empty it, delete it).")
CHANGES_LOGGED = 20  # numbers listed in the log when a generated source changes


def _notes_message(notes) -> str | None:
    """What a generated source says after a good build: its notes, as one text."""
    if not notes:
        return None
    return " ".join(notes)


class State:
    def __init__(
        self,
        cfg: Config,
        *,
        store: Store,
        apps: CiscoApps | None = None,
        axl: AxlClient | None = None,
        ris: RisClient | None = None,
        registrations: RegistrationCache | None = None,
        stalwart_client: Callable[[StalwartConfig], JmapClient] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.apps = apps if apps is not None else CiscoApps(APP)
        self.shared = kept_settings(store)  # CUCM's address and account, and the time zone (take_settings)
        self.axl = axl  # None: CUCM is not set up yet in cisco-apps, and only the index job runs
        self.ris = ris
        self._new_login = asyncio.Event()  # set, and replaced, when cisco-apps gives another password for CUCM
        self.started_at = time.time()  # when this service started (a write settled at start: its Submit Date Time)
        self.registrations = registrations or RegistrationCache(
            ris,
            expressway_ips=cfg.phones.expressway_ips,
            mra_policy=cfg.phones.mra_policy,
            max_age=cfg.cucm.registration_max_age_seconds,
        )
        # How many inventories were set so far: tells consecutive reads of CUCM apart (PhoneViews'
        # language warning). Set through the `inventory` property, as everything sets it.
        self.inventory_reads = 0
        self._inventory: Inventory | None = None
        self.registrations_loaded = False
        self.index = DirectoryIndex()
        self.jobs: dict[str, dict[str, object]] = {}
        self.services: PhoneServices | None = None
        self.catalog: Catalog | None = None
        self._catalog_lock = asyncio.Lock()
        self._sources_wake = asyncio.Event()  # the sources job runs now (a source saved, “Read CUCM Again”)
        self._sources_ran_at = -float("inf")
        self._services_lock = asyncio.Lock()
        self._services_tried_at = -float("inf")
        self._services_error: Exception | None = None  # of the last read attempt, job or on demand
        self._recheck_at = -float("inf")  # the last re-read a refused phone started (monotonic)
        self._recheck: asyncio.Task | None = None
        # Extension Mobility logins (phone key -> profile) read again since the inventory (on a
        # refusal, by the line gate, for the language warning), and when it started (time.time(),
        # for display). Which is newer, these or the inventory's, goes by the order the reads began
        # (a number from _next_epoch: a step of the wall clock changes nothing); how old they are,
        # by the monotonic clock: for these, when their read ended.
        self._em_logins: dict[str, str] | None = None
        self._em_logins_at = -float("inf")
        self._em_logins_mono = -float("inf")
        self._em_logins_seq = 0
        self._epoch = 0
        self._inventory_epoch = 0
        self._em_read_failed = False  # the last read of the logins failed
        self._inventory_em_mono = -float("inf")  # when the inventory read the logins (monotonic)
        self._em_read: asyncio.Task | None = None  # a read of the logins (fresh_em_logins)
        self._em_read_started = -float("inf")  # (monotonic)
        # One write to CUCM at a time (publishing an additional directory's service, and each write of
        # the line services job): two admins clicking “Publish to CUCM” together must not create two
        # services, and a Publish waits for one of the job's writes at most, never a whole pass.
        self.cucm_write_lock = asyncio.Lock()
        # The Stalwart servers set on the config page and their books (reload_stalwart); None
        # without a way to build their clients (`stalwart_client`, given by the service and the CLI).
        self.stalwart: StalwartSync | None = None
        if stalwart_client is not None:
            self.stalwart = StalwartSync(store, (), stalwart_client, region=cfg.general.default_region,
                                         outside_prefix=cfg.phones.outside_prefix,
                                         pause=pause_file(cfg.database.path))
        self._stalwart_jobs: dict[str, asyncio.Task] = {}
        self._stalwart_names: frozenset[str] | None = None  # the servers the sources were last checked against
        self._stalwart_lock = asyncio.Lock()  # one reload at a time: never older rows over newer ones
        # A restart asked for by the config page (its own settings changed), or needed by another CUCM
        # publisher (take_settings): serve() then exits with RESTART_EXIT, and systemd starts the
        # service again with the new settings.
        self.restart_requested = False
        self.on_restart: Callable[[], None] | None = None  # set by serve(): stops the HTTP server
        self._group: asyncio.TaskGroup | None = None
        # The line services job (cucm/linejob.py): made on first use, in the running event loop
        # (line_services()); its state as last read from the database (the brake's warning on every
        # admin page, /health).
        self.line_job: linejob.Job | None = None
        self.line_state: LineJob | None = None

    # ----- cisco-apps' settings -------------------------------------------

    async def take_settings(self, settings: Settings) -> None:
        """cisco-apps' settings, at the start and each time they change. A new password, AXL version or
        certificate (Cisco CLM renews it) goes to the two clients between two of their requests: nothing
        stops. Another publisher is another cluster: nothing read from the one before may be used any
        more, nor written to it, so Cisco PDM restarts; so it does when CUCM was just set up. Called
        again after an error: self.shared, what the next call compares with, is the last thing to change."""
        if not settings.publisher:  # cisco-apps has no CUCM yet: nothing to use, nothing known to forget
            log.warning("CUCM is not set up yet in cisco-apps")
            return
        old, tls = self.shared, settings.tls_context()  # a certificate that cannot be read is never kept
        before = old.publisher or await asyncio.to_thread(self.store.old_publisher)
        other = settings.publisher.casefold() != before.casefold()
        if before and other:
            await asyncio.to_thread(self._leave_cluster, before)
        await asyncio.to_thread(self.store.keep_shared_settings, settings.dump())
        log.info("cisco-apps' settings: CUCM publisher %s, account %s, time zone %s", settings.publisher,
                 settings.api_user or "not given", settings.timezone or "the server's")
        if not usable(settings):
            log.error("cisco-apps gives no account for reading CUCM: is cucm_password = true in this product's file "
                      "(/etc/cisco-apps.d/%s.toml)?", APP)
        if other or usable(settings) != (self.axl is not None):
            self.shared = settings
            if not self.request_restart("CUCM's publisher or account changed in cisco-apps"):
                log.error("restart Cisco PDM to read CUCM with cisco-apps' new settings")
            return
        login = (settings.api_user, settings.password) != (old.api_user, old.password)
        connection = (settings.axl_version, settings.ca_pem, settings.renewed_pem)
        if self.axl is None or self.ris is None or (
                not login and connection == (old.axl_version, old.ca_pem, old.renewed_pem)):
            self.shared = settings
            return
        guard = soap.AuthGuard() if login else None
        await self.axl.reconnect(settings.api_user, settings.password, version=settings.axl_version, verify=tls,
                                 guard=guard)
        await self.ris.reconnect(settings.api_user, settings.password, verify=tls, guard=guard)
        self.shared = settings
        if login:  # the jobs that wait since a refusal try it now
            self._new_login.set()
            self._new_login = asyncio.Event()

    def _leave_cluster(self, publisher: str) -> None:
        """What was set for the cluster of `publisher` and must not go to another one: the RisPort70 nodes (they
        would get the new cluster's password), and the directory sync job's Start (it would write there)."""
        if "cucm.risport_nodes" in self.store.setting_info():
            self.store.set_settings({"cucm.risport_nodes": None}, "cisco-apps")
            log.warning("another CUCM publisher: the RisPort70 nodes set for %s are forgotten", publisher)
        if self.store.line_job_runs():
            self.store.stop_line_job(LINE_BY_INSTALL, linejob.OTHER_CUCM)
            log.warning("line services: stopped by %s: %s: an admin starts it again on System > Directory Sync Jobs",
                        LINE_BY_INSTALL, linejob.OTHER_CUCM)

    # ----- loaders ------------------------------------------------------

    def _next_epoch(self) -> int:
        """The next number in the order reads of who is logged in where began (inventory or logins)."""
        self._epoch += 1
        return self._epoch

    async def load_inventory(self) -> None:
        epoch, started = self._next_epoch(), time.monotonic()
        self.inventory = await load_inventory(self.axl, self.cfg.general.default_region)
        self._inventory_epoch, self._inventory_em_mono = epoch, started  # it read the logins after that

    async def load_registrations(self) -> None:
        if self.inventory is not None:
            await self.registrations.refresh(d.name for d in self.inventory.devices.values())
            self.registrations_loaded = True

    def cucm_retry_at(self) -> float | None:
        """While CUCM refuses Cisco PDM's own password: when one request will try
        again (time.time() scale). None when CUCM accepts it."""
        retry_in = getattr(self.axl, "auth_retry_in", lambda: None)()
        return None if retry_in is None else time.time() + retry_in

    async def load_catalog(self, *, lines: bool = False, users: bool = False) -> Catalog:
        """Read what generated sources are built from. The picking lists always; the
        lines and users only when a source needs them (a few pages of AXL each), or when
        asked (`lines`, `users`: a preview before any such source exists)."""
        async with self._catalog_lock:
            kinds = await asyncio.to_thread(self.store.source_kinds)
            need_users = users or "cucm_users" in kinds
            need_lines = lines or need_users or "cucm_lines" in kinds  # users: their lines, and {dn}
            self.catalog = await load_catalog(self.axl, need_lines=need_lines, need_users=need_users)
            return self.catalog

    async def refresh_sources(self) -> None:
        """The "sources" job: read the catalog, then compute every generated source. If
        the read fails, nothing is recomputed: every source keeps its entries, and is in
        error until CUCM can be read again. A source added meanwhile is computed by its
        own save (and by the next run)."""
        sources = await asyncio.to_thread(self.store.generated_sources)
        try:
            catalog = await self.load_catalog(lines=any(s.kind == "cucm_lines" for s in sources),
                                              users=any(s.kind == "cucm_users" for s in sources))
        except Exception as exc:
            reason = (str(exc) or type(exc).__name__)[:300]
            message = "CUCM could not be read ({reason}): the previous entries are kept.".format(reason=reason)
            for source in sources:
                await asyncio.to_thread(
                    self.store.sync_contacts, source.id, None, status="error", message=message,
                )
            raise
        self._sources_ran_at = time.monotonic()
        for listed in sources:
            source = await asyncio.to_thread(self.store.source, listed.id)  # as saved now
            if source is not None:
                await asyncio.to_thread(self.sync_source, source, catalog)

    def wake_sources(self) -> bool:
        """Run the sources job now (“Read CUCM Again”), at most once every
        SOURCES_WAKE_SECONDS. False when it ran less than that ago."""
        if time.monotonic() - self._sources_ran_at < SOURCES_WAKE_SECONDS:
            return False
        self._sources_wake.set()
        return True

    def sync_source(self, source, catalog: Catalog) -> bool | None:
        """Compute one generated source from the catalog and store the result (in a worker
        thread). Returns whether its entries changed (None: the source is gone).
        - A definition this code cannot read: no entries, and a note.
        - Entries that cannot be computed now (a partition CUCM no longer has...), or a
          source that would suddenly give nothing: the previous entries stay, the
          source is in error and says why. Cisco PDM never empties a directory because
          CUCM gave an odd answer."""
        region, phones, settings = self.cfg.general.default_region, self.cfg.phones, source.settings
        try:
            built = build_source(source.kind, settings, catalog, region, dial_format=phones.dial_format,
                                 outside_prefix=phones.outside_prefix)
        except SettingsError as exc:
            return self.store.sync_contacts(source.id, [], status="error", message=exc.message, built_from=settings)
        if built.contacts is None:
            return self.store.sync_contacts(source.id, None, status="error", message=built.error,
                                            built_from=settings)
        if not built.contacts and source.contacts:
            return self.store.sync_contacts(source.id, None, status="error", message=EMPTY_KEPT,
                                            built_from=settings)
        before = self.store.source_numbers(source.id)
        changed = self.store.sync_contacts(source.id, built.contacts, status="ok", message=_notes_message(built.notes),
                                           built_from=settings)
        if changed:
            after = {c.number for c in built.contacts}
            added, removed = sorted(after - before), sorted(before - after)
            log.info("%s source %d (%s): %d entries, %d number(s) added %s, %d removed %s", source.number, source.id,
                     source.label, len(built.contacts), len(added), added[:CHANGES_LOGGED], len(removed),
                     removed[:CHANGES_LOGGED])
        return changed

    async def load_services(self) -> PhoneServices:
        """Read the additional directories' CUCM IP Phone Services and their subscriptions
        (one read at a time; also right before and after a write to CUCM). Errors
        keep the last good data."""
        async with self._services_lock:
            try:
                self.services = await load_services(self.axl)
                self._services_error = None
            except Exception as exc:
                self._services_error = exc
                raise
            finally:
                self._services_tried_at = time.monotonic()
            return self.services

    def services_age(self) -> float | None:
        """Seconds since the phone services were read, None if never."""
        return None if self.services is None else time.monotonic() - self.services.loaded_at

    def shared_access(self, key: str, device: str) -> str:
        """May `device` (the Extension Mobility profile during a login) open additional
        directory `key`? "ok"; "refused": not subscribed in CUCM; "starting": the
        subscriptions were never read; "stale": not read for
        cucm.registration_max_age_seconds (fail closed, like the registration check).
        Always "ok" with phones.check_subscriptions off."""
        if not self.cfg.phones.check_subscriptions:
            return "ok"
        services = self.services
        if services is None:
            return "starting"
        if time.monotonic() - services.loaded_at > self.cfg.cucm.registration_max_age_seconds:
            return "stale"
        return "ok" if services.allows(key, device) else "refused"

    @property
    def inventory(self) -> Inventory | None:
        """CUCM's phones, lines and users as Cisco PDM last read them (None before the first read)."""
        return self._inventory

    @inventory.setter
    def inventory(self, value: Inventory | None) -> None:
        self._inventory = value
        self.inventory_reads += 1
        read_at = getattr(value, "em_read_at", None)
        if read_at is not None:  # newer than every read begun so far (load_inventory says better)
            self._inventory_epoch = self._next_epoch()
            self._inventory_em_mono = time.monotonic() - max(0.0, time.time() - read_at)

    def phone_language(self, device_name: str) -> tuple[str, str | None, str | None]:
        """The language of a phone's screens: its CUCM User Locale's (Inventory.user_locale,
        as Cisco PDM last read CUCM), when Cisco PDM has texts in it; else the Default Screen
        Language (phones.language), also before the first inventory read. With that locale
        and where it comes from (None, None: none known). The phone's own Accept-Language
        never decides (PhoneViews only logs it)."""
        inventory = self.inventory
        locale, source = inventory.user_locale(device_name) if inventory is not None else (None, None)
        return screen_language(locale, self.cfg.phones.language), locale, source

    def em_profile(self, device_name: str, device: Device | None) -> str | None:
        """The Extension Mobility profile logged in on the phone now (None: nobody): from
        the logins read again since the inventory (_em_logins) when they are newer."""
        inventory = self.inventory
        if self._em_logins is not None and (inventory is None or self._em_logins_seq > self._inventory_epoch):
            return self._em_logins.get(device_name.upper())
        return device.em_profile if device is not None and device.em_user else None

    def current_lines(self, device_name: str, device: Device) -> tuple[Line, ...]:
        """The lines a phone has now, in button order, with the newest Extension Mobility logins:
        the inventory's when they agree with it (em_agrees), else the profile logged in since
        (its lines as the inventory read them), else, logged out since, the phone's own."""
        inventory = self.inventory
        if inventory is None or self.em_agrees(device_name, device):
            return device.lines
        profile = self.em_profile(device_name, device)
        if profile:
            return inventory.holder_lines(profile, "profile")
        return inventory.holder_lines(device.name, "phone")

    async def recheck_services(self) -> None:
        """A phone was refused: read the subscriptions, and who is logged in where, again
        now, in case CUCM subscribed it (or a user logged in or out on it) since the last
        read. At most one re-read every RECHECK_SECONDS (phones that are refused meanwhile
        wait for the running one); the phone waits RECHECK_WAIT_SECONDS at most, and the
        read goes on in the background."""
        if self.axl is None:
            return
        running = self._recheck is not None and not self._recheck.done()
        if not running:
            if time.monotonic() - self._recheck_at < RECHECK_SECONDS:
                return
            self._recheck_at = time.monotonic()
            self._recheck = asyncio.create_task(self._recheck_cucm())
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(self._recheck), RECHECK_WAIT_SECONDS)

    def em_read_at(self) -> float:
        """When who is logged in where (Extension Mobility) was last read (time.time())."""
        inventory = self.inventory
        return max(inventory.em_read_at if inventory is not None else -float("inf"), self._em_logins_at)

    def em_age(self) -> float:
        """Seconds since who is logged in where was last read (the inventory's read, or since the end
        of a read since: a slow read is fresh when it lands), on the monotonic clock; infinite
        before any read."""
        return time.monotonic() - max(self._inventory_em_mono, self._em_logins_mono)

    def em_agrees(self, device_name: str, device: Device | None) -> bool:
        """Do the newest Extension Mobility logins say the same as the inventory for this
        phone (nobody, or the same profile)? Only then is the inventory's login on the phone
        current: its lines (current_lines: the line directories it may open) and
        the User Locale it gives (the language warning, phone/views.py)."""
        inventory = self.inventory
        if (device is None or self._em_logins is None or inventory is None
                or self._em_logins_seq <= self._inventory_epoch):
            return True  # the inventory's logins are the newest
        now = self._em_logins.get(device_name.upper())  # None: nobody logged in
        if bool(device.em_user) != (now is not None):
            return False  # logged in or out since the inventory was read
        then = (device.em_profile or "").casefold() if device.em_user else ""
        return not then or not now or then == now.casefold()  # the same profile, when both name one

    async def fresh_em_logins(self, max_age: float = EM_FRESH_SECONDS, every: float = EM_FRESH_SECONDS) -> None:
        """Read who is logged in where (Extension Mobility) again when that is older than
        `max_age` seconds: before the language warning trusts the inventory's login on a phone
        (the defaults), and before the line-directory gate refuses a number a profile has
        (GATE_EM_*: PhoneViews._line_now). One read at a time, at most one every `every`
        seconds; the phone waits RECHECK_WAIT_SECONDS at most, the read goes on in the
        background. Errors keep the last data."""
        if self.axl is None or self.em_age() < max_age:
            return
        if self._em_read is None or self._em_read.done():
            if time.monotonic() - self._em_read_started < every:
                return
            self._em_read_started = time.monotonic()
            self._em_read = asyncio.create_task(self._read_em_logins())
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(self._em_read), RECHECK_WAIT_SECONDS)

    async def gate_em_logins(self) -> str:
        """fresh_em_logins for the line-directory gate (GATE_EM_*: PhoneViews). "fresh": the logins
        Cisco PDM has now were read at most GATE_EM_MAX_AGE_SECONDS ago; "unavailable": they could
        not be read (the last read failed, or CUCM refused the password and Cisco PDM waits before
        trying it again); "retry": the read was not made in time (rate limit, slow). Without a
        CUCM client (not set up yet) the inventory is all there is: "fresh"."""
        if self.axl is None:
            return "fresh"
        await self.fresh_em_logins(GATE_EM_MAX_AGE_SECONDS, GATE_EM_EVERY_SECONDS)
        if self.em_age() <= GATE_EM_MAX_AGE_SECONDS:
            return "fresh"
        refused = getattr(self.axl, "auth_retry_in", None)
        if self._em_read_failed or (refused is not None and refused()):
            return "unavailable"
        return "retry"

    async def _recheck_cucm(self) -> None:
        await self.reload_services()
        await self._read_em_logins()

    async def _read_em_logins(self) -> None:
        started, seq = time.time(), self._next_epoch()
        try:
            rows = await self.axl.sql_all(EM_LOGINS_SQL, key="pkid")
        except Exception as exc:  # the inventory's logins still count
            log.warning("re-reading the Extension Mobility logins failed: %s", exc)
            self._em_read_failed = True
            return
        self._em_read_failed = False
        if seq <= self._em_logins_seq:
            return  # a read that started later has ended first: its logins are the newer
        self._em_logins = {r["devicename"].upper(): r.get("profilename") or "" for r in rows if r.get("devicename")}
        self._em_logins_at, self._em_logins_mono, self._em_logins_seq = started, time.monotonic(), seq

    async def reload_services(self) -> Exception | None:
        """Read the phone services again now (a directory page's “Refresh”). A read
        already running (the job's or another click's) is waited for and its result
        used; a read attempted less than SERVICES_RELOAD_SECONDS ago is not repeated.
        Returns the error of the read used, if it failed (the last good data is kept)."""
        if self.axl is None:
            return None
        arrived = time.monotonic()
        async with self._services_lock:
            if self._services_tried_at >= arrived:  # a read ended while this caller waited
                return self._services_error
            if time.monotonic() - self._services_tried_at < SERVICES_RELOAD_SECONDS:
                return self._services_error
            try:
                self.services = await load_services(self.axl)
                self._services_error = None
            except Exception as exc:
                log.warning("services: reading them again failed: %s", exc)
                self._services_error = exc
            finally:
                self._services_tried_at = time.monotonic()
        return self._services_error

    async def load_index(self, force: bool = False) -> None:
        version = await asyncio.to_thread(self.store.data_version)
        if not force and version == self.index.version:
            return
        self.index = await asyncio.to_thread(self._build_index)  # keeps the event loop free
        log.info("directory index loaded: %d directories", len(self.index.entries))

    def _build_index(self) -> DirectoryIndex:
        version, labels, rows, sorts = self.store.snapshot()
        contacts = {number: merge_sources(found) for number, found in rows.items()}
        # Read after: an additional directory deleted in between is in both, and stays served
        # until the next rebuild (seconds) rather than refused (keys are never reused).
        gone = self.store.gone_shared()
        return build_index(
            labels,
            contacts,
            dial_format=self.cfg.phones.dial_format,
            outside_prefix=self.cfg.phones.outside_prefix,
            region=self.cfg.general.default_region,
            version=version,
            gone=gone,
            sorts=sorts,
        )

    async def reload_stalwart(self) -> None:
        """The "stalwart (servers)" job: follow the Stalwart servers set on the config page.
        Their jobs start, restart (a new reading interval) and stop with them; when the set
        of servers changes, the sources of a server that is gone say so (mark_unconfigured)."""
        if self.stalwart is None:
            return
        async with self._stalwart_lock:
            await self._reload_stalwart()

    async def _reload_stalwart(self) -> None:
        rows = await asyncio.to_thread(self.store.stalwart_servers)
        # What tells a new app password: when it was saved, and a digest of it (two saved within
        # the same second differ too). The digest stays in memory, never logged.
        marks = {}
        for row in rows:
            value = await asyncio.to_thread(self.store.secret, row.config.secret)
            marks[row.config.name] = None if value is None else (
                f"{row.password_set_at}|{hashlib.sha256(value.encode()).hexdigest()[:16]}")
        added, retimed, removed = await self.stalwart.reconcile([r.config for r in rows], marks)
        for name in removed | retimed:
            task = self._stalwart_jobs.pop(name, None)
            if task is not None:
                task.cancel()
            if name in removed:
                self.jobs.pop(f"stalwart {name}", None)
                log.info("stalwart %s: removed on the config page: its job stopped", name)
        for name in added | retimed:
            self._start_stalwart_job(name)
        names = frozenset(self.stalwart.servers)
        if names != self._stalwart_names:
            await asyncio.to_thread(mark_unconfigured, self.store, names)
            self._stalwart_names = names

    def _start_stalwart_job(self, name: str) -> None:
        old = self._stalwart_jobs.pop(name, None)
        if old is not None:  # never two jobs for one server
            old.cancel()
        server = self.stalwart.servers[name]
        job = self._every(f"stalwart {name}", server.cfg.refresh_seconds, functools.partial(self.stalwart.refresh, name),
                          wake=server.wake, wake_paused=True)
        self._stalwart_jobs[name] = self._group.create_task(job) if self._group is not None else asyncio.ensure_future(job)

    # ----- the line services job (cucm/linejob.py; the design notes, 3.17 to 3.19) -----

    def line_services(self) -> linejob.Job:
        """The line services job, made on first use: by run(), or by a Start or a Stop on the page,
        so always in the running event loop (its events, and its RisPort budget's waits, belong to
        it). It is given the service's AXL and RisPort clients, the running config (N is
        phones.line_writes_per_day as the service started with it: a value saved and not applied
        yet is not used), cucm_write_lock (an admin's Publish waits for one of its writes at most),
        load_services (a fresh read, which also refreshes the admin pages), the registration cache
        ("RisPort contradicts itself"), cucm_paused() and when the service started. Its interval
        between passes is phones.line_sync_minutes as the service started with it too."""
        if self.line_job is None:
            self.line_job = linejob.Job(
                axl=self.axl, ris=self.ris, store=self.store, cfg=self.cfg, write_lock=self.cucm_write_lock,
                load_services=self.load_services, registrations=self.registrations, cucm_paused=self.cucm_paused,
                started=self.started_at)
        return self.line_job

    def cucm_paused(self) -> bool:
        """Whether CUCM refuses Cisco PDM's password now (the AuthGuard waits before it tries it
        again), or a CUCM job is paused or stopped for it: the line services job brakes at its next
        pass, and Start is refused. Stalwart's jobs do not count."""
        if self.cucm_retry_at() is not None:
            return True
        return any(info.get("paused") or info.get("stopped") for name, info in self.jobs.items()
                   if not name.startswith("stalwart "))

    def line_installation(self) -> str:
        """This installation, as a Start stores it and service start checks it (linejob.installation)."""
        return linejob.installation(self.store.path)

    async def load_line_job(self) -> None:
        """At service start, before any job runs (3.18): a Started job whose installation is not
        this one (its database copied to another host, container or path) or whose loop has not
        turned for HEARTBEAT_MAX_SECONDS (a backup restored days later, a service down that long)
        comes up Stopped, by "install", with why; a pass the last run of the service did not end,
        and its next pass's time, are no longer shown (the heartbeat stays as it was); then the
        state is loaded (line_state). A state that cannot be checked brakes the job in this process:
        it fails closed. The in-flight record a restart left is the loop's: counted when a crash
        left it (Job.note_restart), then settled whatever the job's state, before any pass
        (Job._settle_at_start): not here, which runs before the jobs (its RisPort wait would delay
        the service's start)."""
        job = self.line_services()
        try:
            state = await asyncio.to_thread(self.store.line_job)
            problem = linejob.install_problem(state, installation=self.line_installation(), now=time.time())
            if problem is not None:
                await asyncio.to_thread(self.store.stop_line_job, LINE_BY_INSTALL, problem)
                log.warning(
                    "line services: stopped by %s: %s: an admin starts it again on System > Directory Sync Jobs",
                    LINE_BY_INSTALL, problem)
            if state.running_since is not None or state.next_pass_at is not None:
                await asyncio.to_thread(self.store.line_pass_ended, None, state.heartbeat)
            if state.run_once_at is not None:  # a pass an admin asked of the process that stopped: not run now
                await asyncio.to_thread(self.store.end_line_once)
            self.line_state = await asyncio.to_thread(self.store.line_job)
        except Exception as exc:
            await job.brake(f"the directory sync job's state could not be checked at service start "
                            f"({type(exc).__name__}): see the journal, then Start")

    async def reload_line_state(self) -> LineJob | None:
        """The job's state read again from the database (/health, a Start, a Stop); one that cannot
        be read keeps the last one read."""
        try:
            self.line_state = await asyncio.to_thread(self.store.line_job)
        except Exception as exc:
            log.warning("line services: the job's state could not be read (%s)", type(exc).__name__)
        return self.line_state

    def line_start_refusal(self, *, run: bool = False) -> str | None:
        """Why Start Processing (or, with `run`, Activate Selected: one pass now) would be refused
        now (3.18, 3.19), else None: no AXL or RisPort, or no web.phone_base_url; a
        CUCM job paused or stopped (a refused password); a pass still running, one ending after a
        Stop included (asked of the job in this process first: the file lock is then its own); a
        command-line run holding the file lock (or a lock that cannot be told free).
        start_line_job and run_line_job_now ask it."""
        job = self.line_services()
        texts = ((linejob.RUN_NO_CUCM, linejob.RUN_NO_BASE_URL, linejob.RUN_PAUSED, linejob.RUN_CLI) if run else
                 (linejob.START_NO_CUCM, linejob.START_NO_BASE_URL, linejob.START_PAUSED, linejob.START_CLI))
        no_cucm, no_base_url, paused, cli = texts
        if self.axl is None or self.ris is None:
            return no_cucm
        if not self.cfg.web.phone_base_url:
            return no_base_url
        if self.cucm_paused():
            return paused
        if job.running:
            after = f"after {job.writing}" if job.writing else "in a moment"
            if run:
                return f"the pass in progress ends {after}: no other pass was run"
            return f"the pass in progress ends {after}: Start again in a moment"
        lock = FileLock(lock_path(self.store.path))
        try:
            lock.acquire()
        except LockTaken:
            return cli
        except OSError as exc:
            return (f"cannot tell whether a command-line run is writing ({type(exc).__name__}): "
                    + ("no pass was run" if run else "the job was not started"))
        lock.release()
        return None

    async def start_line_job(self, by: str) -> str | None:
        """An admin's Start Processing (3.18, 3.19; one click, as CUCM's): None once the job is
        started, else why not (line_start_refusal, or a database that could not store it). Under
        the file lock, so that no command-line run begins between the check and the store (they
        take the lock, then read the job's state): Started by `by`, with the time, this
        installation and a heartbeat, every hold until the next Start deleted. Then the job
        resumes in this process: the brake lifted, the removals' sightings and what a chain of
        passes carries forgotten, and its next pass at once. The write log stays (the 60-minute
        spacing counts the writes made before it)."""
        refusal = self.line_start_refusal()
        if refusal is not None:
            return refusal
        job = self.line_services()
        lock = FileLock(lock_path(self.store.path))
        try:
            lock.acquire()
        except LockTaken:
            return linejob.START_CLI
        except OSError as exc:
            return (f"cannot tell whether a command-line run is writing ({type(exc).__name__}): the job was not "
                    "started")
        try:
            await asyncio.to_thread(self.store.start_line_job, by, self.line_installation())
        except Exception as exc:
            log.error("line services: the Start by %s could not be stored (%s)", by, type(exc).__name__)
            return f"the Start could not be stored ({type(exc).__name__}): the job was not started"
        finally:
            lock.release()
        job.resume()
        log.info("line services: started by %s", by)
        self.line_state = None  # a state read before the Start would still show its brake
        await self.reload_line_state()
        return None

    async def run_line_job_now(self, by: str) -> str | None:
        """An admin's Activate Selected (System > Directory Sync Jobs): one pass now, outside the job's
        interval, through the same pass code, limits, holds and brakes. None once asked, else why not
        (nothing is run). While the job is started, its next pass is brought forward; while it is
        stopped, exactly one pass runs and the job stays stopped (store.activate_line_job's
        run_once_at). Refused as Start is (line_start_refusal: a pass running, a command-line run
        writing...), and while a brake holds, or the installation check's stop: Start Processing
        lifts them, once someone read why. Refused too while a Stop of this process is not stored
        (the database still says Started), and while a pass asked before has not ended. Under the
        file lock, as Start, so that no command-line run begins between the checks and the store."""
        refusal = self.line_start_refusal(run=True)
        if refusal is not None:
            return refusal
        job = self.line_services()
        if job.brake_reason is not None:
            return linejob.RUN_BRAKED
        try:
            state = await asyncio.to_thread(self.store.line_job)
        except Exception as exc:
            return f"the job's state cannot be read ({type(exc).__name__}): no pass was run"
        if state.braked:
            return linejob.RUN_BRAKED
        if not state.started and state.reason is not None:
            return linejob.RUN_REASON
        if state.started and job.halted:
            return linejob.RUN_NOT_STORED
        if not state.started and state.run_once_at is not None:
            return linejob.RUN_ASKED
        lock = FileLock(lock_path(self.store.path))
        try:
            lock.acquire()
        except LockTaken:
            return linejob.RUN_CLI
        except OSError as exc:
            return f"cannot tell whether a command-line run is writing ({type(exc).__name__}): no pass was run"
        try:
            once = await asyncio.to_thread(self.store.activate_line_job, by)
        except Exception as exc:
            log.error("line services: the Activate Selected by %s could not be stored (%s)", by, type(exc).__name__)
            return f"the Activate Selected could not be stored ({type(exc).__name__}): no pass was run"
        finally:
            lock.release()
        try:
            job.run_now(by)
        except ValueError:  # a brake came meanwhile: its stop ends the pass asked in the database too
            return linejob.RUN_BRAKED
        log.info("line services: a pass asked now by %s%s", by, " (the job stays stopped)" if once else "")
        await self.reload_line_state()
        return None

    async def stop_line_job(self, by: str) -> str | None:
        """An admin's Stop Processing on the page (3.19): the job stops in this process at once (it
        sees it before its next item and again right before each POST; a write already sent
        finishes, its RisPort wait included), then Stopped by `by` is stored (which also ends a pass
        asked while the job was stopped). None once stored, else why not: the job then stays
        stopped in this process, until Cisco PDM restarts."""
        self.line_services().halt()
        try:
            changed = await asyncio.to_thread(self.store.stop_line_job, by)
        except Exception as exc:
            log.error("line services: the Stop by %s could not be stored (%s): the job is stopped in this process "
                      "only", by, type(exc).__name__)
            return (f"the Stop could not be stored ({type(exc).__name__}): the job is stopped until Cisco PDM "
                    "restarts")
        if changed:
            log.info("line services: stopped by %s", by)
        await self.reload_line_state()
        return None

    def line_brake(self) -> tuple[float | None, str] | None:
        """The brake that holds (3.18), when and why, else None: the job's own in this process
        first (also one that could not be stored), else the one the database keeps (stored before
        a restart of Cisco PDM). An admin's Stop, a stop from the command line and the
        installation check are not brakes: they show no warning."""
        job = self.line_job
        if job is not None and job.brake_reason is not None:
            return job.brake_at, job.brake_reason
        state = self.line_state
        if state is not None and state.braked and state.reason:
            return state.changed_at, state.reason
        return None

    # ----- background jobs ----------------------------------------------

    def request_restart(self, why: str = "settings were changed on the config page") -> bool:
        """Restart the service: it stops serving and exits with RESTART_EXIT; systemd starts it again.
        False when nothing can restart it here."""
        if self.on_restart is None:
            return False
        self.restart_requested = True
        log.warning("restarting: %s", why)
        self.on_restart()
        return True

    async def run(self) -> None:
        """Run the refresh jobs until cancelled. Jobs that need the inventory wait for it.
        While CUCM is not set up in cisco-apps, only the index and cisco-apps' settings, which then
        restart the service (take_settings).

        The line services job is checked first (load_line_job: its installation and heartbeat),
        and its loop starts once the inventory was read, as the registrations job does. It runs
        in this TaskGroup, so the service's shutdown (the lifespan cancels this task) cancels it
        before the store is closed: it marks a write in flight then, with one database write.
        Nothing but a cancellation ever comes out of its loop (Job.run)."""
        if self.axl is not None:
            await self.load_line_job()
        async with asyncio.TaskGroup() as group:
            self._group = group
            group.create_task(self.apps.watch(self.take_settings, self.shared if self.shared.ready else None))
            group.create_task(self._every("index", INDEX_CHECK_SECONDS, self.load_index))
            if self.axl is None:
                log.warning("CUCM is not set up yet in cisco-apps (Cisco Apps Administration > System > CUCM Settings): "
                            "nothing is read, and the phones wait")
                return
            group.create_task(self._every("inventory", self.cfg.cucm.inventory_refresh_seconds, self.load_inventory))
            group.create_task(self._every("services", self.cfg.cucm.inventory_refresh_seconds, self.load_services))
            group.create_task(
                self._every("sources", self.cfg.cucm.inventory_refresh_seconds, self.refresh_sources,
                            wake=self._sources_wake)
            )
            # The Stalwart servers set on the config page, and one job each (a failure is the
            # job's, retried: the phones work without Stalwart).
            if self.stalwart is not None:
                group.create_task(self._every("stalwart (servers)", STALWART_CHECK_SECONDS, self.reload_stalwart))
            while self.inventory is None:
                await asyncio.sleep(0.5)
            group.create_task(
                self._every("registrations", self.cfg.cucm.registration_refresh_seconds, self.load_registrations)
            )
            # Not runnable (no AXL or RisPort, no web.phone_base_url): its loop returns at once.
            group.create_task(self.line_services().run())

    async def _every(
        self, name: str, seconds: float, job: Callable[[], Awaitable[None]], wake: asyncio.Event | None = None,
        wake_paused: bool = False,
    ) -> None:
        """Run `job` every `seconds` (sooner when `wake` is set). `wake_paused`: also during a
        pause after a refused password (Stalwart: its client refuses to send while the pause
        holds, so a woken run sends nothing until “cisco-pdm stalwart reset” ends it)."""
        while True:
            started = time.monotonic()
            try:
                await job()
            except asyncio.CancelledError:
                raise
            except SecretRefused as exc:
                retry_in = getattr(exc, "retry_in", None)
                if retry_in is None:  # no safe time to try again: retrying would only lock the account
                    log.error("%s refresh stopped until the service restarts: %s", name, exc)
                    self.jobs[name] = {
                        **self.jobs.get(name, {}), "error": str(exc), "failed_at": time.time(), "stopped": True
                    }
                    return
                # CUCM: soap.AuthGuard sends one request again after its pause.
                if not self.jobs.get(name, {}).get("paused"):
                    log.error("%s refresh paused: %s", name, exc)
                self.jobs[name] = {
                    **self.jobs.get(name, {}), "error": str(exc), "failed_at": time.time(), "paused": True
                }
                if wake is not None and wake_paused:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), max(retry_in, 1.0))
                    wake.clear()
                else:
                    with suppress(TimeoutError):  # or until cisco-apps gives another password
                        await asyncio.wait_for(self._new_login.wait(), max(retry_in, 1.0))
                continue
            except Exception as exc:  # keep the last good data and try again
                log.warning("%s refresh failed: %s", name, exc)
                # Not a refused password (any more): not "paused".
                info = {k: v for k, v in self.jobs.get(name, {}).items() if k != "paused"}
                self.jobs[name] = {**info, "error": str(exc), "failed_at": time.time()}
                await asyncio.sleep(min(seconds, RETRY_SECONDS))
                continue
            self.jobs[name] = {"ok_at": time.time(), "seconds": round(time.monotonic() - started, 2)}
            if wake is None:
                await asyncio.sleep(seconds)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), seconds)
                wake.clear()

    async def aclose(self) -> None:
        for client in (self.axl, self.ris):
            if client is not None:
                await client.aclose()
        if self.stalwart is not None:
            await self.stalwart.aclose()
        await self.apps.aclose()
        await asyncio.to_thread(self.store.close)

    def health(self) -> dict[str, object]:
        now = time.time()
        jobs = {
            name: {k: (round(now - v) if k.endswith("_at") else v) for k, v in info.items()}
            for name, info in self.jobs.items()
        }
        # Stalwart's jobs do not decide "ready": phones work without the address books.
        stalwart = sorted(name for name, info in self.jobs.items() if name.startswith("stalwart ") and info.get("paused"))
        cucm_jobs = {name: info for name, info in self.jobs.items() if not name.startswith("stalwart ")}
        stopped = sorted(name for name, info in cucm_jobs.items() if info.get("stopped"))
        paused = sorted(name for name, info in cucm_jobs.items() if info.get("paused"))
        ready = (
            not stopped
            and not paused
            and self.inventory is not None
            and self.registrations_loaded
            and self.index.version >= 0
        )
        loaded_at = getattr(self.registrations, "loaded_at", None)
        answering = self.apps.answering  # never decides "ready" either: the phones work without cisco-apps
        return {
            "ready": ready,
            "cucm": "set up" if self.axl is not None else "not set up yet in cisco-apps",
            "login (cisco-apps)": "not asked yet" if answering is None else "answers" if answering else "does not answer",
            "stopped (password refused, restart needed)": stopped,
            "paused (CUCM refused the password, retried every 35 minutes)": paused,
            "paused (Stalwart refused Cisco PDM's login, retried once an hour)": stalwart,
            "registrations_age": None if loaded_at is None else round(time.monotonic() - loaded_at),
            "phones": len(self.inventory.devices) if self.inventory else 0,
            "published_directories": None if self.services is None else len(self.services.by_key),
            "directories": len(self.index.entries),
            "jobs (seconds ago)": jobs,
            # The planner's settings as the service started with them: `directory-sync apply`
            # refuses while the saved ones differ. The job never changes "ready" (3.19).
            "line_settings": linejob.line_settings(self.cfg),
            "line services": linejob.health_entry(self.line_state, self.line_job, now=now),
        }


def create_app(state: State, *, run_jobs: bool = True, admin: AdminViews | None = None) -> Starlette:
    """The phone screens, /health and, when `admin` is given, the users' config page (/ui/)."""
    views = PhoneViews(state)
    admin_routes = admin.routes() if admin is not None else []

    async def health(request: Request) -> JSONResponse:
        await state.reload_line_state()  # the job's state, read in a worker thread
        info = state.health()
        return JSONResponse(info, status_code=200 if info["ready"] else 503)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        task = asyncio.create_task(state.run()) if run_jobs else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await state.aclose()

    def of_admin(request: Request) -> bool:
        return admin is not None and request.url.path.startswith("/ui/")

    async def http_error(request: Request, exc: HTTPException) -> Response:
        """A wrong address: a page for an administrator; a line of text, as always, for a phone."""
        if of_admin(request):
            return await admin.http_error(request, exc)
        return PlainTextResponse(exc.detail, status_code=exc.status_code, headers=exc.headers)

    async def server_error(request: Request, exc: Exception) -> Response:
        if of_admin(request):
            return await admin.server_error(request, exc)
        return PlainTextResponse("Internal Server Error", status_code=500)

    app = Starlette(routes=[*views.routes(), *admin_routes, Route("/health", health)], lifespan=lifespan,
                    exception_handlers={HTTPException: http_error, Exception: server_error})
    # No "add/remove the trailing slash" redirects: behind Apache they would point
    # browsers to the backend's own address (http://cisco-pdm/..., Apache's name for it), and phones cannot follow them.
    app.router.redirect_slashes = False
    return app
