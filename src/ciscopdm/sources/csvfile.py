"""Read contacts from a CSV file.

Accepted files:
- a simple list without header: name, number[, type]  (e.g. "Dupont Jean;01 23 45 67 89;mobile");
- a file with a header row, such as an Outlook, Google or phone export: the name
  comes from a name column ("Nom Prénom", "Name", "First name" + "Last name",
  or "Company"), and every phone column ("Mobile Phone", "Téléphone (bureau)",
  "Phone 1 - Value"...) gives one number. Fax, ID and customer-number columns
  are ignored.

Separator: semicolon, tab or comma, chosen by which one splits the file into
consistent columns (semicolon wins a tie, as in French Excel exports).
Encoding: UTF-8 (with or without BOM), UTF-16 with BOM, or Windows-1252 as written by Excel.
"""

from __future__ import annotations

import codecs
import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from ciscopdm.contacts import Contact, clean_text, contact_number, fold, kind_of
from ciscopdm.plural import plural

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20_000
MAX_CONTACTS = 20_000
MAX_WARNINGS = 20

_FULL_NAME = {"name", "full name", "nom complet", "display name", "nom affiche", "nom a afficher", "contact", "fn"}
_FIRST_NAME = {"first name", "prenom", "given name"}
_LAST_NAME = {"last name", "nom", "family name", "surname", "nom de famille"}
_COMPANY = {"company", "societe", "entreprise", "organization", "organisation", "organisme", "raison sociale"}
_PHONE_WORDS = {"phone", "telephone", "tel", "mobile", "portable", "gsm", "cell", "fixe"}
_NUMBER_WORDS = {"number", "numero"}  # a phone column only as the whole title, or with a phone word
_NOT_A_NUMBER = {
    "fax", "telecopie", "type", "label", "libelle", "id", "identification", "client", "customer",
    "account", "compte", "siret", "siren", "tva", "vat", "securite", "social", "postal", "zip",
}  # fmt: skip


class CsvError(Exception):
    """The file cannot be used at all: str() says why (the CLI and the config page)."""

    def __init__(self, template: str, **args: Any) -> None:
        super().__init__(template.format(**args))


@dataclass
class CsvResult:
    contacts: list[Contact] = field(default_factory=list)
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)

    def warn(self, template: str, **args: Any) -> None:
        self.skipped += 1
        if len(self.warnings) < MAX_WARNINGS:
            self.warnings.append(template.format(**args))

    def add(self, contact: Contact) -> None:
        if len(self.contacts) >= MAX_CONTACTS:
            raise CsvError("more than {n} contacts in the file", n=MAX_CONTACTS)
        self.contacts.append(contact)


def skipped_note(skipped: int) -> str | None:
    """A CSV source's “Note” after an import that skipped lines (None: none skipped)."""
    if not skipped:
        return None
    return plural("{n} line of the file was skipped.", "{n} lines of the file were skipped.",
                  skipped).format(n=skipped)


def parse_csv(data: bytes, region: str, outside_prefix: str = "") -> CsvResult:
    if len(data) > MAX_BYTES:
        raise CsvError("the file is larger than {n} MB", n=MAX_BYTES // (1024 * 1024))
    text = _decode(data)
    if not text.strip():
        raise CsvError("the file is empty")
    rows = _rows(text)
    if len(rows) > MAX_ROWS + 1:
        raise CsvError("the file has more than {n} lines", n=MAX_ROWS)

    result = CsvResult()
    layout = _header_layout(rows[0])
    if layout is not None:
        for line_no, row in enumerate(rows[1:], start=2):
            _with_header(row, line_no, layout, region, outside_prefix, result)
        if not result.contacts:
            result = CsvResult()  # the first row was not a header after all ("Dupont;;mobile")
            layout = None
    if layout is None:
        for line_no, row in enumerate(rows, start=1):
            _positional(row, line_no, region, outside_prefix, result)

    # The same name and number twice (e.g. listed in two columns) is kept once.
    seen: set[tuple[str, str]] = set()
    unique = []
    for c in result.contacts:
        key = (fold(c.name), c.number)
        if key not in seen:
            seen.add(key)
            unique.append(c)
    result.contacts = unique
    if not unique:
        if result.warnings:
            raise CsvError("no usable contact in the file ({problem})", problem=result.warnings[0])
        raise CsvError("no usable contact in the file")
    return result


def _decode(data: bytes) -> str:
    for bom, codec in (
        (codecs.BOM_UTF32_LE, "utf-32"),
        (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if data.startswith(bom):
            try:
                return data.decode(codec)
            except UnicodeDecodeError:
                raise CsvError("the file is not valid UTF-16/UTF-32 text") from None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _delimiter(sample: str) -> str:
    """Semicolon if it splits the file into consistent columns, else tab, else comma;
    failing all, the one that gives the most consistent columns. Commas come last
    because they also appear inside names ("Dupont, Jean") and numbers."""
    best, best_score = ";", None
    for order, delimiter in enumerate((";", "\t", ",")):
        try:
            rows = [r for r in csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter) if any(c.strip() for c in r)]
        except csv.Error:
            continue
        rows = rows[:200]
        if not rows:
            continue
        columns, count = Counter(len(r) for r in rows).most_common(1)[0]
        consistency = count / len(rows)
        if columns > 1 and consistency >= 0.8:
            return delimiter
        score = (columns > 1, consistency, columns, -order)
        if best_score is None or score > best_score:
            best, best_score = delimiter, score
    return best


def _rows(text: str) -> list[list[str]]:
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text[:20_000]))
    rows = []
    try:
        for row in reader:
            if any(cell.strip() for cell in row):
                rows.append(row)
                if len(rows) > MAX_ROWS + 1:
                    break
    except csv.Error as exc:
        raise CsvError("line {line}: not readable as CSV ({error})", line=reader.line_num, error=exc) from None
    return rows


