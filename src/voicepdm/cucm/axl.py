"""AXL client: the operations the service needs.

- executeSQLQuery: read phones, lines, masks and owners in one query.
- getCCMVersion: connectivity check.
- add/update/removeIpPhoneServices: written when an admin publishes, updates or
  removes an additional directory's service from the config pages (one write per
  click, resent like a read), and by the line services, which send each write as
  one attempt (resend=False).
- getPhone and updatePhone, the services only: a phone's subscription list, read,
  then written whole by the line services (one attempt: every updatePhone
  restarts the phone).

Cisco asks AXL clients to send one request at a time, reuse the session cookie,
and back off when throttled; this client does all three. A request sent as one
attempt backs off by not being resent: the caller settles it with a read.
"""

from __future__ import annotations

import asyncio
import re
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

import httpx

from voicepdm.cucm import soap

# sql_all(key=...): reads of a query whose rows changed between two pages, before giving up.
PAGED_READS = 3

# updateIpPhoneServices' fields, in the order the AXL schema requires.
UPDATE_FIELDS = (
    "newServiceName", "asciiServiceName", "serviceDescription", "serviceUrl", "secureServiceUrl",
    "serviceCategory", "serviceType", "serviceVendor", "serviceVersion", "enabled",
)

# getPhone's returnedTags for a phone's services: the fields updatePhone takes back
# (as measured on CUCM). getPhone also returns read-only ones (phoneService, vendor, ...).
SERVICE_FIELDS = ("telecasterServiceName", "name", "url", "urlButtonIndex", "urlLabel", "serviceNameAscii")

# A service uuid as SQL gives it: services.PKID_RE (services.py imports this module).
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# An element with nothing in it, written <x/>, <x></x> or <x> </x> (attributes or not).
_EMPTY_ELEMENT = re.compile(r"<(\w+)(\s[^>]*)?/>|<(\w+)(\s[^>]*)?>\s*</\3>")
_BUTTON_RE = re.compile(r"[0-9]{1,9}")


class PhoneReadError(soap.CucmError):
    """getPhone answered without the phone's list of services (no <services>, or not
    where it belongs). Such an answer cannot be told from a phone with nothing
    subscribed, and an updatePhone built from it would drop every entry: the phone
    is not written from it."""


@dataclass(frozen=True)
class PhoneEntry:
    """One entry of a phone's subscription list, as getPhone gives it and updatePhone
    takes it back. CUCM knows the service by `uuid` and the place by `button` (0: in
    the phone's list of services; above 0: a Service URL button). `name` and `url`
    are the subscription's own copies: phones show the copy name, not the service's,
    and CUCM refuses a copy URL that is not the service's template.

    pkids are not kept: every updatePhone creates the rows again with new ones. The
    read-only fields getPhone also returns (phoneService, phoneServiceCategory,
    vendor, version, priority) are dropped, so they are never sent back."""

    uuid: str | None  # the service's pkid, lower case without braces; None: absent, or not a pkid
    service_name: str  # telecasterServiceName: the service's own name
    name: str  # the subscription's copy of the name (what the phone shows)
    url: str  # the subscription's copy of the URL (what the phone opens)
    button: int | None  # urlButtonIndex; None: absent, or not 1 to 9 ASCII digits
    label: str = ""  # urlLabel, a Service URL button's label
    ascii: str = ""  # serviceNameAscii; "" when CUCM has none


