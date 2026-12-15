"""The entries one shared Stalwart address book gives.

Stalwart keeps the vCards that CardDAV clients upload and serves them over JMAP
as JSContact cards (RFC 9553, mapped as RFC 9555 says):
- name.full comes from FN (an FN with a LANGUAGE goes to localizations.<lang>
  ["name/full"]), name.components (surname, given...) from N; a card may have
  either, both or none;
- each TEL is a phones entry {number, contexts, features, label}: "cell" gives
  features.mobile, "work" contexts.work, "home" contexts.private, "fax" features.fax;
  number is the TEL value as written (a "tel:" URI, separators, ";ext=" possible);
  Apple's labels arrive as written ("_$!<Mobile>!$_");
- organizations from ORG; kind "group" for a contact group.

An entry per callable number: the number goes through the same rules as CSV files
(contacts.contact_number); fax-only and pager-only numbers are left out, and so are
group cards and cards with no name. A card's phones keep the card's own order.

read_book() reads a whole book, 500 cards at a time (Stalwart answers
requestTooLarge beyond maxObjectsInGet), and says so when the book is no longer
shared with Cisco PDM (`Gone`). Only a clear answer gives Gone: the owner shares no
book any more, or the server lists the book as not found. Anything else unclear
is a StalwartError, and what was read before stays.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ciscopdm.contacts import Contact, clean_text, contact_number, kind_of
from ciscopdm.stalwart.books import READ, more_rights, readable
from ciscopdm.stalwart.client import (
    NOT_SHARED,
    JmapClient,
    MethodError,
    StalwartError,
    as_dict,
    as_list,
    result,
)

CARD_PROPERTIES = ["id", "kind", "name", "localizations", "phones", "organizations"]
_APPLE_LABEL = re.compile(r"_\$!<(.*)>!\$_")
_NOT_CALLABLE = {"fax", "pager"}
MAX_NAME = 100  # characters kept of a name (phones show 32)
MAX_PHONES_PER_CARD = 10  # entries kept per card
MAX_PHONES_LOOKED_AT = 100  # phones looked at per card (a card written to be expensive stays cheap)
MAX_ENTRIES = 20_000  # as for CSV files
MAX_CARDS = 100_000  # cards looked at (most may give no entry): a book that never ends is refused
MAX_RESTARTS = 2  # the book changed while it was read: read it again from the start


@dataclass(frozen=True)
class BookRead:
    contacts: list[Contact]
    cards: int  # cards read
    skipped: int  # cards that give no entry (no name, or no number Cisco PDM can dial)
    state: str  # the owner's ContactCard state when it was read


@dataclass(frozen=True)
class Gone:
    reason: str  # why the book is no longer readable: no longer shared, or deleted


class NotReadOnly(StalwartError):
    """Cisco PDM may do more than read this book: it is not read (what was read before stays).
    `words`: what more, in words (books.RIGHT_WORDS); str(): for the CLI and the log."""

    def __init__(self, book_id: str, rights: Iterable[str]) -> None:
        self.words = more_rights(rights)
        super().__init__(f"book {book_id}: Cisco PDM may also {', '.join(self.words)} there: not read; "
                         "share it again read-only")


def _text(value: Any) -> str:
    return clean_text(str(value)[: MAX_NAME * 4])[:MAX_NAME] if value else ""


def card_name(card: Mapping[str, Any]) -> str:
    """The name phones show: FN as written, else “given surname” from N, else the
    organization."""
    name = as_dict(card.get("name"))
    full = _text(name.get("full"))
    if full:
        return full
    localized = as_dict(card.get("localizations"))
    for lang in sorted(localized):
        full = _text(as_dict(localized[lang]).get("name/full"))
        if full:
            return full
    parts: dict[str, list[str]] = {}
    for comp in as_list(name.get("components")):
        if isinstance(comp, dict) and comp.get("value"):
            parts.setdefault(str(comp.get("kind")), []).append(_text(comp["value"]))
    built = " ".join(v for kind in ("given", "given2", "surname", "surname2") for v in parts.get(kind, ()) if v)
    if built:
        return built[:MAX_NAME]
    for org in _values(card.get("organizations")):
        if org.get("name"):
            return _text(org["name"])
    return ""


def phone_kind(phone: Mapping[str, Any]) -> str | None:
    features = {k for k, v in as_dict(phone.get("features")).items() if v is True}
    contexts = {k for k, v in as_dict(phone.get("contexts")).items() if v is True}
    if "mobile" in features:
        return "mobile"
    if "private" in contexts:
        return "home"
    if "work" in contexts:
        return "work"
    label = _text(phone.get("label"))
    apple = _APPLE_LABEL.fullmatch(label)
    return kind_of(apple.group(1) if apple else label)


def raw_number(value: str) -> str:
    """The number in a TEL value: "tel:+33-1-23-45-67-89;ext=12" -> "+33-1-23-45-67-89"."""
    text = value.strip()[:100]
    if text[:4].lower() == "tel:":
        text = text[4:].split(";", 1)[0]
    return text


def card_contacts(card: Mapping[str, Any], region: str, outside_prefix: str = "") -> list[Contact]:
    """The entries of one card: one per callable number, in the card's order."""
    if card.get("kind") == "group":
        return []
    name = card_name(card)
    if not name:
        return []
    out: list[Contact] = []
    seen: set[str] = set()
    for phone in list(_values(card.get("phones")))[:MAX_PHONES_LOOKED_AT]:
        if len(out) >= MAX_PHONES_PER_CARD:
            break
        features = {k for k, v in as_dict(phone.get("features")).items() if v is True}
        if features and features <= _NOT_CALLABLE:
            continue
        number = phone.get("number")
        if not isinstance(number, str):
            continue
        parsed = contact_number(raw_number(number), region, outside_prefix)
        if parsed is None or parsed[0] in seen:
            continue
        seen.add(parsed[0])
        out.append(Contact(name, parsed[0], parsed[1], phone_kind(phone)))
    return out


