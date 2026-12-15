"""HTTP handlers for the phone screens.

    GET /phone/dir?name=SEP...&d=33...           a directory (first page)
    GET /phone/dir?name=SEP...&d=33...&p=2       another page
    GET /phone/dir?name=SEP...&d=33...&q=dup     search by name (n=0612 searches by number)
    GET /phone/search?name=SEP...&d=33...        the search form
    GET /phone/dir?d=k7m2q9x4tz3b&name=SEP...    an additional directory, its own CUCM IP Phone Service

d= is a directory: a number's digits (33...) or an additional directory's key (k7m2q9x4tz3b).
Each directory is a CUCM IP Phone Service of its own: the phone's Directories key shows CUCM's
own list of them (on 7900 phones, after the missed, received and placed calls).
The key of a deleted directory (shared_gone: never reused) gets “Directory deleted”,
whatever its form (a personal directory's key, u7m2q9x4tz3bk, since they were removed).

Every request is checked: the phone must be a desk phone known to CUCM,
registered from the request's source IP. A line directory opens only on a
phone that has the line now, with contacts or not, and whether Cisco PDM has a directory
for the number or not (it shows « Ce répertoire est vide. »): every line's number gets a
CUCM IP Phone Service listed by the phones that have the line (cucm/lineservices.py). A
number the phone does not have now first gets who is logged in where (Extension Mobility)
read again, when older than a few seconds and at most every few seconds (server.GATE_EM_*):
a login or logout since may have given it the line, and CUCM gives a phone the services of
the profile logged in on it. So do the phones whose logins read since the inventory
disagree with it, before those logins decide their lines (access.py). When that
read could not be made in time, the phone is asked to try again (CUCM unreachable: told so),
whatever the number it asked for. An additional directory
opens only on a phone CUCM shows its IP Phone Service on (State.shared_access:
subscribed, or Enterprise Subscription; phones.check_subscriptions), as Cisco PDM
last read CUCM's subscriptions, read again at once when a phone is refused. The
answer is always HTTP 200 with an XML object, because phones show nothing useful
for HTTP errors.

Language: every page, the refusals included, is in the language of the phone the
request names, as CUCM's User Locale gives it (State.phone_language; texts.py). The
phone's Accept-Language header never decides: it is only compared with it, in the log.

Navigation: the phone keeps a stack of the pages it loaded, and its Exit key
("Back" on an English phone) goes back to the last page on that stack. Pages that are already
expired when they load are not stacked, so only each directory's first page
is: "Back" from page 3 or from search results goes back to the directory's
first page, and from there to the phone's own Directories list.
"""

from __future__ import annotations

import logging
import math
import re
import time
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from ciscopdm.access import PhoneLines, phone_lines
from ciscopdm.phone import xml
from ciscopdm.phone.language import negotiate
from ciscopdm.phone.texts import TEXTS, kind_names, language_reason, results
from ciscopdm.proxy import client_ip
from ciscopdm.store import is_shared

if TYPE_CHECKING:
    from ciscopdm.server import State

log = logging.getLogger(__name__)

NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,50}$")
DIGITS_RE = re.compile(r"^[0-9]{4,15}$")
PAGE = xml.MAX_DIRECTORY_ENTRIES
MAX_QUERY = 40
# Already expired, so the phone does not stack the page. 8800 phones need a date after 1970.
EXPIRED = "Sat, 01 Jan 2000 00:00:00 GMT"

# Fixed softkey positions: a key never moves from one page to the next. The 8845
# shows 4 softkeys at a time, so Back stays in the first four.
POS_DIAL, POS_NEXT, POS_PREV, POS_BACK, POS_SEARCH, POS_EDIT = 1, 2, 3, 4, 5, 6

# What a phone says about itself, logged once per phone: it tells, for the 7925
# and 7975 in particular, which model and firmware asked and which character set
# they accept, without anyone reading a screen.
PHONE_HEADERS = (
    "x-ciscoipphonemodelname",
    "x-ciscoipphonesdkversion",
    "x-ciscoipphonedisplay",
    "accept-charset",
    "accept-language",
    "user-agent",
)
MAX_SEEN = 10_000


def _xml(body: str, *, stacked: bool) -> Response:
    headers = None if stacked else {"Expires": EXPIRED}
    return Response(body, media_type="text/xml; charset=utf-8", headers=headers)