class AxlClient:
    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        *,
        version: str = "15.0",
        verify: ssl.SSLContext | bool = True,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delay: float = 5.0,
        guard: soap.AuthGuard | None = None,
    ) -> None:
        self.url = f"https://{soap.url_host(host)}:8443/axl/"
        self._retry_delay = retry_delay
        self._timeout, self._transport = timeout, transport
        self._lock = asyncio.Lock()
        self._connect(user, password, version, verify, guard or soap.AuthGuard())

    def _connect(self, user: str, password: str, version: str, verify: ssl.SSLContext | bool,
                 guard: soap.AuthGuard) -> None:
        self._guard = guard
        self.version = version
        self._ns = f"http://www.cisco.com/AXL/API/{version}"
        self._http = httpx.AsyncClient(
            auth=httpx.BasicAuth(user, password),
            verify=verify,
            timeout=self._timeout,
            transport=self._transport,
        )

    async def reconnect(self, user: str, password: str, *, version: str, verify: ssl.SSLContext | bool = True,
                        guard: soap.AuthGuard | None = None) -> None:
        """Between two requests, another login, version or certificate of the same CUCM: whoever holds this client
        goes on with it. `guard`: a new one when the login changed; None keeps what CUCM said of this one."""
        async with self._lock:
            old = self._http
            self._connect(user, password, version, verify, guard or self._guard)
            await old.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    def auth_retry_in(self) -> float | None:
        """Seconds before the next request may try the refused password again (None: not refused)."""
        return self._guard.retry_in()

    async def __aenter__(self) -> AxlClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _call(self, operation: str, inner_xml: str, *, resend: bool = True, sleep: bool = True):
        """Send one AXL operation and return the response's SOAP Body. Requests go one
        at a time: the lock is held for every attempt, and for any back-off between them.

        resend=True (reads, and the admin site's writes): up to 3 attempts. A 404 means
        the session cookie expired: the cookies are cleared and the request is sent
        again at once. A throttle (HTTP 503, a rate fault) is slept off, retry_delay
        then twice that, and sent again. With sleep=False a throttle raises at once
        instead: a read made under the line services' write lock must not hold that
        lock and this one for 15 s, while an admin's Publish waits behind them. A 404
        is still resent at once, since it costs no wait.

        resend=False (a write that must not be sent twice): exactly one POST. Once a
        request has gone out, any error may mean CUCM did it (a 404 or a 503 as much
        as a time-out), and a second one could add a second service or restart a
        phone again. A 404 still clears the cookies, so the next request logs in
        again; the error is raised as it came, for the caller to settle with a read.
        There is no back-off to sleep, so `sleep` does not matter then.
        """
        attempts = 3 if resend else 1
        async with self._lock:  # one AXL request at a time
            body = soap.envelope(f"<ns:{operation}>{inner_xml}</ns:{operation}>", {"ns": self._ns})
            action = f'"CUCM:DB ver={self.version} {operation}"'
            for attempt in range(1, attempts + 1):
                try:
                    return await self._guard.post(self._http, self.url, action, body)
                except soap.CucmSessionExpired:
                    self._http.cookies.clear()  # log in again with Basic auth
                    if not resend:
                        raise
                    if attempt == attempts:
                        raise soap.CucmError("AXL keeps answering HTTP 404: is the AXL service active?")
                except soap.CucmRateLimited:
                    if attempt == attempts or not sleep:
                        raise
                    await asyncio.sleep(self._retry_delay * attempt)
        raise AssertionError("unreachable")

    async def sql(self, query: str, *, sleep: bool = True) -> list[dict[str, str | None]]:
        """Run a read-only SQL query. Each row is {column alias: text or None}.
        sleep=False for the reads made under the line services' write lock (see _call)."""
        body = await self._call("executeSQLQuery", f"<sql>{escape(query)}</sql>", sleep=sleep)
        result = soap.find(body, "return")
        if result is None:
            return []
        rows = []
        for row in soap.children(result, "row"):
            rows.append({soap.local(col.tag): _text(col.text) for col in row})
        return rows

    async def sql_all(
        self, query: str, page_size: int = 2000, *, key: str | None = None
    ) -> list[dict[str, str | None]]:
        """Run a query page by page, to stay under AXL's response size limit.

        The query must contain "{paging}" right after SELECT and end with an
        ORDER BY that gives a stable order; "{paging}" becomes "SKIP n FIRST m".
        If AXL still finds a page too large, the page size is reduced.

        Each page is a request of its own, not one snapshot: a row removed before
        the next page's start meanwhile shifts that page by one, and a row that is
        still there is skipped. With `key` (a column unique per row, the ORDER BY's),
        pages overlap by one row and each must start with the row the previous one
        ended with; otherwise the read starts again (at most PAGED_READS reads in
        all), then fails (soap.CucmError): a caller that keeps its previous result
        on an error never gets a list with someone missing who never left.
        """
        if "{paging}" not in query:
            raise ValueError("query needs a {paging} placeholder after SELECT")
        size = page_size
        for _ in range(PAGED_READS if key is not None else 1):
            rows: list[dict[str, str | None]] = []
            while True:
                overlap = 1 if key is not None and rows else 0
                try:
                    page = await self.sql(query.replace("{paging}", f"SKIP {len(rows) - overlap} FIRST {size}"))
                except soap.CucmQueryTooLarge as exc:
                    smaller = min(exc.suggested_rows or size // 2, size // 2)
                    if smaller < 50:
                        raise
                    size = smaller
                    continue
                if overlap and (not page or page[0].get(key) != rows[-1].get(key)):
                    break  # the rows changed between two pages: read them all again
                rows.extend(page[overlap:])
                if len(page) < size:
                    return rows
        raise soap.CucmError(f"the rows kept changing while they were read page by page ({PAGED_READS} reads)")

    async def add_phone_service(
        self, *, name: str, ascii_name: str, description: str, url: str, enterprise: bool, resend: bool = True
    ) -> str:
        """addIpPhoneServices: an enabled XML service of type Directories (listed under
        the phones' Directories button). Enterprise Subscription can only be chosen
        here, at creation. Returns the new service's uuid (lower case, no braces).
        No Secure-Service URL: phones then use the Service URL.

        resend=False sends one attempt (see _call): an add resent after an error that
        CUCM in fact got could make a second service. The line services pass it and
        then look the service up by its description; the admin site keeps resending."""
        inner = (
            "<ipPhoneServices>"
            f"<serviceName>{escape(name)}</serviceName>"
            f"<asciiServiceName>{escape(ascii_name)}</asciiServiceName>"
            f"<serviceDescription>{escape(description)}</serviceDescription>"
            f"<serviceUrl>{escape(url)}</serviceUrl>"
            "<serviceCategory>XML Service</serviceCategory>"
            "<serviceType>Directories</serviceType>"
            "<enabled>true</enabled>"
            f"<enterpriseSubscription>{'true' if enterprise else 'false'}</enterpriseSubscription>"
            "</ipPhoneServices>"
        )
        body = await self._call("addIpPhoneServices", inner, resend=resend)
        returned = soap.find(body, "return")
        uuid = (returned.text or "").strip().strip("{}").lower() if returned is not None else ""
        if not uuid:
            raise soap.CucmError("addIpPhoneServices returned no uuid")
        return uuid

    async def update_phone_service(self, uuid: str, changes: Mapping[str, str], *, resend: bool = True) -> None:
        """updateIpPhoneServices: only the given fields (UPDATE_FIELDS, sent in the
        schema's order). Enterprise Subscription cannot change after creation.

        resend=False sends one attempt (see _call). The line services pass it: their
        rule is that a write which may have been done is settled by a read, never
        sent again. The admin site keeps resending."""
        unknown = set(changes) - set(UPDATE_FIELDS)
        if unknown or not changes:
            raise ValueError(f"nothing or unknown fields to update: {sorted(unknown)}")
        fields = "".join(f"<{f}>{escape(changes[f])}</{f}>" for f in UPDATE_FIELDS if f in changes)
        await self._call("updateIpPhoneServices", f"<uuid>{{{escape(uuid)}}}</uuid>{fields}", resend=resend)

    async def remove_phone_service(self, uuid: str, *, resend: bool = True) -> None:
        """removeIpPhoneServices. What CUCM does with a service that still has
        subscriptions was never tried: the subscription rows' foreign key to it is
        "restrict", with no cascade, and delete triggers exist (as measured on CUCM), so it
        may refuse, or delete the rows itself. The line services therefore delete a
        service only once a fresh count finds none of its rows left. The admin site's
        Remove from CUCM still sends it for a service that has subscriptions, after
        showing their count: that case is the untested one.

        resend=False sends one attempt (see _call); the line services pass it. The
        admin site keeps resending."""
        await self._call("removeIpPhoneServices", f"<uuid>{{{escape(uuid)}}}</uuid>", resend=resend)

    async def get_phone_services(self, name: str, *, sleep: bool = True) -> tuple[PhoneEntry, ...]:
        """getPhone, the services only: the phone's subscription list, in getPhone's
        order. A normal read, resent like the others (see _call), so it also renews the
        session cookie just before a write; sleep=False for the reads made under the
        line services' write lock.

        Only return/phone/services/service is read, so a `service` element anywhere
        else in the answer is never taken for an entry. No <services> there raises
        PhoneReadError: what getPhone gives for a phone with no subscription was never
        seen, and an empty list read from a partial answer would be written back as
        the phone's whole list. An empty <services> gives ().

        An entry's content never raises: a uuid that is absent or not a pkid comes
        back as None, a button that is absent or not 1 to 9 ASCII digits as None, a
        missing text as "". The line services hold such a phone instead of writing it.
        The texts (service name, name, URL, URL label, ASCII name) are kept exactly as
        CUCM gives them, edge whitespace included, so that an entry goes back value for
        value and a read after a write sees what CUCM holds."""
        tags = "".join(f"<{f}/>" for f in SERVICE_FIELDS)  # a read's returnedTags: empty by design
        body = await self._call(
            "getPhone",
            f"<name>{escape(name)}</name><returnedTags><services><service>{tags}</service></services></returnedTags>",
            sleep=sleep,
        )
        services = body
        for step in ("getPhoneResponse", "return", "phone", "services"):
            found = soap.children(services, step)
            if len(found) != 1:
                raise PhoneReadError(f"getPhone {name}: {len(found)} <{step}> where one was expected")
            services = found[0]
        return tuple(_phone_entry(el) for el in soap.children(services, "service"))

    async def update_phone_services(self, name: str, entries: Sequence[PhoneEntry]) -> None:
        """updatePhone with <name> and <services> only: the phone's whole subscription
        list. CUCM replaces it (it deletes the phone's rows and creates them again), and
        the phone restarts within seconds (as measured). So it is always one attempt (see
        _call): a resend could restart the phone again, and a list that may have been
        written is settled by reading the phone back.

        Each entry is written as the lists CUCM accepted were in the measurements:
        telecasterServiceName with uuid="{UPPER}", name, url, urlButtonIndex (0), then
        serviceNameAscii only when it is not empty. Nothing else, never an empty
        element, never xsi:nil: an xsi:nil updatePhone broke a phone's record in a
        test.

        Refused with ValueError, before anything is sent: no device name; an empty
        list (what CUCM does with an empty <services> was never tried); an empty value
        (no uuid or one that is not a pkid, no service name, name or URL, a blank
        ASCII name); xsi:nil anywhere; and a Service URL button entry (a button other
        than 0, or a urlLabel), which the line services never write. The messages
        give the entry's place, never its names."""
        if not name.strip():
            raise ValueError("updatePhone refused, nothing sent: no device name")
        if not entries:
            raise ValueError(f"updatePhone {name} refused, nothing sent: an empty list of services")
        parts = [_service_xml(name, place, entry) for place, entry in enumerate(entries, 1)]
        inner = f"<name>{escape(name)}</name><services>{''.join(parts)}</services>"
        if "xsi:nil" in inner or _EMPTY_ELEMENT.search(inner):
            raise ValueError(f"updatePhone {name} refused, nothing sent: an empty element or xsi:nil in the body")
        await self._call("updatePhone", inner, resend=False)

    async def ccm_version(self) -> str:
        body = await self._call("getCCMVersion", "<processNodeName></processNodeName>")
        version = soap.find(body, "version")
        if version is None or not version.text:
            raise soap.CucmError("getCCMVersion returned no version")
        return version.text.strip()


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _raw_text(el: Element, name: str) -> str:
    """A child's text exactly as CUCM gives it, edge whitespace included ("" when absent)."""
    found = soap.child(el, name)
    return "" if found is None else found.text or ""


def _phone_entry(el: Element) -> PhoneEntry:
    """One getPhone <service>. Never raises over its content (see get_phone_services). The texts
    are kept exactly as CUCM gives them, never stripped: an entry is sent back value for value,
    and the checks after a write compare what CUCM holds. Only the uuid and the button are read
    without their edge whitespace."""
    service = soap.child(el, "telecasterServiceName")
    uuid = (service.get("uuid") or "").strip().strip("{}").lower() if service is not None else ""
    button = soap.child_text(el, "urlButtonIndex") or ""
    return PhoneEntry(
        uuid=uuid if _UUID_RE.fullmatch(uuid) else None,
        service_name=_raw_text(el, "telecasterServiceName"),
        name=_raw_text(el, "name"),
        url=_raw_text(el, "url"),
        button=int(button) if _BUTTON_RE.fullmatch(button) else None,
        label=_raw_text(el, "urlLabel"),
        ascii=_raw_text(el, "serviceNameAscii"),
    )


def _service_xml(device: str, place: int, entry: PhoneEntry) -> str:
    """One updatePhone <service>, or ValueError (see update_phone_services)."""
    def refused(why: str) -> ValueError:
        return ValueError(f"updatePhone {device} refused, nothing sent: entry {place} {why}")

    uuid = (entry.uuid or "").strip().strip("{}").lower()
    if not _UUID_RE.fullmatch(uuid):
        raise refused("has a uuid that is not a pkid" if uuid else "has no service uuid")
    for what, value in (("service name", entry.service_name), ("name", entry.name), ("URL", entry.url)):
        if not value.strip():
            raise refused(f"has an empty {what}")
    if entry.button != 0 or entry.label:
        raise refused("is a Service URL button (a button other than 0, or a URL label)")
    if entry.ascii and not entry.ascii.strip():
        raise refused("has a blank ASCII name")
    xml = (
        f"<service><telecasterServiceName uuid={quoteattr('{' + uuid.upper() + '}')}>"
        f"{escape(entry.service_name)}</telecasterServiceName>"
        f"<name>{escape(entry.name)}</name><url>{escape(entry.url)}</url><urlButtonIndex>0</urlButtonIndex>"
    )
    if entry.ascii:
        xml += f"<serviceNameAscii>{escape(entry.ascii)}</serviceNameAscii>"
    return xml + "</service>"