def _values(value: Any) -> Iterable[Mapping[str, Any]]:
    """The entries of a JSContact map ({"k1": {...}, ...}) in the card's own order."""
    return [v for v in as_dict(value).values() if isinstance(v, dict)]


def _convert(cards: list[Any], region: str, outside_prefix: str) -> tuple[list[Contact], int, int]:
    contacts: list[Contact] = []
    read = skipped = 0
    for card in cards:
        if not isinstance(card, dict):
            continue
        read += 1
        found = card_contacts(card, region, outside_prefix)
        if found:
            contacts.extend(found)
        else:
            skipped += 1
    return contacts, read, skipped


async def read_book(
    client: JmapClient, account_id: str, book_id: str, region: str, outside_prefix: str = "",
) -> BookRead | Gone:
    """Read every card of a shared book. Gone when the book is no longer shared with
    Cisco PDM (or was deleted); NotReadOnly when Cisco PDM may do more than read it;
    StalwartError when it cannot be read now."""
    session = await client.session()
    if session.max_calls < 3:
        raise StalwartError(f"the server takes {session.max_calls} method call(s) per request; Cisco PDM needs 3")
    page = min(session.max_objects, 500)
    for _ in range(MAX_RESTARTS + 1):
        contacts: list[Contact] = []
        cards = skipped = 0
        marker: str | None = None
        position = 0
        while True:
            calls = [
                ("AddressBook/get", {"accountId": account_id, "ids": [book_id], "properties": ["id", "myRights"]}, "b"),
                ("ContactCard/query", {"accountId": account_id, "filter": {"inAddressBook": book_id},
                                       "position": position, "limit": page, "calculateTotal": True}, "q"),
                ("ContactCard/get", {"accountId": account_id, "properties": CARD_PROPERTIES,
                                     "#ids": {"resultOf": "q", "name": "ContactCard/query", "path": "/ids"}}, "g"),
            ]
            responses = await client.call(calls)
            try:
                book = result(responses, "b", "AddressBook/get")
            except MethodError as exc:
                if exc.type in NOT_SHARED:
                    return Gone("no longer shared with Cisco PDM")
                raise
            gone = _check_book(book, book_id)
            if gone is not None:
                return gone
            query = result(responses, "q", "ContactCard/query")
            got = result(responses, "g", "ContactCard/get")
            state = got.get("state") if isinstance(got.get("state"), str) else ""
            now = query.get("queryState") if isinstance(query.get("queryState"), str) else state
            if not now:
                raise StalwartError("ContactCard/query gives no queryState: the book cannot be read consistently")
            if marker is None:
                marker = now
            elif now != marker:
                break  # the book changed between two pages: start again
            ids, listed, total = _page(query, got, book_id)
            found, read, none = await asyncio.to_thread(_convert, listed, region, outside_prefix)
            contacts.extend(found)
            cards, skipped = cards + read, skipped + none
            if len(contacts) > MAX_ENTRIES:
                raise StalwartError(f"book {book_id}: more than {MAX_ENTRIES} entries")
            if position > MAX_CARDS:
                raise StalwartError(f"book {book_id}: more than {MAX_CARDS} cards")
            position += len(ids)
            limit = query.get("limit")
            if isinstance(limit, int) and 0 < limit < page:
                page = limit  # the server caps a query page (maxQueryResults) below what was asked
            if position >= total:
                return BookRead(contacts, cards, skipped, state)
            if not ids:  # fewer cards than the server counted: an odd answer, not the end
                raise StalwartError(f"book {book_id}: {position} of {total} cards given, then none")
    raise StalwartError(f"book {book_id} kept changing while it was read; tried again later")


def _page(query: Mapping[str, Any], got: Mapping[str, Any], book_id: str) -> tuple[list[str], list[dict], int]:
    """The ids, cards and total of one page. An incomplete or malformed page is an error,
    never "no cards": the copy of the book would be emptied."""
    ids = query.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise StalwartError(f"book {book_id}: malformed ContactCard/query answer (ids)")
    total = query.get("total")  # asked for (calculateTotal): the end of the book is never guessed
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise StalwartError(f"book {book_id}: malformed ContactCard/query answer (total)")
    listed = got.get("list")
    if not isinstance(listed, list) or not all(isinstance(c, dict) for c in listed):
        raise StalwartError(f"book {book_id}: malformed ContactCard/get answer (list)")
    missing = as_list(got.get("notFound"))
    if len(listed) + len(missing) != len(ids):
        raise StalwartError(f"book {book_id}: ContactCard/get gave {len(listed)} of {len(ids)} cards")
    return ids, listed, total


def _check_book(book: Mapping[str, Any], book_id: str) -> Gone | None:
    """Gone when the server says the book is not found; NotReadOnly when Cisco PDM has
    more rights on it; StalwartError when the answer says neither."""
    if book_id in as_list(book.get("notFound")):
        return Gone("no longer shared with Cisco PDM, or deleted")
    for entry in as_list(book.get("list")):
        if isinstance(entry, dict) and entry.get("id") == book_id:
            rights = frozenset(str(k) for k, v in as_dict(entry.get("myRights")).items() if v is True)
            if not readable(rights):
                if READ not in rights:
                    raise StalwartError(f"book {book_id}: Cisco PDM may not read it (rights {sorted(rights)})")
                raise NotReadOnly(book_id, rights)
            return None
    raise StalwartError(f"book {book_id}: the server neither lists it nor says it is gone")