class PhoneViews:
    def __init__(self, state: State) -> None:
        self.state = state
        self._seen: set[str] = set()  # phones whose headers were logged
        # A phone whose Accept-Language names another language than CUCM's, as Cisco PDM last read
        # CUCM: phone key -> (CUCM's language, the header's, the read of CUCM it was last seen
        # under: State.inventory_reads). Only the same mismatch under the next read too tells a
        # wrong precedence rule from a change in CUCM since a read (an Extension Mobility login or
        # logout, a User Locale changed): a hot-desk phone is often used once per login.
        self._pending: dict[str, tuple[str, str, int]] = {}
        # (phone, its screens' language, the one its Accept-Language names) already warned about
        self._mismatches: set[tuple[str, str, str]] = set()

    def routes(self) -> list[Route]:
        return [
            Route("/phone/dir", self.directory),
            Route("/phone/search", self.search),
        ]

    # ----- helpers ------------------------------------------------------

    def _url(self, page: str, **params: str | int) -> str:
        return f"{self.state.cfg.web.phone_base_url}/phone/{page}?{urlencode(params)}"

    def _language(self, request: Request) -> str:
        """The language of this request's pages: that of the phone it names (its CUCM User
        Locale), refusals included. A name no phone has gets the enterprise parameter
        Default User Locale's, else the Default Screen Language (State.phone_language)."""
        return self.state.phone_language(request.query_params.get("name", ""))[0]

    def _text(self, lang: str, title_key: str, message: str, softkeys=()) -> Response:
        t = TEXTS[lang]
        keys = list(softkeys) or [xml.SoftKey(t["back"], "SoftKey:Exit")]
        return _xml(xml.text(t[title_key], "", message, keys), stacked=False)

    def _denied(self, lang: str) -> Response:
        return self._text(lang, "denied_title", TEXTS[lang]["denied"])  # the reason goes to the log only

    def _starting(self, lang: str) -> Response:
        return self._text(lang, "starting_title", TEXTS[lang]["starting"])

    async def _guard(self, request: Request, lang: str, *, lines: bool = True) -> PhoneLines | Response:
        """Check the request; return the phone's lines (whose directories it may open) or the page
        to send instead. `lines`: the request depends on the phone's lines (a line directory), not
        only on an additional directory's subscription check (which reads CUCM again its own way)."""
        state = self.state
        name = request.query_params.get("name", "")
        if not NAME_RE.match(name):
            log.warning("refused: invalid phone name %r", name[:60])
            return self._denied(lang)
        if not name.upper().startswith(state.cfg.phones.device_prefixes):
            log.warning("refused %s: not a desk phone (phones.device_prefixes)", name)
            return self._denied(lang)
        if state.inventory is None or not state.registrations_loaded:
            return self._starting(lang)
        forwarded = ", ".join(request.headers.getlist("x-forwarded-for")) or None
        peer = request.client.host if request.client else None
        ip = client_ip(peer, forwarded, state.cfg.web.trusted_proxies, via_socket=bool(state.cfg.web.listen_socket))
        if ip is None:
            log.warning("refused %s: no usable client address (peer %s, X-Forwarded-For %r)", name, peer, forwarded)
            return self._denied(lang)
        verdict = await state.registrations.verify(name, ip)
        if not verdict.allowed:
            log.warning("refused %s from %s: %s", name, ip, verdict.value)
            return self._denied(lang)
        await self._log_headers(name, request)
        found = self._directories(name)
        if lines and found.device is not None and not state.em_agrees(name, found.device):
            # Logins read since the inventory disagree with it: read them again (when old) before
            # they decide what the phone may open; the user may have logged out again since.
            verdict = await state.gate_em_logins()
            if verdict != "fresh":
                return self._em_unknown(lang, name, verdict)
            found = self._directories(name)
        return found

    def _directories(self, name: str) -> PhoneLines:
        """The phone's lines now, whose directories it may open (an Extension Mobility login or
        logout read since the inventory: State.current_lines)."""
        state = self.state
        found = phone_lines(state.inventory, name)
        if found.device is not None and not state.em_agrees(name, found.device):
            found = phone_lines(state.inventory, name, state.current_lines(name, found.device))
        return found

    def _em_unknown(self, lang: str, name: str, verdict: str) -> Response:
        """Who is logged in where could not be read in time: try again, or CUCM is unreachable."""
        log.info("%s: who is logged in where not read in time (%s)", name, verdict)
        return self._text(lang, "starting_title", TEXTS[lang]["unavailable" if verdict == "unavailable" else "retry"])

    async def _log_headers(self, name: str, request: Request) -> None:
        """What an accepted phone says about itself, once per phone, with the language CUCM
        gives it and why. Its Accept-Language never chooses the language. When it names
        another of Cisco PDM's languages, the log says so (INFO): the phone may only be ahead
        of Cisco PDM's last read of CUCM (an Extension Mobility login, a User Locale changed
        since). When the same mismatch is seen under the next read of CUCM too, and who is
        logged in where on it has not changed since (read again then), a warning, once per
        (phone, CUCM's language, the header's): that is how a precedence rule Cisco PDM gets
        wrong would show."""
        key = name.upper()
        lang, locale, source = self.state.phone_language(name)
        reason = language_reason(lang, locale, source)
        if key not in self._seen and len(self._seen) < MAX_SEEN:
            self._seen.add(key)
            said = ", ".join(f"{h}={request.headers[h][:80]!r}" for h in PHONE_HEADERS if h in request.headers)
            log.info("phone %s says: %s; its screens: %s", name, said or "nothing about itself", reason)
        header = request.headers.get("accept-language")
        asked = negotiate(header.replace("_", "-")) if header else None  # an 8845 sends fr_FR
        inventory = self.state.inventory
        if asked is None or inventory is None:
            return
        if asked == lang:
            self._pending.pop(key, None)  # they agree (again): CUCM was read since, or the phone went back
            return
        mismatch = (key, lang, asked)
        if mismatch in self._mismatches or len(self._mismatches) >= MAX_SEEN:
            return
        ago = max(0, round(time.time() - inventory.loaded_at))
        read = self.state.inventory_reads
        last = self._pending.get(key)
        if last is not None and last[:2] == (lang, asked):
            if last[2] == read:
                return  # already seen under this read of CUCM
            if last[2] == read - 1:
                # Under two consecutive reads. A hot-desk phone may still be ahead of the last one
                # (logged in or out since): who is logged in where is read again (at most once a
                # minute) before saying Cisco PDM is wrong.
                await self.state.fresh_em_logins()
                if self.state.em_agrees(name, inventory.device(name)):
                    del self._pending[key]
                    self._mismatches.add(mismatch)
                    log.warning("phone %s asks in %s (Accept-Language %r) but its CUCM User Locale gives %s in two "
                                "consecutive reads of CUCM (the latest %d s ago): its screens follow CUCM",
                                name, asked, header[:80], reason, ago)
                    return
        # First seen, another mismatch, or seen again only after reads it was not seen under (or
        # with an Extension Mobility login changed since the last read): wait for the next read.
        if last is not None or len(self._pending) < MAX_SEEN:
            self._pending[key] = (lang, asked, read)
            log.info("phone %s asks in %s (Accept-Language %r) but its CUCM User Locale, as read %d s ago, gives "
                     "%s: its screens follow CUCM (a warning follows if CUCM's next read still gives it)",
                     name, asked, header[:80], ago, reason)

    async def _directory_param(self, request: Request, found: PhoneLines, lang: str) -> str | Response:
        """The directory asked for, or the page to send instead."""
        digits = request.query_params.get("d", "")
        name = request.query_params.get("name")
        index = self.state.index
        if DIGITS_RE.fullmatch(digits):
            number = "+" + digits
            now = "yes" if number in found.lines else await self._line_now(name, found, number)
            if now in ("retry", "unavailable"):
                return self._em_unknown(lang, name, now)
            if now == "yes":
                # One of its lines. A directory without contacts (none yet, or none any more, or no
                # directory in Cisco PDM) is listed by its CUCM service all the same: it opens empty.
                if not index.list(number):
                    log.info("%s opened the directory of its line %s, which has no contacts now", name, number)
                return number
        if is_shared(digits) and digits in index.labels:
            return await self._shared(digits, name, found, lang)  # its own CUCM service
        if digits in index.gone:
            # Deleted while its service was still on the phone (keys are never
            # reused); also the old s1, s2... keys from before random keys, and the
            # personal directories' keys (migration 13), whatever their form.
            log.info("%s asked for directory %s, which no longer exists", name, digits)
            return self._text(lang, "gone_title", TEXTS[lang]["gone"])
        log.warning("%s asked for directory %r, which it may not see", name, digits[:20])
        return self._denied(lang)

    async def _line_now(self, name: str, found: PhoneLines, number: str) -> str:
        """Does the phone have this line now, though not in the lines Cisco PDM has for it? "yes",
        "no", "retry" or "unavailable" (State.gate_em_logins). Who is logged in where (Extension
        Mobility) is read again first: a user who logged in since has the profile's lines, and the
        phone lists the profile's services. That is done whatever the number, so that the answer
        never tells which numbers a profile has (reads stay at one every GATE_EM_EVERY_SECONDS)."""
        if found.device is None or self.state.inventory is None:
            return "no"
        verdict = await self.state.gate_em_logins()
        if number in self._directories(name).lines:
            return "yes"
        return "no" if verdict == "fresh" else verdict

    async def _shared(self, key: str, name: str, found: PhoneLines, lang: str) -> str | Response:
        """An additional directory opens on the phones CUCM shows its service on."""
        state = self.state
        # During an Extension Mobility login the phone has the profile's services.
        profile = state.em_profile(name, found.device)
        verdict = state.shared_access(key, profile or name)
        if verdict != "ok":
            await state.recheck_services()  # subscribed, or logged in or out, a moment ago?
            profile = state.em_profile(name, found.device)
            verdict = state.shared_access(key, profile or name)
        if verdict == "ok":
            return key
        if verdict == "starting":
            return self._starting(lang)
        if verdict == "stale":
            log.warning("refused %s for %s: CUCM's subscriptions not read for over %d s", name, key,
                        self.state.cfg.cucm.registration_max_age_seconds)
            return self._text(lang, "starting_title", TEXTS[lang]["unavailable"])
        if profile:
            log.warning("%s refused for %s: Extension Mobility profile %s not subscribed in CUCM", name, key, profile)
        else:
            log.warning("%s refused for %s: not subscribed in CUCM", name, key)
        return self._denied(lang)

    # ----- pages --------------------------------------------------------

    async def directory(self, request: Request) -> Response:
        lang = self._language(request)
        found = await self._guard(request, lang, lines=not is_shared(request.query_params.get("d", "")))
        if isinstance(found, Response):
            return found
        number = await self._directory_param(request, found, lang)
        if isinstance(number, Response):
            return number
        params = request.query_params
        try:
            page = max(1, int(params.get("p", "1")))
        except ValueError:
            page = 1
        query = (params.get("q", "").strip() or params.get("n", "").strip())[:MAX_QUERY] or None
        # Only the directory's entry page (no page number, no search, even empty) stays on the stack.
        stacked = not ({"p", "q", "n"} & set(params.keys()))
        return self._page(lang, params["name"], number, page, query, stacked=stacked)

    async def search(self, request: Request) -> Response:
        lang = self._language(request)
        found = await self._guard(request, lang, lines=not is_shared(request.query_params.get("d", "")))
        if isinstance(found, Response):
            return found
        number = await self._directory_param(request, found, lang)
        if isinstance(number, Response):
            return number
        t = TEXTS[lang]
        form = xml.input_form(
            t["search_title"],
            t["search_prompt"],
            self._url("dir", name=request.query_params["name"], d=number.lstrip("+")),
            [xml.InputItem(t["name_field"], "q", "A"), xml.InputItem(t["number_field"], "n", "T")],
        )
        return _xml(form, stacked=False)

    def _page(self, lang: str, name: str, number: str, page: int, query: str | None, *, stacked: bool) -> Response:
        t, index = TEXTS[lang], self.state.index
        digits = number.lstrip("+")
        entries = index.search(number, query) if query else list(index.list(number))
        pages = max(1, math.ceil(len(entries) / PAGE))
        page = min(page, pages)
        search_url = self._url("search", name=name, d=digits)
        if not entries:
            message = t["no_result"].format(query=query) if query else t["empty"]
            text_keys = [xml.SoftKey(t["search"], search_url, 1), xml.SoftKey(t["back"], "SoftKey:Exit", 2)]
            return _xml(xml.text(index.label(number), t["empty_title"], message, text_keys), stacked=False)
        search_key = xml.SoftKey(t["search"], search_url, POS_SEARCH)

        extra = {"q": query} if query else {}
        keys = [xml.SoftKey(t["dial"], "SoftKey:Dial", POS_DIAL)]
        if page < pages:
            keys.append(xml.SoftKey(t["next"], self._url("dir", name=name, d=digits, p=page + 1, **extra), POS_NEXT))
        if page > 1:
            keys.append(xml.SoftKey(t["prev"], self._url("dir", name=name, d=digits, p=page - 1, **extra), POS_PREV))
        keys += [xml.SoftKey(t["back"], "SoftKey:Exit", POS_BACK), search_key,
                 xml.SoftKey(t["edit"], "SoftKey:EditDial", POS_EDIT)]

        prompt = results(lang, len(entries)) if query else t["page"].format(page=page, pages=pages)
        chunk = entries[(page - 1) * PAGE : page * PAGE]
        kinds = kind_names(lang)  # “Dupont Jean (mob)”, in the phone's language
        body = xml.directory(index.label(number), prompt, [(e.shown(kinds), e.telephone) for e in chunk], keys)
        return _xml(body, stacked=stacked)
