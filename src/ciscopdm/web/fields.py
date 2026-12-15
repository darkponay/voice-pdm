"""The settings the config page sets (config.PAGE_SETTINGS), as its pages show and read them.

Each setting has a label, a kind of field, what the page says when a value is refused (its
placeholders filled where shown: filled(), field_text()), and three conversions that agree
with each other:
    shown(cfg, key)      the value a Config holds, as stored in the database (JSON)
    as_text(field, v)    that value as the form shows it
    parse(field, text)   what was typed, as it would be stored (FieldProblem if it cannot be)
so that parse(as_text(shown(...))) gives the same value back: a setting the admin did not
touch is never seen as changed. check() then validates a value as config.py does (with the
page's own message), and whole() the complete configuration it would give.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ciscopdm import config as config_mod
from ciscopdm.config import Config, ConfigError
from ciscopdm.cucm import soap
from ciscopdm.cucm.admins import MAX_NAME, MAX_REFRESH_SECONDS, name_problem
from ciscopdm.net import parse_ip
from ciscopdm.plural import plural

AXL_VERSION_RE = re.compile(r"^[0-9]{1,2}\.[0-9]{1,2}$")
TEXT_MAX = 255
LIST_MAX = 50  # names, addresses or prefixes in one list
MAX_PEM_SHOWN = 2 * config_mod.MAX_PEM
CR, LF, CRLF = "\r", "\n", "\r\n"
LIMITS = {"max_name": MAX_NAME, "max_seconds": MAX_REFRESH_SECONDS,  # the placeholders of the fields' texts
          "max_writes": config_mod.MAX_LINE_WRITES_PER_DAY, "max_minutes": config_mod.MAX_LINE_SYNC_MINUTES}


def refused(count: int) -> str:
    """What a page says when `count` values are refused."""
    return plural("{count} value to correct (marked under the fields).",
                  "{count} values to correct (marked under the fields).", count).format(count=count)


class FieldProblem(Exception):
    """A value typed on a page cannot be used: `message` says why."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key
        self.message = message


@dataclass(frozen=True)
class Field:
    key: str  # "section.name", as config.PAGE_SETTINGS
    label: str
    kind: str  # "text", "int", "lines" (one per line), "words" (spaces, commas or lines), "choice", "bool", "pem"
    note: str  # under the field: what it is ({max_name}, {max_seconds}, {max_writes}: LIMITS)
    error: str  # when a value is refused (as the note)
    choices: tuple[tuple[str, str], ...] = ()  # (value, as the page names it)
    required: bool = False
    size: int = 40
    placeholder: str = ""

    @property
    def name(self) -> str:
        """The form field's name ("cucm.publisher" -> "cucm-publisher")."""
        return self.key.replace(".", "-").replace("_", "-")


YES_NO = (("1", "Yes"), ("0", "No"))
LIST_RULE = ("One name per line ({max_name} characters at most), without quotation marks, backslashes or control "
             "characters.")
CHOOSE = "Choose one of the values offered."