@dataclass(frozen=True)
class _Layout:
    full: int | None
    first: int | None
    last: int | None
    company: int | None
    phones: tuple[tuple[int, str, int | None], ...]  # (column, column title, column holding its type)


def _words(title: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", title) if w}


def _header_layout(header: list[str]) -> _Layout | None:
    """Recognise a header row; None means the file has no header."""
    if any(_looks_like_number(cell) for cell in header):
        return None  # a row holding a number (even "2101") is data, whatever words it contains
    titles = [fold(h) for h in header]

    def find(names: set[str]) -> int | None:
        return next((i for i, t in enumerate(titles) if t in names), None)

    phones = []
    for i, title in enumerate(titles):
        words = _words(title)
        if words & _NOT_A_NUMBER:
            continue
        if words & _PHONE_WORDS or title in _NUMBER_WORDS:
            phones.append((i, clean_text(header[i]), _type_column(titles, i)))
    if not phones:
        return None
    phone_columns = {phone[0] for phone in phones}

    full = find(_FULL_NAME)
    if full is None:  # "Nom Prénom", "Prénom et nom", "Full name", "Nom du contact", "Contact name"...
        full = next((i for i, t in enumerate(titles) if i not in phone_columns and _is_full_name(_words(t))), None)
    first, last, company = find(_FIRST_NAME), find(_LAST_NAME), find(_COMPANY)
    if full is None and first is None and last is None and company is None:
        # A header with phone columns but no recognised name column: use the first text column.
        full = next((i for i in range(len(titles)) if i not in phone_columns and titles[i]), None)
        if full is None:
            return None
    return _Layout(full, first, last, company, tuple(phones))


_TYPE_TITLES = {"type", "label", "libelle", "kind", "categorie", "category", "nature"}


def _type_column(titles: list[str], index: int) -> int | None:
    """Where a phone column's kind is written, if anywhere:
    - Google exports: "Phone 1 - Value" has it in "Phone 1 - Type" (or "- Label");
    - simple lists: a "Type" column right after the phone column ("Nom;Téléphone;Type")."""
    title = titles[index]
    if "value" in title:
        for word in ("type", "label"):
            wanted = title.replace("value", word)
            if wanted in titles:
                return titles.index(wanted)
    if index + 1 < len(titles) and titles[index + 1] in _TYPE_TITLES:
        return index + 1
    return None


def _is_full_name(words: set[str]) -> bool:
    if words & {"mail", "email", "courriel"}:
        return False  # Outlook's "E-mail Display Name" is an address, not the person's name
    if {"nom", "prenom"} <= words:
        return True
    if "contact" in words and words & {"nom", "name"}:
        return True
    return "name" in words and bool(words & {"full", "display", "complete"})


_NUMBER_CELL = re.compile(r"[+\d\s.\-/()*#]+")


def _looks_like_number(cell: str) -> bool:
    """A cell that is a number or an extension ("2101", "01 23 45 67 89", "+33 ..."),
    or that contains a long run of digits: header cells never do."""
    text = cell.strip()
    digits = sum(c.isdigit() for c in text)
    return digits >= 5 or (digits >= 2 and _NUMBER_CELL.fullmatch(text) is not None)


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return clean_text(row[index])


def _with_header(
    row: list[str], line_no: int, layout: _Layout, region: str, outside_prefix: str, result: CsvResult
) -> None:
    name = _cell(row, layout.full) or " ".join(
        part for part in (_cell(row, layout.first), _cell(row, layout.last)) if part
    )
    name = name or _cell(row, layout.company)
    if not name:
        result.warn("line {line}: no name", line=line_no)
        return
    found_any = False
    for column, title, type_column in layout.phones:
        kind = kind_of(_cell(row, type_column)) or kind_of(title)
        for raw in _cell(row, column).split(":::"):  # Google exports put several numbers in one cell
            if not raw.strip():
                continue
            found_any = True
            number = contact_number(raw, region, outside_prefix)
            if number is None:
                result.warn("line {line}: “{value}” is not a phone number", line=line_no, value=raw.strip())
                continue
            result.add(Contact(name, number[0], number[1], kind))
    if not found_any:
        result.warn("line {line}: {name}: no number", line=line_no, name=name)


def _positional(row: list[str], line_no: int, region: str, outside_prefix: str, result: CsvResult) -> None:
    name, raw, label = _cell(row, 0), _cell(row, 1), _cell(row, 2)
    if not name or not raw:
        result.warn("line {line}: expected a name and a number", line=line_no)
        return
    number = contact_number(raw, region, outside_prefix)
    if number is None:
        result.warn("line {line}: “{value}” is not a phone number", line=line_no, value=raw)
        return
    result.add(Contact(name, number[0], number[1], kind_of(label)))
