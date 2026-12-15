"""The address books shared with Cisco PDM on one Stalwart server.

Every owner that shares something with Cisco PDM's account is an account in its
JMAP session; AddressBook/get on that account lists only the books shared with
Cisco PDM, with Cisco PDM's rights on each. Principal/get with those accounts' ids
gives the owners' addresses (and descriptions) in one call.

Cisco PDM reads only books it may just read. A book where it may also write,
delete or share (a share made with more rights, or a book of a group Cisco PDM is
a member of: members have the owner's rights) is reported, not read: the share
must be set up again read-only. Rights are decided per book: Stalwart's
account-level isReadOnly turns false as soon as any one share to Cisco PDM (a
calendar, another book) allows writing.

Whether a book is still shared is only decided from a complete answer: an owner
whose books could not be listed now (an error other than "no book shared", or a
malformed answer) keeps its books as they were (`Discovery.unknown`).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from ciscopdm.stalwart.client import (
    CONTACTS,
    NOT_SHARED,
    JmapClient,
    MethodError,
    StalwartError,
    as_dict,
    as_list,
    result,
    short,
)

READ = "mayRead"
EXTRA_RIGHTS = ("mayWrite", "mayDelete", "mayShare", "maySetMetadata")

# Why a book is not read (Refused.reason: the CLI, and the Stalwart page's "Why" column).
RIGHT_WORDS = {"mayWrite": "write", "mayDelete": "delete", "mayShare": "share",
               "maySetMetadata": "change metadata"}
MORE_RIGHTS = ("Cisco PDM may also {extra} there (a share with more rights, or a group Cisco PDM belongs to): "
               "not read; share it again read-only")
UNREADABLE = ("listed as shared, but Cisco PDM may not read it (rights: {rights}): not read; share it again "
              "read-only")
NO_RIGHT = "none"


@dataclass(frozen=True)
class SharedBook:
    server: str  # the Stalwart server's name (System > Stalwart Servers)
    account_id: str  # the owner's JMAP account id
    owner: str  # the owner's account name: its primary address
    owner_name: str  # its Principal description (with AD: the LDAP description; often empty)
    book_id: str
    name: str
    rights: frozenset[str]  # Cisco PDM's rights that are true ("mayRead"...)

    @property
    def key(self) -> tuple[str, str, str]:
        return self.server, self.account_id, self.book_id


@dataclass(frozen=True)
class Refused:
    account_id: str
    owner: str
    reason: str
    book_id: str | None = None  # None: the whole account
    book_name: str = ""
    kind: str = "rights"  # "rights": Cisco PDM may do more than read; "unreadable": listed, but not readable
    rights: frozenset[str] = frozenset()  # Cisco PDM's rights that are true ("mayRead"...)


def more_rights(rights: Iterable[str]) -> list[str]:
    """Cisco PDM's rights beyond reading, in words (RIGHT_WORDS)."""
    rights = set(rights)
    return [RIGHT_WORDS[r] for r in EXTRA_RIGHTS if r in rights]


def refusal(kind: str, rights: frozenset[str]) -> str:
    """Why a book with these rights is not read (Refused.reason)."""
    if kind == "rights":
        return MORE_RIGHTS.format(extra=", ".join(more_rights(rights)))
    return UNREADABLE.format(rights=", ".join(sorted(rights)) or NO_RIGHT)


@dataclass
class Discovery:
    server: str
    own_id: str  # Cisco PDM's principal id: what an owner gives to share a book with it
    own_name: str  # Cisco PDM's account name
    books: list[SharedBook] = field(default_factory=list)  # readable: shared read-only
    refused: list[Refused] = field(default_factory=list)  # shared, but with more rights: not read
    unknown: dict[str, str] = field(default_factory=dict)  # account id -> why its books are not known now
    notes: list[str] = field(default_factory=list)
    accounts: frozenset[str] = frozenset()  # every non-personal account in the session

    def still_shared(self, account_id: str, book_id: str) -> bool | None:
        """True: shared read-only now; False: no longer shared (the owner removed the share
        or the book); None: not known now (the owner's books could not be listed), or
        shared with more rights than reading (Cisco PDM does not read it, and keeps what it
        read before until the share is fixed or removed)."""
        if account_id in self.unknown:
            return None
        if any(r.account_id == account_id and r.book_id == book_id for r in self.refused):
            return None
        return any(b.account_id == account_id and b.book_id == book_id for b in self.books)


def readable(rights: frozenset[str]) -> bool:
    return READ in rights and not rights.intersection(EXTRA_RIGHTS)


