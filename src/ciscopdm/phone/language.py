"""The languages of the phones' screens: English, French, German and Spanish (phone/texts.py
has their words). The config site and the command line are in English only.

A phone's screens are in the language of its CUCM User Locale (State.phone_language), else in
the Default Screen Language (phones.language), never in the one its request names: a phone's
Accept-Language is only compared with it, for the log (negotiate()).
"""

from __future__ import annotations

import re

LANGUAGES = ("en", "fr", "de", "es")


def plural_index(lang: str, n: int, forms: int) -> int:
    """Which of a phone text's `forms` (singular first) says `n` in `lang`: French counts 0
    as singular."""
    if lang == "fr":
        index = 0 if n in (0, 1) else 1
    else:  # en, de, es
        index = 0 if n == 1 else 1
    return min(index, forms - 1)


# ----- which language a phone's header names (PhoneViews logs it; it never chooses) ------

# Matched against an item already stripped: no two runs of white space can trade characters
# (a crafted header must not take quadratic time: it is read on phones' requests).
_ACCEPT_ITEM = re.compile(r"([A-Za-z]{1,8})(?:-[A-Za-z0-9]{1,8})*(?:\s*;\s*q\s*=\s*([01](?:\.\d{0,3})?))?")
MAX_ACCEPT_ITEM = 64  # characters: longer items are not a language


def negotiate(accept_language: str | None) -> str | None:
    """The first of LANGUAGES the phone prefers, from Accept-Language; None when it names
    none of them."""
    if not accept_language:
        return None
    best: tuple[float, int, str] | None = None
    for position, item in enumerate(accept_language.split(",")[:20]):
        item = item.strip()
        if len(item) > MAX_ACCEPT_ITEM:
            continue
        match = _ACCEPT_ITEM.fullmatch(item)
        if match is None:
            continue
        lang = match.group(1).lower()
        quality = float(match.group(2)) if match.group(2) else 1.0
        if lang in LANGUAGES and quality > 0 and (best is None or (quality, -position) > (best[0], -best[1])):
            best = (quality, position, lang)
    return best[2] if best else None