FIELDS: dict[str, Field] = {f.key: f for f in (
    Field("general.default_region", "Country of National Numbers", "text",
          "The country of numbers written without a country code, like 01 23 45 67 89: a two-letter code (FR, BE, "
          "CH…).",
          "Type a known two-letter country code (FR, BE, CH, GB for the United Kingdom…).",
          required=True, size=4, placeholder="FR"),
    Field("cucm.publisher", "CUCM Publisher", "text",
          "The publisher's name (FQDN), as written in its Tomcat certificate, or its IP address. Cisco PDM sends its "
          "AXL requests there (port 8443).",
          "Type the publisher's name (FQDN) or IP address, without https://, port or path.",
          required=True, size=40, placeholder="cucm-pub.example.net"),
    Field("cucm.api_user", "Cisco PDM AXL Account", "text",
          "Cisco PDM's CUCM application user (AXL and RisPort70), for example cisco-pdm-api (see the README, “CUCM "
          "setup”).",
          "Type the user ID of a CUCM application user ({max_name} characters at most, without quotation marks, "
          "backslashes, “:” or control characters).",
          required=True, size=30, placeholder="cisco-pdm-api"),
    Field("cucm.axl_version", "AXL Version", "text",
          "The AXL schema version: CUCM's (15.0 for CUCM 15) or an older one.",
          "The AXL version is written like 15.0 or 14.0.", required=True, size=6, placeholder="15.0"),
    Field("cucm.risport_nodes", "RisPort70 Nodes", "words",
          "The CUCM nodes asked where the phones are registered, tried in order: one name or IP address per line. "
          "Empty: the publisher.",
          "One node per line: its name (FQDN) or IP address, without https://, port or path.", size=40),
    Field("cucm.ca_pem", "CUCM Certificate", "pem",
          "CUCM's Tomcat certificate (self-signed), or the one of the authority that signed it, in PEM format. "
          "Empty: the system's authorities.",
          "Paste one or more certificates in PEM format (-----BEGIN CERTIFICATE----- … -----END "
          "CERTIFICATE-----)."),
    Field("cucm.device_ownership", "A User's Phones", "choice",
          "The phones that belong to a CUCM user (the Users column of the line directories' list).",
          CHOOSE,
          choices=(("owner", "Owned (Owner User ID)"), ("controlled", "Controlled (Controlled Devices)"),
                   ("both", "Either one"))),
    Field("cucm.inventory_refresh_seconds", "Phone and Line Refresh (seconds)", "int",
          "The interval between two complete readings of the phones, lines and users through AXL (60 at least).",
          "A number of seconds, 60 at least.", size=8),
    Field("cucm.registration_refresh_seconds", "Registration Refresh (seconds)", "int",
          "The interval between two readings, through RisPort70, of each phone's IP address (30 at least).",
          "A number of seconds, 30 at least.", size=8),
    Field("cucm.registration_max_age_seconds", "Registration Validity (seconds)", "int",
          "How long the IP addresses read stay in use when RisPort70 no longer answers (at least twice their "
          "refresh).",
          "A number of seconds, 60 at least and at least twice the registration refresh.", size=8),
    Field("phones.expressway_ips", "Expressway-C Addresses", "words",
          "The internal IP addresses of the Expressway-C servers: requests that come from them go through MRA. One "
          "per line.",
          "One IP address per line.", size=40),
    Field("phones.mra_policy", "Phones Through MRA", "choice",
          "Requests from phones through MRA (Expressway): the IP address check cannot be done on them.",
          CHOOSE,
          choices=(("reject", "Rejected"), ("trust", "Accepted without checking the IP address (weaker)"))),
    Field("phones.dial_format", "Dial Format", "choice",
          "How the phone dials a number from the directory.",
          CHOOSE,
          choices=(("e164", "+33123456789 (CUCM routes + numbers)"),
                   ("prefix", "Outside prefix, then the national number"))),
    Field("phones.outside_prefix", "Outside Prefix", "text",
          "Dialed before the national number when the dial format is “Outside prefix” (often 0).",
          "The outside prefix contains only digits (often 0), or nothing.", size=6),
    Field("phones.language", "Default Screen Language", "choice",
          "Each phone's screens follow its User Locale in CUCM: during an Extension Mobility login, the user's, "
          "else the device profile's; logged out, its Log Out Profile's when Extension Mobility is enabled and that "
          "is a user device profile; then the phone's own, else its Common Device Configuration's, else the "
          "enterprise parameter Default User Locale. This language is for the phones whose User Locale is in a "
          "language Cisco PDM has no screens in, and for every phone before CUCM has been read.", CHOOSE,
          choices=(("en", "English"), ("fr", "French"), ("de", "German"), ("es", "Spanish"))),
    Field("phones.device_prefixes", "Device Name Prefixes", "words",
          "The device name beginnings allowed on Cisco PDM's screens: SEP for desk phones (Jabber, CSF, TCT or BOT, "
          "is refused: its IP address does not identify anyone).",
          "At least one prefix, in letters and digits only (SEP for desk phones).", size=20),
    Field("phones.line_sync_minutes", "Directory Sync Interval (Minutes)", "int",
          "The time between two passes of the directory sync job (System > Directory Sync Jobs), from the end of "
          "one pass to the start of the next. Its safety spacings stay the same whatever it is: a removal waits "
          "for 3 passes at least 10 minutes apart, and two writes of a phone are at least 60 minutes apart. From 1 "
          "to {max_minutes}.",
          "A number of minutes from 1 to {max_minutes}.", size=4),
    Field("phones.line_writes_per_day", "Directory Sync Writes per Phone (24 Hours)", "int",
          "How many times in 24 hours the directory sync job may write one phone's services. Each write restarts the "
          "phone, and two writes of a phone are at least 60 minutes apart. Beyond it, the phone is left alone until "
          "the next Start Processing on System > Directory Sync Jobs. From 1 to {max_writes}.",
          "A number from 1 to {max_writes}.", size=4),
    Field("phones.line_services_excluded", "Devices Left Out of Directory Sync", "words",
          "The CUCM device names that the directory sync never writes, one per line or separated by commas: their "
          "subscriptions stay as they are, so a line directory's service one of them is subscribed to is not "
          "removed. Empty: none.",
          "Device names of 1 to 50 characters, in letters, digits, “.”, “_” and “-” only.", size=20),
    Field("phones.check_subscriptions", "Check Subscriptions", "bool",
          "An Additional Directory opens only on the phones subscribed to its IP Phone Service in CUCM (or all, with "
          "Enterprise Subscription). No: any registered phone that has its address.",
          "Choose Yes or No.", choices=YES_NO),
    Field("web.phone_base_url", "Cisco PDM Address for Phones", "text",
          "The address through which the phones reach Cisco PDM (Apache), in http://, for example "
          "http://server.example.net/pdm.",
          "An http:// (or https://) address like http://server.example.net/pdm, without “?” or “#”.",
          required=True, size=50, placeholder="http://server.example.net/pdm"),
    Field("web.timezone", "Time Zone", "text",
          "The time zone of the times shown on these pages, for example Europe/Paris. Empty: the server's.",
          "An IANA time zone like Europe/Paris, or nothing.", size=30, placeholder="Europe/Paris"),
    Field("web.admin_groups", "Administration Groups", "lines",
          "The CUCM access control groups whose members (application or end users) administer Cisco PDM: one per "
          "line.",
          LIST_RULE, size=40),
    Field("web.admin_users", "Administrator Accounts", "lines",
          "CUCM accounts that administer Cisco PDM whatever their groups: one per line.",
          LIST_RULE, size=40),
    Field("web.admin_refresh_seconds", "Administrator Refresh (seconds)", "int",
          "The interval between two readings of the administrator list in CUCM (30 to {max_seconds}).",
          "A number of seconds from 30 to {max_seconds}.", size=6),
)}
assert set(FIELDS) == set(config_mod.PAGE_SETTINGS), "every page setting has a field"


