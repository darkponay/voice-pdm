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
without CUCM. The search, the sort and the pages are the kit's (ciscoapps_client.lists); here is what
each search field looks in: a number matches in its international or national digits.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

from ciscoapps_client.lists import Condition, Listing

from ciscopdm.cucm.inventory import Device, Inventory
from ciscopdm.numbers import national_digits
from ciscopdm.store import DirectoryRow

# What can be searched.
SEARCH_FIELDS = {
    "number": "Number",
    "dn": "DN",
    "partition": "Partition",
    "label": "Display Name",
    "user": "User",
    "phone": "Phone",
}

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


def _digits(condition: Condition) -> Condition:
    """The digits of a number that is searched, however it is typed ("+33 1 99 00 26 27", "01.99.00…"). A text without a
    digit finds no number."""
    return replace(condition, text=re.sub(r"[^0-9]", "", condition.text) or condition.text)


def show(listing: Listing, rows: list[LineRow], region: str, state: Callable[[LineRow], str]) -> list[LineRow]:
    """The rows of the page that is asked. `state`: a row's “State”, as the list writes it."""
    typed = listing.conditions
    listing.conditions = [_digits(c) if c.field == "number" else c for c in typed]
    try:
        return listing.show(rows, {
            "number": lambda r: [r.digits, national_digits(r.number, region) or ""],
            "dn": lambda r: [dn for dn, _ in r.lines],
            "partition": lambda r: [partition for _, partition in r.lines],
            "label": lambda r: r.label,
            "user": lambda r: r.users,
            "phone": lambda r: [*(d.name for d in r.phones), *(d.description for d in r.phones), *r.elsewhere],
            "lines": lambda r: r.lines[0][0] if r.lines else "",
            "phones": lambda r: r.phones[0].name if r.phones else "",
            "users": lambda r: r.users[0] if r.users else "",
            "state": state,
        }, {"number": lambda r: r.number, "sources": lambda r: r.sources, "contacts": lambda r: r.contacts})
    finally:
        listing.conditions = typed  # as typed, on the page
