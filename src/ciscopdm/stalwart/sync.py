"""Keeping the “Stalwart Address Book” sources up to date: the "stalwart <name>" jobs.

The servers are set on the config page (store.stalwart_servers, their app passwords
in the secret table); the service reconciles them every few seconds (reconcile()).
One job per server, every refresh_seconds:
1. shared_books(): every book shared with Cisco PDM now (a Discovery), also kept
   for the config page's “Stalwart Address Books”;
2. each source of that server, as saved now:
   - the book is no longer shared, on a clear answer (still_shared() False, or
     read_book() Gone): its entries are DELETED at once (they are someone's
     personal contacts), and the source says so, in error, until an admin
     removes it or the owner shares the book again;
   - not known now (the owner's books could not be listed), or shared with more
     rights than reading: the entries stay; the source is in error and says why;
   - shared read-only: read_book(), and the entries are replaced, even by none
     (the owner emptied the book: Cisco PDM follows).
A server that cannot be read keeps every source's entries (in error). A refused
login pauses the job for an hour (stalwart/client.py, AuthPause), and the
sources keep their entries.

These are personal address books: their names and numbers are never logged,
only counts. What a source says (its “Note”) is stored as its sentence.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ciscopdm.config import StalwartConfig
from ciscopdm.plural import plural
from ciscopdm.stalwart.books import Discovery, more_rights, shared_books
from ciscopdm.stalwart.cards import BookRead, Gone, NotReadOnly, read_book
from ciscopdm.stalwart.client import JmapClient, StalwartAuthError, StalwartError, reset_pause
from ciscopdm.store import STALWART_KIND, SourceRow, Store

log = logging.getLogger(__name__)

SETTINGS_VERSION = 1
PAUSE_FILE = "stalwart-pause.json"  # next to the database: the refused logins, for every process
RELOAD_SECONDS = 10  # “Refresh” on “Stalwart Address Books”: at most one read this often
WAKE_SECONDS = 60  # “Read Stalwart Again” on a source's page: the job runs again at most this often
_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")  # a JMAP Id (RFC 8620, 1.2)

# What a source says (its placeholders filled when it is stored).
GONE = ("This address book is no longer shared with Cisco PDM (or was deleted in Stalwart): its entries were "
        "deleted. Delete the source, or ask its owner to share it again.")
UNREADABLE_SETTINGS = ("This source was saved by another version of Cisco PDM: it cannot be read, its entries were "
                       "deleted.")
UNCONFIGURED = ("The Stalwart server “{server}” no longer exists in Cisco PDM (System > Stalwart Servers): the "
                "previous entries are kept. Add this server again under this name for them to be read again, or "
                "delete the source to delete them.")
LOGIN_REFUSED = ("Stalwart refuses Cisco PDM's login ({reason}). The previous entries are kept. Cisco PDM tries "
                 "again at most once an hour.")
UNREAD = "Stalwart could not be read ({reason}). The previous entries are kept."
BOOK_UNREAD = "The address book could not be read ({reason}). The previous entries are kept."
NOT_READ_ONLY = ("This address book is shared with more rights than reading ({reason}): Cisco PDM does not read it. "
                 "Ask its owner to share it read-only. The previous entries are kept.")
OWNER_UNLISTED = "Stalwart could not list its owner's address books ({reason}). The previous entries are kept."
BOOK_REFUSED = "Cisco PDM cannot read this address book ({reason}). The previous entries are kept."
STATE_UNKNOWN = "The state of this address book is not known for now. The previous entries are kept."


@dataclass(frozen=True)
class BookRef:
    """What a “Stalwart Address Book” source reads: a book of an owner, on a server."""

    server: str  # the Stalwart server's name (System > Stalwart Servers)
    account: str  # the owner's JMAP account id
    book: str  # the book's id
    owner: str = ""  # the owner's address when the source was added (shown only)


def book_settings(server: str, account: str, book: str, owner: str = "") -> dict[str, Any]:
    """A “Stalwart Address Book” source's settings."""
    return {"v": SETTINGS_VERSION, "server": server, "account": account, "book": book, "owner": owner[:320]}