def field_text(message: str) -> str:
    """One of a field's texts (its note or error), LIMITS filled in."""
    return message.format(**LIMITS) if message else message


def filled(field: Field) -> Field:
    """`field` as a page shows it: its texts with LIMITS filled in."""
    return dataclasses.replace(field, note=field_text(field.note), error=field_text(field.error))


def filled_fields() -> dict[str, Field]:
    """FIELDS as a page shows them (filled())."""
    return {key: filled(f) for key, f in FIELDS.items()}


def shown(cfg: Config, key: str) -> Any:
    """The value `cfg` holds for this setting, as the database would keep it."""
    section, name = key.split(".", 1)
    value = getattr(getattr(cfg, section), name)
    if key == "cucm.risport_nodes":  # as configured: empty means "the publisher" (an explicit list stays)
        return list(cfg.cucm.risport_nodes_set)
    if key == "phones.expressway_ips":
        return sorted(str(ip) for ip in value)
    if isinstance(value, tuple):
        return list(value)
    return value


def as_text(field: Field, value: Any) -> str:
    """A stored value as its form field shows it."""
    if field.kind in ("lines", "words"):
        return "\n".join(str(v) for v in value or ())
    if field.kind == "bool":
        return "1" if value else "0"
    return "" if value is None else str(value)


