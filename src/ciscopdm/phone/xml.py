"""Cisco IP Phone XML objects (CiscoIPPhoneDirectory, Input, Text).

The phone's parser is strict and small, so the XML is written by hand:
- UTF-8 declaration, and only the documented tags;
- & < > " ' always escaped, control characters removed;
- field lengths cut to the documented limits (Title and Prompt 32 characters,
  directory entry 32);
- at most 32 directory entries per object.
Defining any softkey removes the phone's default ones, so callers list them all.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

MAX_DIRECTORY_ENTRIES = 32
MAX_INPUT_ITEMS = 5
MAX_SOFTKEYS = 8  # the 79xx XML schema: at most 8 softkeys, at positions 1-8
MAX_URL = 256  # and URLs of at most 256 characters (a 7925 cuts longer ones)

_DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>\n'


@dataclass(frozen=True)
class SoftKey:
    name: str
    url: str  # "SoftKey:Dial", "SoftKey:Exit", or an http URL
    position: int | None = None  # fixed position (1-8); None = next free one in list order


def fit(text: str, limit: int | None = None) -> str:
    """Text as a phone displays it: no control characters, cut to `limit` (no "…": not
    every phone font has it). The config pages use it to show entries as phones do."""
    cleaned = "".join(c for c in text if unicodedata.category(c) != "Cc")
    if limit is not None and len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip()
    return cleaned


def esc(text: str, limit: int | None = None) -> str:
    cleaned = fit(text, limit)
    return (
        cleaned.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _softkeys(keys: Iterable[SoftKey]) -> str:
    out, used, following = [], set(), 1
    for k in keys:
        position = k.position or following
        if position in used or not 1 <= position <= MAX_SOFTKEYS:
            raise ValueError(f"softkey position {position} is used twice or out of range")
        used.add(position)
        following = position + 1
        out.append(
            f"<SoftKeyItem><Name>{esc(k.name, 12)}</Name><URL>{esc(k.url)}</URL><Position>{position}</Position></SoftKeyItem>"
        )
    return "".join(out)


def directory(title: str, prompt: str, entries: Sequence[tuple[str, str]], softkeys: Sequence[SoftKey]) -> str:
    if len(entries) > MAX_DIRECTORY_ENTRIES:
        raise ValueError("a directory page holds at most 32 entries")
    body = "".join(
        f"<DirectoryEntry><Name>{esc(name, 32)}</Name><Telephone>{esc(tel, 32)}</Telephone></DirectoryEntry>"
        for name, tel in entries
    )
    return (
        f"{_DECLARATION}<CiscoIPPhoneDirectory><Title>{esc(title, 32)}</Title><Prompt>{esc(prompt, 32)}</Prompt>"
        f"{body}{_softkeys(softkeys)}</CiscoIPPhoneDirectory>"
    )


@dataclass(frozen=True)
class InputItem:
    label: str
    param: str
    flags: str = "A"  # A: letters and digits, T: telephone digits, N: numeric
    default: str = ""


def input_form(title: str, prompt: str, url: str, items: Sequence[InputItem], softkeys: Sequence[SoftKey] = ()) -> str:
    body = "".join(
        f"<InputItem><DisplayName>{esc(i.label, 32)}</DisplayName><QueryStringParam>{esc(i.param)}</QueryStringParam>"
        f"<DefaultValue>{esc(i.default)}</DefaultValue><InputFlags>{esc(i.flags)}</InputFlags></InputItem>"
        for i in items[:MAX_INPUT_ITEMS]
    )
    return (
        f"{_DECLARATION}<CiscoIPPhoneInput><Title>{esc(title, 32)}</Title><Prompt>{esc(prompt, 32)}</Prompt>"
        f"<URL>{esc(url)}</URL>{body}{_softkeys(softkeys)}</CiscoIPPhoneInput>"
    )


def text(title: str, prompt: str, message: str, softkeys: Sequence[SoftKey] = ()) -> str:
    return (
        f"{_DECLARATION}<CiscoIPPhoneText><Title>{esc(title, 32)}</Title><Prompt>{esc(prompt, 32)}</Prompt>"
        f"<Text>{esc(message, 4000)}</Text>{_softkeys(softkeys)}</CiscoIPPhoneText>"
    )
