"""Registration cache and the source-IP check for phone requests.

A phone's request says "I am SEPxxxx" (from #DEVICENAME# in the service URL).
Anyone could type that URL, so the request is accepted only if it comes from the
IP that phone is registered with in CUCM, and no other registered phone uses
that IP (several phones behind one IP means NAT or an Expressway, where the IP
proves nothing).

RisPort70 allows about 15 queries per minute for the whole cluster, so:
- all phones are refreshed together, once a minute (one query);
- when a request does not match (the phone may have just registered or changed
  IP), the phone is re-queried, but only if it is a phone of this cluster and
  was not checked in the last 10 seconds. At most one such query runs every
  10 seconds, and each source IP may start one per minute. Phones that ask
  while the slot is busy are queued and included in the next query, so nobody
  can keep a phone out by using up the slot.
That is 7 queries a minute at most (with the default refresh of 60 s; 8 at its
30 s minimum). The line services' writes ask RisPort on their own (at most 5
queries a minute, lineapply.RisBudget), so Cisco PDM stays at 12 (13);
they also ask this cache whether a phone was registered lately (registered_within).

Answers can arrive out of order or only in part (a node that does not answer),
so an answer never replaces data that is newer than it.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import math
import time
from collections import defaultdict
from collections.abc import Callable, Iterable

from ciscopdm.cucm.risport import MAX_BATCH, Registration, RisClient, Selection
from ciscopdm.net import IPAddress, parse_ip

log = logging.getLogger(__name__)


class Verdict(enum.Enum):
    OK = "ok"
    MRA_TRUSTED = "mra-trusted"  # through Expressway, phone registered through Expressway, policy "trust"
    MRA_REJECTED = "mra-rejected"  # through Expressway, policy "reject"
    UNKNOWN_DEVICE = "unknown-device"  # RisPort has no record of this phone
    NOT_REGISTERED = "not-registered"
    IP_MISMATCH = "ip-mismatch"
    SHARED_IP = "shared-ip"  # several registered phones use this IP: it proves nothing
    NO_DATA = "no-data"  # RisPort data missing or older than the allowed age

    @property
    def allowed(self) -> bool:
        return self in (Verdict.OK, Verdict.MRA_TRUSTED)


# Verdicts a fresh RisPort answer could change.
_RECHECK = (Verdict.UNKNOWN_DEVICE, Verdict.NOT_REGISTERED, Verdict.IP_MISMATCH, Verdict.NO_DATA)

Entry = tuple[Registration, float]  # (registration, time the query was sent)


class RegistrationCache:
    def __init__(
        self,
        ris: RisClient,
        *,
        expressway_ips: Iterable[IPAddress] = (),
        mra_policy: str = "reject",
        max_age: float = 3600.0,
        on_demand_interval: float = 10.0,
        per_ip_interval: float = 60.0,
        request_wait: float = 4.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ris = ris
        self._request_wait = request_wait  # a phone request waits this long at most for RisPort
        self._expressway = frozenset(expressway_ips)
        self._mra_policy = mra_policy
        self._max_age = max_age
        self._on_demand_interval = on_demand_interval
        self._per_ip_interval = per_ip_interval
        self._clock = clock
        self._known: dict[str, str] = {}  # KEY -> name as CUCM spells it
        self._entries: dict[str, Entry] = {}
        self._gone: dict[str, float] = {}  # KEY -> when an on-demand answer said "unknown"
        self._ip_index: dict[IPAddress, set[str]] = {}
        self._loaded_at: float | None = None
        self._last_on_demand = -math.inf
        self._last_by_ip: dict[IPAddress, float] = {}
        self._queued: set[str] = set()
        self._in_flight: dict[str, asyncio.Task[bool]] = {}

    # ----- bulk refresh -------------------------------------------------

    async def refresh(self, names: Iterable[str]) -> Selection:
        """Reload all the given phones (the AXL inventory) in one go."""
        known = {n.upper(): n for n in names}
        started = self._clock()
        selection = await self._ris.select(known.values())
        if selection.problems:
            log.warning("RisPort refresh incomplete: %s", "; ".join(selection.problems))

        if selection.complete:
            merged: dict[str, Entry] = {}
        else:  # keep older data for phones the answer missed, until it expires
            merged = {k: e for k, e in self._entries.items() if k in known and self._fresh(e, started)}
        for key, reg in selection.devices.items():
            if not selection.complete and _stale(reg, merged.get(key)):
                continue  # e.g. an old UnRegistered record while the node with the live one is silent
            merged[key] = (reg, started)
        # Answers to on-demand queries sent after this refresh started are newer.
        for key, entry in self._entries.items():
            if entry[1] > started and key in known:
                merged[key] = entry
        for key, gone_at in self._gone.items():
            if gone_at > started:
                merged.pop(key, None)

        self._known = known
        self._entries = merged
        if selection.complete:
            self._loaded_at = started
            self._queued.clear()
            self._gone = {k: t for k, t in self._gone.items() if t > started}
        self._rebuild_ip_index()
        return selection

    def get(self, name: str) -> Registration | None:
        entry = self._entries.get(name.upper())
        return entry[0] if entry else None

    def registered_within(self, name: str, seconds: float) -> bool:
        """Whether the cache's last answer about the phone showed it registered, and was asked for
        at most `seconds` ago. The line services job brakes when RisPort shows a phone not
        registered just before its write while this says it was ("RisPort contradicts itself")."""
        entry = self._entries.get(name.upper())
        return entry is not None and entry[0].registered and self._clock() - entry[1] <= seconds

    @property
    def loaded_at(self) -> float | None:
        return self._loaded_at

    def shared_ips(self) -> dict[IPAddress, list[str]]:
        """IPs used by more than one registered phone with current data (likely an Expressway or NAT)."""
        now = self._clock()
        result = {}
        for ip, keys in self._ip_index.items():
            live = sorted(self._known.get(k, k) for k in keys if self._usable(k, now))
            if len(live) > 1:
                result[ip] = live
        return result

    # ----- request check ------------------------------------------------

    async def verify(self, name: str, source_ip: str) -> Verdict:
        """Is this request really coming from phone `name`?"""
        key = name.upper()
        ip = parse_ip(source_ip)
        if ip is None:
            return Verdict.IP_MISMATCH
        via_expressway = ip in self._expressway
        if via_expressway and self._mra_policy == "reject":
            return Verdict.MRA_REJECTED

        verdict = self._check(key, ip, via_expressway)
        if verdict in _RECHECK and self._may_requery(key, ip):
            if await self._refresh_one(key, ip):
                verdict = self._check(key, ip, via_expressway)
        return verdict

    def _check(self, key: str, ip: IPAddress, via_expressway: bool) -> Verdict:
        now = self._clock()
        entry = self._entries.get(key)
        if entry is None:
            fresh = self._loaded_at is not None and now - self._loaded_at <= self._max_age
            return Verdict.UNKNOWN_DEVICE if fresh else Verdict.NO_DATA
        reg, _ = entry
        if not self._fresh(entry, now):
            return Verdict.NO_DATA
        if not reg.registered:
            return Verdict.NOT_REGISTERED
        registered_ips = {a for a in map(parse_ip, reg.ips) if a is not None}
        if via_expressway:
            # Policy "trust": accept only phones that really are registered through an Expressway.
            return Verdict.MRA_TRUSTED if registered_ips & self._expressway else Verdict.IP_MISMATCH
        if ip not in registered_ips:
            return Verdict.IP_MISMATCH
        if any(k != key and self._usable(k, now) for k in self._ip_index.get(ip, ())):
            return Verdict.SHARED_IP
        return Verdict.OK

    def _fresh(self, entry: Entry, now: float) -> bool:
        return now - entry[1] <= self._max_age

    def _usable(self, key: str, now: float) -> bool:
        """Registered with data recent enough to count."""
        entry = self._entries.get(key)
        return entry is not None and entry[0].registered and self._fresh(entry, now)

    def _may_requery(self, key: str, ip: IPAddress) -> bool:
        if key not in self._known:
            return False  # not a phone of this cluster: never spend a RisPort query on it
        if key in self._in_flight:
            return True  # join the query already running
        now = self._clock()
        entry = self._entries.get(key)
        if entry is not None and now - entry[1] < self._on_demand_interval:
            return False  # checked moments ago
        return now - self._last_by_ip.get(ip, -math.inf) >= self._per_ip_interval

    async def _refresh_one(self, key: str, ip: IPAddress) -> bool:
        """Re-query a phone, together with the phones queued while the slot was busy."""
        task = self._in_flight.get(key)
        if task is None:
            now = self._clock()
            if now - self._last_on_demand < self._on_demand_interval:
                self._queued.add(key)  # it will be part of the next on-demand query
                return False
            self._last_on_demand = now
            self._last_by_ip[ip] = now
            self._forget_old_ip_limits(now)
            keys = {key} | set(sorted(self._queued)[: MAX_BATCH - 1])
            self._queued -= keys
            task = asyncio.ensure_future(self._fetch(keys, now))
            for k in keys:
                self._in_flight[k] = task
            task.add_done_callback(lambda t, keys=keys: self._done(t, keys))
        try:  # the query goes on in the background if it takes longer than the request may wait
            return await asyncio.wait_for(asyncio.shield(task), self._request_wait)
        except TimeoutError:
            return False

    def _done(self, task: asyncio.Task[bool], keys: set[str]) -> None:
        for k in keys:
            if self._in_flight.get(k) is task:
                del self._in_flight[k]

    async def _fetch(self, keys: set[str], started: float) -> bool:
        try:
            selection = await self._ris.select(self._known.get(k, k) for k in keys)
        except Exception as exc:  # RisPort down or rate-limited: keep what we have
            log.warning("RisPort query for %s failed: %s", ", ".join(sorted(keys)), exc)
            return False
        for key in keys:
            current = self._entries.get(key)
            if current is not None and current[1] > started:
                continue  # a newer answer is already stored
            reg = selection.devices.get(key)
            if reg is not None:
                if not selection.complete and _stale(reg, current):
                    continue
                self._entries[key] = (reg, started)
                self._gone.pop(key, None)
            elif selection.complete:
                self._entries.pop(key, None)
                self._gone[key] = started
        self._rebuild_ip_index()
        return True

    def _rebuild_ip_index(self) -> None:
        index: dict[IPAddress, set[str]] = defaultdict(set)
        for key, (reg, _) in self._entries.items():
            if reg.registered:
                for ip in filter(None, map(parse_ip, reg.ips)):
                    index[ip].add(key)
        self._ip_index = dict(index)

    def _forget_old_ip_limits(self, now: float) -> None:
        if len(self._last_by_ip) > 10_000:
            self._last_by_ip = {ip: t for ip, t in self._last_by_ip.items() if now - t < self._per_ip_interval}


def _stale(new: Registration, current: Entry | None) -> bool:
    """In a partial answer, a record older (by CUCM's timestamp) than the one we hold is ignored."""
    return current is not None and new.timestamp < current[0].timestamp


def shared_ips(registrations: Iterable[Registration]) -> dict[str, list[str]]:
    """IPs used by more than one registered phone, from a list of registrations."""
    by_ip: dict[str, list[str]] = defaultdict(list)
    for reg in registrations:
        if reg.registered:
            for ip in reg.ips:
                by_ip[ip].append(reg.name)
    return {ip: sorted(names) for ip, names in by_ip.items() if len(names) > 1}
