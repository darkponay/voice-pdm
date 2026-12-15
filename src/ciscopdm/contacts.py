"""Contacts as the service keeps them, and the text helpers used to sort and search them."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

import phonenumbers

from ciscopdm.numbers import to_e164

KINDS = ("mobile", "home", "work")  # anything else is "other" (None)

_SEPARATORS = re.compile(r"[\s.\-/()]")
# "06,12,34,56,78": commas used between pairs of digits (not pauses such as "2101,1,2").
_COMMA_GROUPS = re.compile(r"\+?\d{1,4}(,\d{2}){3,}")
MAX_INTERNAL_DIGITS = 6
_SHORT_NUMBER = re.compile(rf"^[0-9*#]{{2,{MAX_INTERNAL_DIGITS}}}$")

# Regions whose numbers are dialed in national form from the default region:
# the French overseas departments ("0262 ..." is Réunion, +262 262 ...).
_SHARED_NATIONAL = {"FR": ("RE", "YT", "GP", "BL", "MF", "MQ", "GF", "PM")}


@dataclass(frozen=True)
class Contact:
    name: str
    number: str  # +E.164 when e164 is True, otherwise a short internal number such as "2101"
    e164: bool
    kind: str | None = None  # "mobile", "home", "work" or None


def contact_number(raw: str | None, region: str, outside_prefix: str = "") -> tuple[str, bool] | None:
    """Normalize a contact's number: +E.164 when possible, else a short internal
    number (up to 6 digits, * and #). Returns None if it is neither.

    Numbers saved the way users dial them, with the PBX's outside-line prefix,
    are recognised. Written with a separator after the prefix ("0 04 93 02 34 56",
    "0 00 41 ..."), the prefix reading wins (Nice, not Berlin). Written in one
    block ("00376 812 345"), the international reading wins (Andorra), and the
    prefix reading is the fallback ("00612345678" is 06 12 34 56 78).
    """
    if not raw:
        return None
    text = raw.strip()
    if _COMMA_GROUPS.fullmatch(text):
        text = text.replace(",", " ")
    digits = re.sub(r"[^\d+]", "", text)
    candidates = [text]
    if outside_prefix and digits.startswith(outside_prefix) and len(digits) > len(outside_prefix) + 2:
        stripped = digits[len(outside_prefix) :]
        explicit = re.match(re.escape(outside_prefix) + r"[\s.\-/]", text) is not None
        candidates = [stripped, text] if explicit else [text, stripped]

    for candidate in candidates:  # an allocated number first
        e164 = _allocated(candidate, region)
        if e164:
            return e164, True
    # Then a plausible one (a range newer than our metadata), but never a foreign
    # number that was not written with "+".
    home = f"+{phonenumbers.country_code_for_region(region)}"
    for candidate in candidates:
        e164 = to_e164(candidate, region)
        if e164 and (candidate.lstrip().startswith("+") or e164.startswith(home)):
            return e164, True
    short = _SEPARATORS.sub("", text)
    if _SHORT_NUMBER.match(short):
        return short, False
    return None


def _allocated(candidate: str, region: str) -> str | None:
    e164 = to_e164(candidate, region, strict=True)
    if e164:
        return e164
    digits = re.sub(r"\D", "", candidate)
    if not candidate.lstrip().startswith("+") and digits.startswith("0") and not digits.startswith("00"):
        for other in _SHARED_NATIONAL.get(region, ()):  # national form of an overseas department
            e164 = to_e164(candidate, other, strict=True)
            if e164:
                return e164
    return None


# Letters that Unicode does not decompose into a base letter plus an accent.
_LIGATURES = str.maketrans({"œ": "oe", "æ": "ae", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ß": "ss", "ı": "i"})


def fold(text: str) -> str:
    """Lower case, no accents, single spaces: for sorting and searching ("Élodie Cœur" -> "elodie coeur")."""
    lowered = text.casefold().translate(_LIGATURES)
    decomposed = unicodedata.normalize("NFKD", lowered)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.split())


def clean_text(text: str) -> str:
    """Remove control characters and collapse whitespace."""
    return " ".join("".join(c for c in text if unicodedata.category(c)[0] != "C").split())


_KIND_WORDS = {
    "mobile": {"mobile", "portable", "cell", "cellulaire", "gsm", "iphone", "cellular"},
    "home": {"home", "domicile", "perso", "personnel", "personal", "maison", "private", "prive"},
    "work": {"work", "bureau", "business", "pro", "professionnel", "travail", "office", "company"},
}


def kind_of(label: str | None) -> str | None:
    """Map a free label ("Téléphone mobile", "Business Phone", "CELL") to a contact kind."""
    if not label:
        return None
    words = set(re.split(r"[^a-z0-9]+", fold(label)))
    for kind, keys in _KIND_WORDS.items():
        if words & keys:
            return kind
    return None