def parse(field: Field, text: str) -> Any:
    """What was typed in a field, as it would be stored. FieldProblem if it cannot be."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if field.kind == "pem":
        return text.strip()  # as config.py keeps it
    if field.kind in ("lines", "words"):
        parts = text.split("\n") if field.kind == "lines" else re.split(r"[\s,;]+", text)
        values: list[str] = []
        for part in parts:
            part = _clean(part)
            if part and part.casefold() not in {v.casefold() for v in values}:
                values.append(part)
        if len(values) > LIST_MAX:
            raise FieldProblem(field.key, "{max} values at most.".format(max=LIST_MAX))
        if field.key == "phones.device_prefixes":
            values = [v.upper() for v in values]
        elif field.key == "phones.line_services_excluded":
            # ASCII names only: upper() turns some other letters into A-Z (U+017F into "S"), and check()
            # must refuse them as typed.
            values = [v.upper() if v.isascii() else v for v in values]
        if field.key == "phones.expressway_ips":
            ips = [parse_ip(v) for v in values]
            if any(ip is None for ip in ips):
                raise FieldProblem(field.key, field_text(field.error))
            values = sorted({str(ip) for ip in ips})
        return values
    value = _clean(text)
    if len(value) > TEXT_MAX:
        raise FieldProblem(field.key, "{max} characters at most.".format(max=TEXT_MAX))
    if field.kind == "int":
        if not re.fullmatch(r"[0-9]{1,8}", value):
            raise FieldProblem(field.key, field_text(field.error))
        return int(value)
    if field.kind in ("choice", "bool"):
        if value not in {c for c, _name in field.choices}:
            raise FieldProblem(field.key, field_text(field.error))
        return value == "1" if field.kind == "bool" else value
    if field.key == "general.default_region":
        value = value.upper()
    elif field.key == "web.phone_base_url":
        value = value.rstrip("/")
    return value


def parse_lenient(field: Field, text: str) -> Any:
    """What was typed in a refused field, to show it again as typed (not stored)."""
    text = text.replace(CRLF, LF).replace(CR, LF)
    if field.kind == "pem":
        return text.strip()[:MAX_PEM_SHOWN]
    if field.kind in ("lines", "words"):
        return [_clean(p)[:TEXT_MAX] for p in text.split(LF) if _clean(p)][:LIST_MAX * 2]
    return _clean(text)[:TEXT_MAX]


def _clean(text: str) -> str:
    """One value as typed: no control characters, white space at its ends dropped."""
    return "".join(c for c in text if ord(c) >= 32 and ord(c) != 127).strip()


def check(field: Field, value: Any, path: Path) -> None:
    """Validate one value as config.py does, with the page's own message (FieldProblem)."""
    if field.required and value in ("", [], None):
        raise FieldProblem(field.key, field_text(field.error))
    if field.key == "cucm.axl_version" and not AXL_VERSION_RE.fullmatch(str(value)):
        raise FieldProblem(field.key, field_text(field.error))
    if field.key == "cucm.api_user" and (name_problem(value) is not None or ":" in value):
        raise FieldProblem(field.key, field_text(field.error))
    if field.kind == "lines" and any(name_problem(v) is not None for v in value):
        bad = next(v for v in value if name_problem(v) is not None)
        raise FieldProblem(field.key, "“{name}”: {error}".format(name=bad[:MAX_NAME], error=field_text(field.error)))
    if field.key == "phones.line_services_excluded" and isinstance(value, list):
        bad = next((v for v in value if not isinstance(v, str) or not config_mod.DEVICE_NAME_RE.fullmatch(v)), None)
        if bad is not None:
            raise FieldProblem(field.key, "“{name}”: {error}".format(name=str(bad)[:MAX_NAME],
                                                                     error=field_text(field.error)))
    if field.key == "cucm.ca_pem" and value:
        if len(value) > config_mod.MAX_PEM or "-----BEGIN CERTIFICATE-----" not in value:
            raise FieldProblem(field.key, field_text(field.error))
        try:
            soap.tls_context(value)
        except soap.CucmError:
            raise FieldProblem(field.key, "This text is not a readable PEM certificate: paste the whole certificate, "
                                          "the -----BEGIN CERTIFICATE----- and -----END CERTIFICATE----- lines "
                                          "included.")
    overrides = {field.key: value}
    # The rule between the two registration intervals is checked on the whole (fields.whole()):
    # alone, one of them gets a partner that cannot conflict with it.
    if field.key == "cucm.registration_refresh_seconds" and isinstance(value, int) and not isinstance(value, bool):
        overrides["cucm.registration_max_age_seconds"] = max(60, 2 * value)
    elif field.key == "cucm.registration_max_age_seconds":
        overrides["cucm.registration_refresh_seconds"] = 30
    try:
        config_mod.parse({}, path, overrides)
    except ConfigError:
        raise FieldProblem(field.key, field_text(field.error)) from None


