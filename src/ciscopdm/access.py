"""The lines a phone uses now, whose directories it may open.

A phone may open the directory of each +E.164 number of the lines it uses now (during an
Extension Mobility login, the profile's lines), with contacts or not: each such number has a
CUCM IP Phone Service of its own, which the phones that have the line list under their
Directories key (cucm/lineservices.py, written by the directory sync job). A directory
without contacts opens empty.

Every other directory (the additional ones) is a CUCM IP Phone Service of its own too, at
its own URL: CUCM decides which phones list it (subscriptions), whatever their lines.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from ciscopdm.cucm.inventory import Device, Inventory, Line


@dataclass(frozen=True)
class PhoneLines:
    device: Device | None
    # The +E.164 numbers of the phone's lines, in button order, once each, as Cisco PDM last read
    # CUCM (PhoneViews._line_now may grant another once the logins are read again).
    lines: tuple[str, ...] = ()
    reason: str | None = None  # why it has none, for the command line


def phone_lines(inventory: Inventory, device_name: str, lines: Iterable[Line] | None = None) -> PhoneLines:
    """`lines`: the phone's lines now when they are not the inventory's (an Extension Mobility
    login or logout read since: State.current_lines)."""
    device = inventory.device(device_name)
    if device is None:
        return PhoneLines(None, (), "phone unknown to CUCM")
    own = tuple(_unique(line.e164 for line in (device.lines if lines is None else lines) if line.e164))
    return PhoneLines(device, own, None if own else "no line with a +E.164 number")


def _unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for v in values:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out