async def shared_books(client: JmapClient, server: str) -> Discovery:
    """Every book shared with Cisco PDM on this server. StalwartError when the session
    cannot be read, or Cisco PDM's account may not read address books at all (then
    nothing is known)."""
    session = await client.session(refresh=True)
    own = session.own
    if own is None:
        raise StalwartError("the JMAP session has no personal account for Cisco PDM")
    if CONTACTS not in session.capabilities or CONTACTS not in own.capabilities:
        raise StalwartError("Cisco PDM's account may not read address books (its role or its app password lacks "
                            "jmapAddressBookGet / jmapContactCardGet)")
    shared = session.shared()
    found = Discovery(server=server, own_id=own.principal_id or own.id, own_name=own.name or session.username,
                      accounts=frozenset(a.id for a in shared))
    names = await _owner_names(client, own.id, [a.principal_id or a.id for a in shared], session.max_objects)
    per_request = max(1, session.max_calls)
    for start in range(0, len(shared), per_request):
        chunk = shared[start:start + per_request]
        calls = [("AddressBook/get", {"accountId": a.id, "ids": None, "properties": ["id", "name", "myRights"]}, f"b{i}")
                 for i, a in enumerate(chunk)]
        try:
            responses = await client.call(calls)
        except StalwartError as exc:
            for a in chunk:
                found.unknown[a.id] = str(exc)
            continue
        for i, account in enumerate(chunk):
            try:
                args = result(responses, f"b{i}", "AddressBook/get")
            except MethodError as exc:
                if exc.type not in NOT_SHARED:
                    found.unknown[account.id] = str(exc)
                continue  # NOT_SHARED: this owner shares no book now
            except StalwartError as exc:
                found.unknown[account.id] = str(exc)
                continue
            owner = names.get(account.principal_id or account.id, {})
            owner_address = owner.get("email") or account.name
            books, problem = _books(args)
            if problem:
                found.unknown[account.id] = problem
                continue
            for book_id, name, rights in books:
                if readable(rights):
                    found.books.append(SharedBook(server, account.id, owner_address, owner.get("name", ""), book_id,
                                                  name, rights))
                else:  # more rights than reading, or "unreadable": listed (Read or ReadItems) but not readable
                    kind = "rights" if READ in rights else "unreadable"  # as a whole (mayRead needs both)
                    found.refused.append(Refused(account.id, owner_address, refusal(kind, rights), book_id, name,
                                                 kind=kind, rights=rights))
            if not account.is_read_only and not any(r.account_id == account.id and r.kind == "rights"
                                                    for r in found.refused):
                # myRights cannot show a partial write grant (e.g. a CardDAV client's write-content only):
                # Cisco PDM never writes, so the books are read, and the owner is told.
                found.notes.append(f"{owner_address} gives Cisco PDM some write right (on a calendar, a mailbox, or "
                                   "part of a book's rights through CardDAV): share read-only only")
    found.books.sort(key=lambda b: (b.owner.casefold(), b.name.casefold(), b.book_id))
    return found


def _books(args: dict) -> tuple[list[tuple[str, str, frozenset[str]]], str | None]:
    """(id, name, rights) of each listed book, or a problem when the answer is malformed
    (then nothing about this owner is decided now)."""
    out = []
    for book in as_list(args.get("list")):
        if not isinstance(book, dict) or not isinstance(book.get("id"), str) or not book["id"]:
            return [], "malformed AddressBook/get answer (a book without an id)"
        if not isinstance(book.get("myRights"), dict):
            return [], "malformed AddressBook/get answer (a book without myRights)"
        rights = frozenset(str(k) for k, v in book["myRights"].items() if v is True)
        out.append((book["id"], short(book.get("name"), 64) or book["id"], rights))
    if not isinstance(args.get("list"), list):
        return [], "malformed AddressBook/get answer (no list)"
    return out, None


async def _owner_names(client: JmapClient, own_id: str, ids: list[str], max_objects: int) -> dict[str, dict[str, str]]:
    """principal id -> {"email", "name"} for the accounts in the session. Explicit ids:
    with directory queries allowed, ids null would list every account on the server.
    A server that refuses it only loses the descriptions (the account names stay)."""
    out: dict[str, dict[str, str]] = {}
    step = max(1, min(max_objects, 500))
    for start in range(0, len(ids), step):
        try:
            responses = await client.call([("Principal/get", {"accountId": own_id, "ids": ids[start:start + step],
                                                              "properties": ["id", "name", "email", "description"]}, "p")])
            args = result(responses, "p", "Principal/get")
        except MethodError:
            continue
        for p in as_list(args.get("list")):
            p = as_dict(p)
            if p.get("id"):
                out[str(p["id"])] = {"email": short(p.get("email") or p.get("name"), 256),
                                     "name": short(p.get("description"), 100)}
    return out
