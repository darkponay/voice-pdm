"""The rows of “Find and List Directories”: every line directory.

There is a line directory for every +E.164 number a line of CUCM gives (its
External Phone Number Mask applied to its DN), plus any directory left in the
database by a line that no longer exists: an orphan, which an admin may delete.
Additional directories (random keys, not numbers) are never line directories:
they have a list of their own.
"A line" means any line CUCM has: on a phone now, a phone's own line hidden by
an Extension Mobility login, or a device profile's line (Inventory.other_lines).
When the profiles' lines could not be read, nothing is called an orphan.

Pure: computed from the inventory and the store's rows, so it is tested
without CUCM. The search works as CUCM's Find: one field, one operator, one
text, without case; a number matches in its international or national digits.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from ciscopdm.cucm.inventory import Device, Inventory
from ciscopdm.numbers import national_digits
from ciscopdm.store import DirectoryRow

PAGE_ROWS = 50  # rows per page, as CUCM's default (each list's "Rows per Page": web/findlist.py)

# The search row's choices.
SEARCH_FIELDS = {
    "number": "Number",
    "dn": "DN",
    "partition": "Partition",
    "label": "Display Name",
    "user": "User",
    "phone": "Phone",
}
SEARCH_OPS = {  # CUCM's own
    "begins": "begins with",
    "contains": "contains",
    "ends": "ends with",
    "exact": "is exactly",
    "empty": "is empty",
    "notempty": "is not empty",
}
SEARCH_MAX = 64


@dataclass(frozen=True)
class LineRow:
    number: str  # +E.164
    label: str  # the name of its CUCM IP Phone Service, which phones show ("" = the number)
    lines: tuple[tuple[str, str], ...]  # (DN, partition or ""), each once, of every line CUCM has
    phones: tuple[Device, ...]  # the phones whose current lines carry the number, by name
    users: tuple[str, ...]  # those phones' users (casefolded CUCM user IDs)
    sources: int
    contacts: int
    elsewhere: tuple[str, ...] = ()  # devices not using the line now: "SEP… (EM)", "UDP_x (profile)"
    known: bool = True  # False: whether a line carries it cannot be known (profiles unread)

    @property
    def digits(self) -> str:
        return self.number[1:]

    @property
    def orphan(self) -> bool:
        """No line of CUCM carries the number any more (and that is known for sure)."""
        return self.known and not self.lines


def line_rows(inventory: Inventory | None, directories: Iterable[DirectoryRow], ownership: str) -> list[LineRow]:
    """Every line directory, sorted by number: only "+" numbers (not an additional directory's key)."""
    known = {d.number: d for d in directories if d.number.startswith("+")}
    carried: dict[str, list[tuple[Device, str, str]]] = defaultdict(list)
    other: dict[str, list[tuple[str, str, str]]] = defaultdict(list)  # (holder, DN, partition)
    if inventory is not None:
        for device in inventory.devices.values():
            for line in device.lines:
                if line.e164:
                    carried[line.e164].append((device, line.dn, line.partition or ""))
        for number, held in inventory.other_lines.items():
            for holder, line, kind in held:
                tag = "EM" if kind == "phone" else "profile"
                other[number].append((f"{holder} ({tag})", line.dn, line.partition or ""))
    complete = inventory is not None and inventory.lines_complete
    rows = []
    for number in sorted(set(known) | set(carried) | set(other)):
        found = carried.get(number, [])
        lines = tuple(
            dict.fromkeys([(dn, partition) for _, dn, partition in found] + [(dn, p) for _, dn, p in other.get(number, [])])
        )
        phones = tuple(sorted({d.key: d for d, _, _ in found}.values(), key=lambda d: d.name))
        users: set[str] = set()
        if inventory is not None:
            for phone in phones:
                users |= inventory.users_of_device(phone.name, ownership)
        stored = known.get(number)
        rows.append(
            LineRow(
                number=number,
                label=(stored.label if stored else None) or "",
                lines=lines,
                phones=phones,
                users=tuple(sorted(users)),
                sources=stored.sources if stored else 0,
                contacts=stored.contacts if stored else 0,
                elsewhere=tuple(dict.fromkeys(holder for holder, _, _ in other.get(number, []))),
                known=complete,
            )
        )
    return rows


def matches(values: Iterable[str], op: str, query: str) -> bool:
    """CUCM's Find operators, without case. Several values (e.g. a number's spellings,
    a row's phones): one matching is enough."""
    values = [v.casefold() for v in values]
    if op == "empty":
        return not any(values)
    if op == "notempty":
        return any(values)
    query = query.casefold()
    if not query:
        return True
    test = {
        "begins": str.startswith,
        "contains": str.__contains__,
        "ends": str.endswith,
        "exact": str.__eq__,
    }[op]
    return any(test(v, query) for v in values)


def row_matches(row: LineRow, field: str, op: str, query: str, region: str) -> bool:
    if field == "number":
        # Digits only, in the international or the national spelling ("0199…").
        wanted = re.sub(r"[^0-9]", "", query)
        if op not in ("empty", "notempty") and query and not wanted:
            return False  # e.g. "abc" in the number field: nothing
        return matches([row.digits, national_digits(row.number, region) or ""], op, wanted)
    values = {
        "dn": [dn for dn, _ in row.lines],
        "partition": [partition for _, partition in row.lines],
        "label": [row.label],
        "user": list(row.users),
        "phone": [d.name for d in row.phones] + [d.description for d in row.phones] + list(row.elsewhere),
    }[field]
    return matches(values, op, query)


PAGE_RE = re.compile(r"^[0-9]{1,9}$")  # ASCII digits only: str.isdigit() also takes "²", which int() refuses


def page_number(text: str | None) -> int:
    """The ?p= of a list: a page number, or 1 for anything else (page_of clamps it)."""
    return int(text) if text and PAGE_RE.match(text) else 1


def page_of(rows: list, page: int, size: int | None = None) -> tuple[list, int, int]:
    """(the rows of that page, the page actually shown, the number of pages), `size` rows a
    page (PAGE_ROWS by default; web/findlist.py: the list's "Rows per Page")."""
    size = size or PAGE_ROWS
    pages = max(1, -(-len(rows) // size))
    page = min(max(1, page), pages)
    return rows[(page - 1) * size : page * size], page, pages