def book_ref(settings: Mapping[str, Any]) -> BookRef | None:
    """The book a source's settings name; None when this version cannot read them."""
    if settings.get("v") != SETTINGS_VERSION:
        return None
    server, account, book = settings.get("server"), settings.get("account"), settings.get("book")
    owner = settings.get("owner")
    if not all(isinstance(v, str) for v in (server, account, book)):
        return None
    if not server or not _ID.fullmatch(account) or not _ID.fullmatch(book):
        return None
    return BookRef(server, account, book, owner if isinstance(owner, str) else "")


def pause_file(database: Path) -> Path:
    """Where refused Stalwart logins are remembered, for the service and every CLI run."""
    return database.parent / PAUSE_FILE


def _reason(exc: BaseException) -> str:
    return (str(exc) or type(exc).__name__)[:300]


@dataclass
class ServerState:
    """One Stalwart server (set on the config page) as the service knows it."""

    cfg: StalwartConfig
    password_at: str | None = None  # when its app password was set (a new one: a new client, no pause)
    client: JmapClient | None = None
    discovery: Discovery | None = None  # the last complete list of the books shared with Cisco PDM
    read_at: float | None = None  # when it was read (time.time())
    error: str | None = None  # why the last read failed (None: it worked)
    paused: bool = False  # the last read was refused (app password, ban): tried again once an hour
    tried_at: float = -float("inf")  # the last read's end (monotonic)
    ran_at: float = -float("inf")  # the last job run's start (monotonic), for “Read Stalwart Again”
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    wake: asyncio.Event = field(default_factory=asyncio.Event)


