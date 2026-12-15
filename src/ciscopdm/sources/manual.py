"""“Manual Entries”: a directory's entries typed on the config page.

One entry per line: Name;Number[;type], the "simple list" of a CSV file, for
example “SAMU;15”, “Accueil;7000” or “Dupont Jean;06 12 34 56 78;mobile”.
A tab may separate the fields instead of ';' (a spreadsheet paste: in a line
with a tab, a ';' belongs to a cell). Blank lines and lines starting
with '#' (notes) are ignored. Numbers follow the CSV rules
(contacts.contact_number): national and international numbers become +E.164,
short internal numbers stay as typed. The type, if given, is one of the words
the CSV files accept (mobile, home, work...).

Unlike a CSV file, a line that cannot be used is not skipped: the text is
refused, with every problem and its line number as the admin sees it, so that
it gets corrected rather than silently shortened.

The source keeps the text as typed (settings {"v": 1, "text": ...}), to show it
again for editing; its entries are what parse_manual makes of it.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field

from ciscopdm.contacts import Contact, clean_text, contact_number, fold, kind_of

VERSION = 1  # of the settings' layout
MAX_LINES = 2000
MAX_CHARS = 200_000
MAX_PROBLEMS = 20  # problems reported (all are counted)
# A first line such as "Name;Number" or "Nom;Numéro" (pasted from a spreadsheet) is a header, not an entry.
_HEADER_WORDS = {"numero", "number", "telephone", "tel", "phone", "num"}


class ManualError(Exception):
    """The text as a whole cannot be used: "empty", "lines" (more than MAX_LINES)
    or "chars" (more than MAX_CHARS)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Problem:
    line: int  # 1 = the first line of the text
    code: str  # "fields": not Name;Number[;type]; "name": no name; "number": not a phone number; "kind": unknown type
    value: str  # what was found (the line, the number or the type)


@dataclass
class ManualResult:
    contacts: list[Contact] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)  # the first MAX_PROBLEMS
    problem_count: int = 0

    def problem(self, line: int, code: str, value: str) -> None:
        self.problem_count += 1
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(Problem(line, code, value))


def _lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _printable(line: str) -> str:
    """The line without control or format characters (a textarea cannot type them),
    except the tab, a field separator."""
    return "".join(c for c in line if c == "\t" or unicodedata.category(c)[0] != "C")


def normalize(text: str) -> str:
    """The text as stored: Unix line ends, no control characters, no trailing spaces,
    no blank lines at either end (a <textarea> drops a leading line end anyway)."""
    return "\n".join(_printable(line).rstrip() for line in _lines(text)).strip("\n")


def leading_lines(text: str) -> int:
    """How many blank lines normalize() removes at the start: add it to a problem's
    line number to point into the text as given (a file), not as stored."""
    lines = _lines(text)
    return next((i for i, line in enumerate(lines) if _printable(line).strip()), len(lines))


def parse_manual(text: str, region: str, outside_prefix: str = "") -> ManualResult:
    """The entries of a “Manual Entries” text. Raises ManualError when the text as a
    whole cannot be used; line problems are in the result (the text is then refused)."""
    text = normalize(text)
    if len(text) > MAX_CHARS:
        raise ManualError("chars")
    lines = text.split("\n")
    if len(lines) > MAX_LINES:
        raise ManualError("lines")
    result = ManualResult()
    seen: set[tuple[str, str]] = set()
    for line_no, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = [clean_text(f) for f in line.split("\t" if "\t" in line else ";")]
        if len(fields) < 2 or len(fields) > 3 or not fields[1]:
            result.problem(line_no, "fields", line)
            continue
        name, number_text = fields[0], fields[1]
        kind_text = fields[2] if len(fields) == 3 else ""
        if line_no == 1 and fold(number_text) in _HEADER_WORDS:
            continue  # a header row
        if not name:
            result.problem(line_no, "name", line)
            continue
        number = contact_number(number_text, region, outside_prefix)
        if number is None:
            result.problem(line_no, "number", number_text)
            continue
        kind = kind_of(kind_text) if kind_text else None
        if kind_text and kind is None:
            result.problem(line_no, "kind", kind_text)
            continue
        key = (fold(name), number[0])
        if key in seen:  # the same entry twice: kept once, as in CSV files
            continue
        seen.add(key)
        result.contacts.append(Contact(name, number[0], number[1], kind))
    if not result.contacts and not result.problem_count:
        raise ManualError("empty")
    return result


def settings_for(text: str) -> dict[str, object]:
    """A “Manual Entries” source's settings (the store adds its revision, "rev")."""
    return {"v": VERSION, "text": normalize(text)}


def text_of(settings: dict[str, object]) -> str | None:
    """The text a source's settings keep; None if they are not a layout this code reads."""
    text = settings.get("text")
    return text if settings.get("v") == VERSION and isinstance(text, str) else None
