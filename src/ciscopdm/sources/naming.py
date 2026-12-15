"""How generated entries are named: the “Name Template” and the “Corrections” of the
sources Cisco PDM computes from CUCM (“CUCM Lines”, “CUCM Users”). Pure.

One rule: a “Name Template” has 1 to MAX_LINES lines, and Cisco PDM uses the first
line whose fields all have a value.
- `{field}` inserts a value; any other text is kept as is:
  “{lastname} {firstname} ({dn})”.
- `{a|b|c}`, inside one field, takes the first value that is not empty:
  “{alerting|display|label}” is a shorthand for three lines.
- One optional modifier, written last, applies to the value taken: “{lastname:upper}”
  gives “DUPONT”, “{firstname:initial}” “J.” (“Jean-Pierre”: “J.-P.”),
  “{alerting:ascii}” “Elodie” (accents removed).
- When no line can be used, the entry is named by its last-resort field ({dn} for
  lines, {userid} for users): no entry is ever nameless, and the caller can count them.
Field names are CUCM's own labels, which CUCM admins know; FIELDS gives each a meaning
for the page.

The template is applied by plain substitution, never str.format(): “{0.__class__}”
and the like are just refused as unknown fields.

“Corrections” come after the template, one per line “Number;Name”: “7101;Accueil 20A”
renames the entry whose number is 7101, “7199;-” hides it. Blank lines and lines
starting with # are ignored; the lines that cannot be read are reported with their number.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ciscopdm.contacts import clean_text

MAX_LINES = 5  # lines of a “Name Template”
MAX_LINE_LENGTH = 100
MAX_FIXES = 2000  # lines of “Corrections”
HIDE = "-"  # “7199;-”: the entry is not shown

# The fields of each kind of generated source, with their meaning for the page.
_LINE_FIELDS = {
    "dn": "the number (Directory Number)",
    "partition": "the DN's partition",
    "e164": "the external number (External Phone Number Mask applied)",
    "alerting": "the DN's Alerting Name",
    "alerting_ascii": "ASCII Alerting Name",
    "display": "the line's Display (Caller ID)",
    "display_ascii": "ASCII Display (Caller ID)",
    "label": "Line Text Label",
    "label_ascii": "ASCII Line Text Label",
    "dn_description": "the DN's description",
    "device": "the device's name",
    "device_description": "the device's description",
}
_USER_FIELDS = {
    "userid": "the user's identifier (User ID)",
    "firstname": "the user's first name",
    "lastname": "the user's last name",
    "displayname": "the display name (Display Name)",
    "department": "the department (Department)",
}
FIELDS: Mapping[str, Mapping[str, str]] = {
    "cucm_lines": {**_LINE_FIELDS, **_USER_FIELDS},  # users: the chosen appearance's device owner
    "cucm_users": {
        **_USER_FIELDS,
        "title": "the job title (Title)",
        "mail": "the email address",
        "ldap": "the user's LDAP directory",
        "dn": "the line's number (Directory Number)",
        "partition": "the line's partition",
        "e164": "the line's external number (mask applied)",
    },
}
LAST_RESORT = {"cucm_lines": "dn", "cucm_users": "userid"}  # an entry is never nameless
DEFAULT_RULES = {
    "cucm_lines": ("{alerting|display|label}", "{dn}"),
    "cucm_users": ("{lastname} {firstname}", "{displayname}", "{userid}"),
}
MODIFIERS = ("upper", "initial", "ascii")
LONE_BRACE = ("Line {line} of the name template: lone brace in “{text}”. A field is written {{name}}, "
              "{{name1|name2}} or {{name:modifier}}.")

_TOKEN_RE = re.compile(r"\{([^{}]*)\}")  # a field as written; its content is checked by parse_rule
_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")  # a field name: e164 has digits
# For :ascii, what Unicode does not decompose into a letter and accents (NFKD then
# removes the accents), and typographic punctuation, which would otherwise vanish.
_ASCII = str.maketrans({
    "œ": "oe", "Œ": "OE", "æ": "ae", "Æ": "AE", "ß": "ss", "ẞ": "SS", "ø": "o", "Ø": "O", "ł": "l", "Ł": "L",
    "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th", "ı": "i", "ħ": "h", "Ħ": "H", "ŧ": "t", "Ŧ": "T",
    "ŀ": "l", "Ŀ": "L", "ĸ": "k",
    "’": "'", "‘": "'", "ʼ": "'", "′": "'", "“": '"', "”": '"', "«": '"', "»": '"', "„": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-", "…": "...", "⁄": "/",
})
_DASHES = re.compile(r"[-‐‑‒–—−]")


class NamingError(ValueError):
    """A “Name Template” that cannot be used; the message says why."""

    def __init__(self, template: str, **args: object) -> None:
        super().__init__(template.format(**args))


@dataclass(frozen=True)
class _Field:
    names: tuple[str, ...]  # “{a|b}”: the first one with a value
    modifier: str | None


@dataclass(frozen=True)
class _Line:
    parts: tuple[str | _Field, ...]  # literal text and fields, in order

    def render(self, values: Mapping[str, str | None]) -> str | None:
        """The line with its fields filled in; None if one of them has no value (or
        none left once its modifier is applied: “Иван” has no ASCII letters)."""
        out = []
        for part in self.parts:
            if isinstance(part, str):
                out.append(part)
                continue
            value = next(
                (v for v in (_clean(_modify(_clean(values.get(name)), part.modifier)) for name in part.names) if v), ""
            )
            if not value:
                return None
            out.append(value)
        return _clean("".join(out)) or None


@dataclass(frozen=True)
class NameRule:
    kind: str
    lines: tuple[_Line, ...]
    source: tuple[str, ...]  # the lines as written (to show them again)

    def render(self, values: Mapping[str, str | None]) -> tuple[str, bool]:
        """(the entry's name, whether it is the last resort because no line could be used)."""
        for line in self.lines:
            name = line.render(values)
            if name:
                return name, False
        return _clean(values.get(LAST_RESORT[self.kind])), True


def _clean(value: str | None) -> str:
    return clean_text(value or "")


def _modify(value: str, modifier: str | None) -> str:
    if modifier == "upper":
        return value.upper()
    if modifier == "ascii":
        decomposed = unicodedata.normalize("NFKD", value.translate(_ASCII))
        return "".join(c for c in decomposed if c.isascii() and not unicodedata.combining(c))
    if modifier == "initial":  # “Jean” -> “J.”, “Jean-Pierre” -> “J.-P.”, “Marie Claire” -> “M. C.”
        words = []
        for word in value.split():
            letters = (next((c for c in part if c.isalnum()), "") for part in _DASHES.split(word))
            words.append("-".join(c.upper() + "." for c in letters if c))
        return " ".join(w for w in words if w)
    return value


def parse_rule(lines: Sequence[str], kind: str) -> NameRule:
    """A “Name Template” checked for `kind` ("cucm_lines" or "cucm_users"). Raises
    NamingError, with the line number and what is wrong."""
    if kind not in FIELDS:
        raise NamingError("unknown source type: {kind}", kind=kind)
    fields = FIELDS[kind]
    lines = [line.strip() for line in lines]
    while lines and not lines[-1]:  # trailing blank lines (a text box's last newline)
        lines.pop()
    if not lines:
        raise NamingError("The name template is empty: give at least one line.")
    if len(lines) > MAX_LINES:
        raise NamingError("The name template has more than {max} lines.", max=MAX_LINES)
    parsed = []
    for number, line in enumerate(lines, start=1):
        if not line:
            raise NamingError("Line {line} of the name template: it is empty.", line=number)
        if len(line) > MAX_LINE_LENGTH:
            raise NamingError("Line {line} of the name template: more than {max} characters.", line=number,
                              max=MAX_LINE_LENGTH)
        parts: list[str | _Field] = []
        position = 0
        for match in _TOKEN_RE.finditer(line):
            text = line[position:match.start()]
            if "{" in text or "}" in text:
                raise NamingError(LONE_BRACE, line=number, text=text.strip())
            if text:
                parts.append(text)
            body, *modifiers = match.group(1).split(":")
            if len(modifiers) > 1:
                raise NamingError("Line {line} of the name template: “{field}” has several modifiers. Only one "
                                  "per field, written last: {{name:modifier}} ({modifiers}).",
                                  line=number, field=match.group(0), modifiers=", ".join(MODIFIERS))
            names = tuple(body.split("|"))
            for name in names:
                if not _NAME_RE.fullmatch(name) or name not in fields:
                    raise NamingError("Line {line} of the name template: unknown field {{{name}}} in “{field}”. "
                                      "Possible fields, in lower case: {fields}.",
                                      line=number, name=name, field=match.group(0), fields=", ".join(fields))
            modifier = modifiers[0] if modifiers else None
            if modifier is not None and modifier not in MODIFIERS:
                raise NamingError("Line {line} of the name template: unknown modifier “{modifier}”. Possible "
                                  "modifiers: {modifiers}.",
                                  line=number, modifier=modifier, modifiers=", ".join(MODIFIERS))
            parts.append(_Field(names, modifier))
            position = match.end()
        rest = line[position:]
        if "{" in rest or "}" in rest:
            raise NamingError(LONE_BRACE, line=number, text=rest.strip())
        if rest:
            parts.append(rest)
        parsed.append(_Line(tuple(parts)))
    return NameRule(kind, tuple(parsed), tuple(lines))


def default_rule(kind: str) -> NameRule:
    return parse_rule(DEFAULT_RULES[kind], kind)


@dataclass(frozen=True)
class FixProblem:
    line: int  # 1 = the first line of the text
    text: str  # what is wrong


_FIX_KEY_RE = re.compile(r"\+?[0-9*#]+")  # a DN (digits, * and #) or a +E.164 number


def parse_fixes(text: str) -> tuple[dict[str, str | None], list[FixProblem]]:
    """“Corrections”: number -> new name, or None to hide the entry (“7199;-”).
    Returns them with the lines that could not be read (those are not applied).
    Raises NamingError for more than MAX_FIXES corrections."""
    fixes: dict[str, str | None] = {}
    problems: list[FixProblem] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if sum(1 for raw in lines if raw.strip() and not raw.strip().startswith("#")) > MAX_FIXES:
        raise NamingError("More than {max} corrections: none is applied.", max=MAX_FIXES)
    for number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, name = line.partition(";")
        key, name = re.sub(r"\s", "", clean_text(key)), clean_text(name)  # no invisible marks either
        if key.startswith("\\+"):  # CUCM writes a +E.164 DN as \+33...
            key = key[1:]
        if not separator or not key or not name:
            problems.append(FixProblem(number, ("“{line}” is not of the form Number;Name (or Number;- to hide "
                                                "it).").format(line=line)))
            continue
        if not _FIX_KEY_RE.fullmatch(key):
            problems.append(FixProblem(number, ("“{number}” is not a number: a correction is written Number;Name "
                                                "(the number first).").format(number=key)))
            continue
        if key in fixes:
            problems.append(FixProblem(number, ("number {number} is already corrected above: this line is "
                                                "ignored.").format(number=key)))
            continue
        fixes[key] = None if name == HIDE else name
    return fixes, problems


def apply_fixes(number: str, name: str, fixes: Mapping[str, str | None]) -> str | None:
    """The entry's name after “Corrections”: renamed, unchanged, or None (hidden)."""
    if number in fixes:
        return fixes[number]
    return name