class StalwartSync:
    """The Stalwart servers, their discoveries and the sources read from them."""

    def __init__(
        self,
        store: Store,
        servers: Sequence[StalwartConfig],
        make_client: Callable[[StalwartConfig], JmapClient],
        *,
        region: str,
        outside_prefix: str = "",
        pause: Path | None = None,
    ) -> None:
        self.store = store
        self.servers = {s.name: ServerState(s) for s in servers}
        self._make_client = make_client
        self._region = region
        self._outside_prefix = outside_prefix
        self._pause = pause  # the shared pause file: a new app password ends its login's pause

    async def reconcile(
        self, configs: Sequence[StalwartConfig], passwords: Mapping[str, str | None] | None = None,
    ) -> tuple[set[str], set[str], set[str]]:
        """Follow the servers as set on the config page now. `passwords`: when each one's
        app password was set. A changed address or account starts from nothing (a new
        client, no list of books); a new app password gets a new client and ends the
        pause of its login (the admin fixed it, as “cisco-pdm stalwart reset”). Returns
        the names (added, interval changed, removed): their jobs start, restart, stop."""
        passwords = passwords or {}
        wanted = {c.name: c for c in configs}
        added: set[str] = set()
        retimed: set[str] = set()
        removed: set[str] = set()
        for name in [n for n in self.servers if n not in wanted]:
            server = self.servers.pop(name)
            async with server.lock:  # a read still running ends first
                await self._drop_client(server)
            removed.add(name)
        for name, cfg in wanted.items():
            server = self.servers.get(name)
            password_at = passwords.get(name)
            if server is None:
                self.servers[name] = ServerState(cfg, password_at=password_at)
                added.add(name)
                continue
            if cfg == server.cfg and password_at == server.password_at:
                continue
            async with server.lock:
                account = (cfg.url, cfg.user) != (server.cfg.url, server.cfg.user)
                new_password = password_at != server.password_at
                if account or new_password:
                    await self._drop_client(server)
                if account:  # another account (or server): what was read belongs to the old one
                    server.discovery, server.read_at, server.error, server.paused = None, None, None, False
                if new_password:
                    server.error, server.paused = None, False
                    await self.forget_pause(cfg)
                if account or new_password:  # read at once, not after the last read's interval or pause
                    server.tried_at = -float("inf")
                    server.wake.set()
                if cfg.refresh_seconds != server.cfg.refresh_seconds:
                    retimed.add(name)
                server.cfg, server.password_at = cfg, password_at
        return added, retimed, removed

    async def forget_pause(self, cfg: StalwartConfig) -> None:
        """A new app password for this login: its refused-login pause ends (as “cisco-pdm
        stalwart reset”). A pause file that cannot be written is logged, never raised: the
        client then sends nothing anyway (it checks the file before its first request)."""
        if self._pause is None:
            return
        try:
            await asyncio.to_thread(reset_pause, self._pause, cfg.url, cfg.user)
        except Exception as exc:
            log.warning("stalwart %s: the pause of %s could not be ended: %s", cfg.name, cfg.user, exc)

    @staticmethod
    async def _drop_client(server: ServerState) -> None:
        if server.client is not None:
            client, server.client = server.client, None
            await client.aclose()

    async def aclose(self) -> None:
        for server in self.servers.values():
            if server.client is not None:
                await server.client.aclose()
                server.client = None

    def _client(self, server: ServerState) -> JmapClient:
        """The server's one client (built on first use: a missing secret is the job's error,
        not the service's)."""
        if server.client is None:
            server.client = self._make_client(server.cfg)
        return server.client

    # ----- reading ------------------------------------------------------

    async def _discover(self, server: ServerState) -> Discovery:
        """Read the books shared with Cisco PDM now (the caller holds server.lock)."""
        try:
            discovery = await shared_books(self._client(server), server.cfg.name)
        except Exception as exc:
            server.error = _reason(exc)
            server.paused = isinstance(exc, StalwartAuthError)
            raise
        finally:
            server.tried_at = time.monotonic()
        server.discovery, server.read_at, server.error, server.paused = discovery, time.time(), None, False
        return discovery

    async def discover(self, name: str) -> Discovery | None:
        """“Refresh” on “Stalwart Address Books”: read the shared books again now, unless
        a read ended less than RELOAD_SECONDS ago (or ended while this one waited). Errors
        keep the last good list (the error is in ServerState.error). None: no such server
        (removed on its page meanwhile), or never read."""
        server = self.servers.get(name)
        if server is None:
            return None
        arrived = time.monotonic()
        async with server.lock:
            if server.tried_at < arrived and time.monotonic() - server.tried_at >= RELOAD_SECONDS:
                try:
                    await self._discover(server)
                except Exception as exc:
                    log.warning("stalwart %s: reading the shared books failed: %s", name, exc)
        return server.discovery

    async def refresh(self, name: str) -> None:
        """The "stalwart <name>" job: the shared books, then every source of this server."""
        server = self.servers.get(name)
        if server is None:  # removed on the config page meanwhile: its job is being stopped
            return
        server.ran_at = time.monotonic()
        sources = await asyncio.to_thread(self.store.stalwart_sources, name)
        async with server.lock:
            try:
                discovery = await self._discover(server)
            except Exception as exc:
                await self._keep_all(sources, exc)
                raise
            pending = list(sources)
            while pending:
                listed = pending.pop(0)
                source = await asyncio.to_thread(self.store.source, listed.id)  # as saved now
                if source is None or source.kind != STALWART_KIND:
                    continue
                try:
                    await self._sync(source, discovery)
                except StalwartAuthError as exc:  # refused while reading: every source left keeps its entries
                    await self._keep_all([source, *pending], exc)
                    server.error, server.paused = _reason(exc), True
                    raise

    async def fill(self, source_id: int) -> bool | None:
        """Read one source now (after the config page added it): the shared books again,
        then its book. Returns whether its entries changed (None: it is gone).
        StalwartError when the server cannot be read now (the source says so too)."""
        source = await asyncio.to_thread(self.store.source, source_id)
        if source is None or source.kind != STALWART_KIND:
            return None
        ref = book_ref(source.settings)
        server = self.servers.get(ref.server) if ref is not None else None
        if server is None:
            return await self._sync(source, None)
        async with server.lock:
            try:
                discovery = await self._discover(server)
            except Exception as exc:
                await self._keep_all([source], exc)
                raise
            source = await asyncio.to_thread(self.store.source, source_id)
            if source is None:
                return None
            return await self._sync(source, discovery)

    def wake(self, name: str) -> bool:
        """Run the server's job now (“Read Stalwart Again”), at most once every WAKE_SECONDS.
        False when it ran less than that ago (or the server is gone)."""
        server = self.servers.get(name)
        if server is None or time.monotonic() - server.ran_at < WAKE_SECONDS:
            return False
        server.wake.set()
        return True

    # ----- storing ------------------------------------------------------

    async def _keep_all(self, sources: Iterable[SourceRow], exc: BaseException) -> None:
        """The server could not be read: every source keeps its entries, in error."""
        message = (LOGIN_REFUSED if isinstance(exc, StalwartAuthError) else UNREAD).format(reason=_reason(exc))
        for source in sources:
            await asyncio.to_thread(self._store, source, None, "error", message)

    def _store(self, source: SourceRow, contacts, status: str, message: str | None) -> bool | None:
        """Store a result, unless the source was saved again since it was read (built_from).
        `message`: the sentence the source shows."""
        return self.store.sync_contacts(source.id, contacts, status=status, message=message,
                                        built_from=source.settings)

    async def _sync(self, source: SourceRow, discovery: Discovery | None) -> bool | None:
        """Read one source's book and store what it gives (the caller holds its server's lock,
        and `discovery` is its server's, just read). None: the source is gone."""
        ref = book_ref(source.settings)
        if ref is None:
            return await asyncio.to_thread(self._store, source, [], "error", UNREADABLE_SETTINGS)
        server = self.servers.get(ref.server)
        if discovery is None or server is None:  # removed on its page meanwhile: deleted with its sources
            message = UNCONFIGURED.format(server=ref.server)
            return await asyncio.to_thread(self._store, source, None, "error", message)
        shared = discovery.still_shared(ref.account, ref.book)
        if shared is False:
            return await self._gone(source, "no longer shared")
        if shared is None:
            return await asyncio.to_thread(self._store, source, None, "error", _why_unknown(discovery, ref))
        client = self._client(server)
        try:
            read = await read_book(client, ref.account, ref.book, self._region, self._outside_prefix)
        except StalwartAuthError:
            raise
        except NotReadOnly as exc:  # the rights in words
            message = NOT_READ_ONLY.format(reason=", ".join(exc.words))
            return await asyncio.to_thread(self._store, source, None, "error", message)
        except StalwartError as exc:
            message = BOOK_UNREAD.format(reason=_reason(exc))
            return await asyncio.to_thread(self._store, source, None, "error", message)
        if isinstance(read, Gone):
            return await self._gone(source, read.reason)
        return await self._read(source, read)

    async def _gone(self, source: SourceRow, why: str) -> bool | None:
        changed = await asyncio.to_thread(self._store, source, [], "error", GONE)
        if changed:
            log.info("%s source %d: its Stalwart book is %s: its entries were deleted", source.number, source.id, why)
        return changed

    async def _read(self, source: SourceRow, read: BookRead) -> bool | None:
        before = source.contacts
        note = None
        if read.skipped:
            note = plural("{n} card without a name or a usable number was skipped.",
                          "{n} cards without a name or a usable number were skipped.",
                          read.skipped).format(n=read.skipped)
        changed = await asyncio.to_thread(self._store, source, read.contacts, "ok", note)
        if changed:  # counts only: a personal book's names and numbers are not logged
            log.info("%s source %d (Stalwart): %d entries from %d cards (before: %d)", source.number, source.id,
                     len(read.contacts), read.cards, before)
        return changed


