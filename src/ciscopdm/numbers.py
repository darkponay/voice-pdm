"""Phone number helpers: CUCM mask expansion and +E.164 normalization.

Every number the service stores or compares is in +E.164 form, e.g. "+33199002627".
"""

from __future__ import annotations

import re

import phonenumbers

# Characters CUCM accepts in an External Phone Number Mask.
_MASK_RE = re.compile(r"^[0-9#*+Xx]{1,24}$")


def apply_mask(dn: str, mask: str | None) -> str | None:
    """Apply a CUCM External Phone Number Mask to a directory number (DN).

    CUCM lays the mask over the DN, right-aligned: an X takes the DN digit in the
    same position, any other mask character is kept as is.

        apply_mask("7115", "+33199002627") -> "+33199002627"   (full number, no X)
        apply_mask("7115", "+331990026XX") -> "+33199002615"

    Returns None when there is no mask, the mask is invalid, or it has an X in a
    position the DN does not reach.
    """
    if not mask or not _MASK_RE.match(mask):
        return None
    digits = dn.replace("\\", "")
    out: list[str] = []
    for k in range(1, len(mask) + 1):  # k-th character from the right
        ch = mask[-k]
        if ch in "Xx":
            if k > len(digits):
                return None
            out.append(digits[-k])
        else:
            out.append(ch)
    return "".join(reversed(out))


def to_e164(raw: str | None, region: str = "FR", *, strict: bool = False) -> str | None:
    """Normalize a phone number to +E.164, or return None if it is not usable.

    Accepts the usual written forms: "01 23 45 67 89", "+33 (0)1 23 45 67 89",
    "0033123456789", "tel:+33123456789;ext=12", and CUCM's escaped "\\+33...".
    Short internal extensions (e.g. "7115") are not E.164 and return None.

    A number written with its country code ("+..." or "00...") must have a
    plausible length for its country. A number written without one is read in
    `region` and must belong to an allocated range there, so that short
    extensions are never mistaken for national numbers. strict=True requires an
    allocated range in every case.
    """
    if not raw:
        return None
    text = raw.strip()
    if text.lower().startswith("tel:"):
        text = text[4:]
    text = text.split(";", 1)[0]  # drop ";ext=..." and other URI parameters
    text = text.replace("(0)", "").replace("\\+", "+")
    if not any(c.isdigit() for c in text):
        return None
    try:
        number = phonenumbers.parse(text, region, keep_raw_input=True)
    except phonenumbers.NumberParseException:
        return None
    national_form = number.country_code_source == phonenumbers.CountryCodeSource.FROM_DEFAULT_COUNTRY
    if strict or national_form:
        ok = phonenumbers.is_valid_number(number)
    else:
        ok = phonenumbers.is_possible_number_with_reason(number) == phonenumbers.ValidationResult.IS_POSSIBLE
    if not ok:
        return None
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def display(e164: str) -> str:
    """A +E.164 number written for people: "+33 1 99 00 26 27"."""
    try:
        number = phonenumbers.parse(e164, None)
    except phonenumbers.NumberParseException:
        return e164
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.INTERNATIONAL)


def national_digits(e164: str, region: str) -> str | None:
    """The number as dialed inside `region` (e.g. "0123456789"), or None if it is foreign."""
    try:
        number = phonenumbers.parse(e164, None)
    except phonenumbers.NumberParseException:
        return None
    if phonenumbers.region_code_for_number(number) != region:
        return None
    return re.sub(r"\D", "", phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.NATIONAL))


def dial_string(number: str, e164: bool, dial_format: str, outside_prefix: str, region: str) -> str:
    """What the phone dials for a directory entry.

    "e164":   the +E.164 number as is.
    "prefix": outside_prefix + the number as dialed from `region`
              (national form, or international access code + number for foreign numbers).
    Short internal numbers are always dialed as they are.
    """
    if not e164 or dial_format == "e164":
        return number
    try:
        parsed = phonenumbers.parse(number, None)
    except phonenumbers.NumberParseException:
        return number
    local = phonenumbers.format_out_of_country_calling_number(parsed, region)
    return outside_prefix + re.sub(r"[^\d]", "", local)


def line_e164(dn: str, mask: str | None, region: str = "FR") -> str | None:
    """The +E.164 number of a phone line: its mask applied to the DN.

    Without a mask, a DN that is already in +E.164 form (e.g. "\\+33123456789")
    counts as its own number. Otherwise the line has no external number.
    """
    masked = apply_mask(dn, mask)
    if masked is not None:
        return to_e164(masked, region)
    if dn.replace("\\", "").startswith("+"):
        return to_e164(dn, region)
    return None


def premium_rate(e164: str) -> bool:
    """True for a premium-rate number (French 08 9x, for example): calling it
    costs the company money, so a directory every phone shows should not hold one
    by mistake."""
    try:
        number = phonenumbers.parse(e164, None)
    except phonenumbers.NumberParseException:
        return False
    return phonenumbers.number_type(number) == phonenumbers.PhoneNumberType.PREMIUM_RATE