def problems(values: Mapping[str, Any], path: Path) -> dict[str, str]:
    """{key: the page's message} for the values that cannot be used, each checked on its own."""
    out = {}
    for key, value in values.items():
        try:
            check(FIELDS[key], value, path)
        except FieldProblem as problem:
            out[key] = problem.message
    return out


def whole(path: Path, overrides: Mapping[str, Any]) -> Config:
    """The configuration the file and these settings give, validated as at start (ConfigError)."""
    return config_mod.load(path, {k: v for k, v in overrides.items() if v is not None})


# Problems of the configuration as a whole, as the pages say them (and the field they concern).
WHOLE_PROBLEMS = (
    ("registration_max_age_seconds must be at least twice", "cucm.registration_max_age_seconds",
     "The registration validity must be at least twice the registration refresh."),
    ("web.admin_groups and web.admin_users are both empty", "web.admin_groups",
     "The administration groups and accounts are both empty: nobody could log in to the configuration site."),
)


def whole_problem(exc: ConfigError) -> tuple[str | None, str]:
    """(the field it concerns or None, the page's message) for a refused configuration."""
    text = str(exc)
    for fragment, key, message in WHOLE_PROBLEMS:
        if fragment in text:
            return key, message
    return None, "The complete configuration is refused ({reason}).".format(reason=text)


def startable(cfg: Config) -> str | None:
    """Why the service could not start normally with `cfg` (the page's message), or None."""
    if not cfg.cucm_set:
        return ("The CUCM publisher and Cisco PDM's AXL account must stay set: without them, Cisco PDM would restart "
                "in setup mode.")
    if not cfg.web.phone_base_url:
        return "Cisco PDM's address for phones must stay set: without it, Cisco PDM would restart in setup mode."
    return None


def digest(settings: Mapping[str, Any], keys: Iterable[str], extra: object = None) -> str:
    """A short digest of the settings a page shows (and of `extra`, e.g. when the password
    was set): a page saved over settings changed since it was shown is refused."""
    shown_now = {k: settings.get(k) for k in sorted(keys)}
    text = json.dumps([shown_now, extra], sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:20]