def _why_unknown(discovery: Discovery, ref: BookRef) -> str:
    """Why a book's state is not known now (still_shared() None), for the source's “Note”:
    its entries are kept."""
    if ref.account in discovery.unknown:
        return OWNER_UNLISTED.format(reason=discovery.unknown[ref.account][:300])
    refused = next((r for r in discovery.refused if r.account_id == ref.account and r.book_id == ref.book), None)
    if refused is not None and refused.kind == "rights":
        return NOT_READ_ONLY.format(reason=", ".join(more_rights(refused.rights)) or refused.reason[:300])
    if refused is not None:
        return BOOK_REFUSED.format(reason=refused.reason[:300])
    return STATE_UNKNOWN


def mark_unconfigured(store: Store, names: Iterable[str]) -> int:
    """The “Stalwart Address Book” sources of a server the config page no longer has:
    they keep their entries, in error, saying so (no job reads them). Returns how many."""
    known = set(names)
    count = 0
    for source in store.stalwart_sources():
        ref = book_ref(source.settings)
        server = ref.server if ref is not None else str(source.settings.get("server") or "?")
        if ref is not None and ref.server in known:
            continue
        message = UNCONFIGURED.format(server=server) if ref is not None else UNREADABLE_SETTINGS
        store.sync_contacts(source.id, None if ref is not None else [], status="error", message=message,
                            built_from=source.settings)
        count += 1
    return count
