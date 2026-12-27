"""The settings that the pages set (config.PAGE_SETTINGS), each with its field.

A field holds the setting's label, its limits, its default, and what the online help says of it: a description is written
once, here. Three conversions agree with each other:

    shown(cfg, key)            the value a Config holds, as stored in the database (JSON)
    forms.as_text(field, v)    that value as the form shows it
    forms.read(), normal()     what was typed, as it would be stored

so that reading what a page shows gives the same value back: a setting the administrator did not touch is never seen as
changed. problem() then checks a value as config.py does, and whole() the complete configuration it would give.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from voiceapps_client.forms import Field

from voicepdm import config as config_mod
from voicepdm.config import Config, ConfigError
from voicepdm.net import parse_ip

LIST_MAX = 50  # names, addresses or prefixes in one list
NAME_SHOWN = 128  # characters of a refused name that its message repeats
CHECK_SUBSCRIPTIONS = "phones.check_subscriptions"
PHONE_URL = "web.phone_base_url"


def shown(cfg: Config, key: str) -> Any:
    """The value `cfg` holds for this setting, as the database would keep it."""
    section, name = key.split(".", 1)
    value = getattr(getattr(cfg, section), name)
    if key == "phones.expressway_ips":
        return sorted(str(ip) for ip in value)
    if isinstance(value, tuple):
        return list(value)
    return value


_DEFAULTS = config_mod.parse({}, Path("config.toml"), {})


def _field(key: str, label: str, kind: str = "text", choices: tuple[tuple[str, str], ...] = (), **more: Any) -> Field:
    return Field(key, label, kind, choices, default=shown(_DEFAULTS, key), **more)


def _seconds(key: str, label: str, low: int, help: str) -> Field:
    return _field(key, label, "int", required=True, size=8, longest=8, low=low, error=f"{low} seconds at least.", help=help)


FIELDS: dict[str, Field] = {f.key: f for f in (
    # ----- CUCM Refresh Settings -----
    _seconds("cucm.inventory_refresh_seconds", "Phone and Line Refresh (seconds)", 60,
             "The interval between two complete readings of the phones, lines and users through AXL. It does not set when the "
             "directory sync job runs: its passes read CUCM afresh at their own interval, Directory Sync Interval (Minutes) on "
             "Phone Settings."),
    _field("cucm.device_ownership", "A User's Phones", "choice",
           (("owner", "Owned (Owner User ID)"), ("controlled", "Controlled (Controlled Devices)"), ("both", "Either one")),
           help="Which phones belong to a CUCM user, as the Users column of the line directories' list shows them: the phones "
                "they own (Owner User ID), the phones they control (Controlled Devices), or either one."),
    _seconds("cucm.registration_refresh_seconds", "Registration Refresh (seconds)", 30,
             "The interval between two readings, through RisPort70, of each phone's IP address."),
    _seconds("cucm.registration_max_age_seconds", "Registration Validity (seconds)", 60,
             "How long the IP addresses read stay in use when RisPort70 no longer answers: at least twice the registration "
             "refresh. After that, phones are told the service is unavailable."),
    _field("cucm.risport_nodes", "RisPort70 Nodes", "words", size=40, after="(one per line)",
           error="One node per line: its name (FQDN) or IP address, without https://, port or path.",
           help="The CUCM servers asked where the phones are registered, tried in order, one per line. Empty: the publisher, "
                "which answers for the whole cluster. As these servers get the account's password, each must be a server of "
                "this cluster (Cisco Unified CM Administration > System > Server), and it is tested before the page is saved. "
                "Another publisher on Voice Apps Administration empties this field."),
    # ----- Phone Settings -----
    _field(PHONE_URL, "PDM Address for Phones", required=True,
           error="An http:// (or https://) address like http://server.example.net/pdm, without “?” or “#”.",
           help="The address through which the phones reach PDM, usually in http://, for example "
                "http://server.example.net/pdm. It is the start of every service URL PDM gives to CUCM (each additional "
                "directory's and each line directory's)."),
    _field("phones.language", "Default Screen Language", "choice",
           (("en", "English"), ("fr", "French"), ("de", "German"), ("es", "Spanish")),
           help="The language of PDM's screens on the phones whose User Locale in CUCM is in a language other than "
                "English, French, German or Spanish, and on every phone before PDM has read CUCM. Every other phone "
                "follows its User Locale: see <a href=\"#screen-language\">The phones' language</a>."),
    _field("general.default_region", "Country of National Numbers", required=True, size=4,
           error="Type a known two-letter country code (FR, BE, CH, GB for the United Kingdom…).",
           help="The country of numbers written without a country code, like 01 23 45 67 89: a two-letter code (FR, BE, CH…). "
                "Imported numbers are stored in the international format (+E.164)."),
    _field("phones.dial_format", "Dial Format", "choice",
           (("e164", "+33123456789 (CUCM routes + numbers)"), ("prefix", "Outside prefix, then the national number")),
           help="How the phone dials a number from a directory: in the international format (+33123456789, when CUCM routes "
                "\"+\" numbers), or the outside prefix then the national number."),
    _field("phones.outside_prefix", "Outside Prefix", size=6,
           error="The outside prefix contains only digits (often 0), or nothing.",
           help="Dialed before the national number with the dial format \"Outside prefix\" (often 0)."),
    _field(CHECK_SUBSCRIPTIONS, "Check Subscriptions", "bool",
           note="Without this check, any registered phone that has the address of an additional directory can open it.",
           help="An additional directory opens only on the phones subscribed to its IP Phone Service in CUCM (or on every phone, "
                "with Enterprise Subscription). Without this check, any registered phone that has its address can open it."),
    _field("phones.device_prefixes", "Device Name Prefixes", "words", required=True, size=20, after="(one per line)",
           error="At least one prefix, in letters and digits only (SEP for desk phones).",
           help="The device name beginnings allowed on PDM's screens: SEP for desk phones. Jabber devices are refused: "
                "their IP address does not identify anyone. The directory sync writes to these phones only."),
    _field("phones.line_sync_minutes", "Directory Sync Interval (Minutes)", "int", required=True, size=4, low=1,
           high=config_mod.MAX_LINE_SYNC_MINUTES,
           help="The time between two passes of the directory sync job, from the end of one pass to the start of the next. A pass "
                "that ended with work left (its 50 writes, or its 15 minutes) is followed at once, whatever it is. It sets when "
                "the passes come, and nothing else: the job's safety spacings stay the same whatever the interval. A removal is "
                "written only once 3 passes at least 10 minutes apart planned it (20 minutes at the earliest: usually 20 to 30 "
                "minutes after the change with the default interval, two to three intervals with a longer one); two writes of a "
                "phone are at least 60 minutes apart; a pass ends after 15 minutes; phones that are not registered are written "
                "3 every 10 minutes at most; and a started job whose last turn is more than 24 hours old stops. A shorter "
                "interval reads CUCM more often (each pass reads the lines and the services)."),
    _field("phones.line_writes_per_day", "Directory Sync Writes per Phone (24 Hours)", "int", required=True, size=4, low=1,
           high=config_mod.MAX_LINE_WRITES_PER_DAY,
           help="How many times in 24 hours the directory sync job may write one phone's services. Each write restarts the "
                "phone, and two writes of a phone are at least 60 minutes apart. Beyond it, the phone is left alone until the "
                "next Start Processing on Directory Sync Jobs: something undoes PDM's writes (Self Care, a change in CUCM, "
                "a directory renamed again, or a bug). It limits the job only: the writes of <code>voice-pdm directory-sync "
                "apply</code> and <code>restore</code> are not counted, but the job writes no phone within 60 minutes of them. "
                "A new value frees no phone already left alone: Start Processing does (Stop Processing first, if the job is "
                "started)."),
    _field("phones.line_services_excluded", "Devices Left Out of Directory Sync", "words", size=20, after="(one per line)",
           error="Device names of 1 to 50 characters, in letters, digits, “.”, “_” and “-” only.",
           help="The CUCM device names that the directory sync never writes, one per line or separated by commas (for example "
                "phones that cannot load a new configuration). Each name has 1 to 50 characters: letters, digits, \".\", \"_\" "
                "and \"-\"; case does not matter, and it is kept in upper case. Neither the job nor <code>voice-pdm "
                "directory-sync apply</code> subscribes, unsubscribes or rewrites a device listed here, and "
                "<code>restore</code> refuses it: its changes are held, and listed in Held Items on Directory Sync Jobs until "
                "this setting changes. Its number still gets its service. Its subscriptions stay as they are, and PDM "
                "removes a service only once no device has a row of it: a line directory's service that a device listed here is "
                "subscribed to is not removed while it is listed (its removal waits, \"1 subscription remains\"). Until a new "
                "list applies, <code>apply</code> and <code>restore</code> refuse to start (saved settings not applied yet)."),
    _field("phones.mra_policy", "Phones Through MRA", "choice",
           (("reject", "Rejected"), ("trust", "Accepted without checking the IP address (weaker)")),
           help="Requests from phones through Mobile and Remote Access (Expressway), on which the IP address check cannot be "
                "done: rejected, or accepted without checking the IP address (weaker)."),
    _field("phones.expressway_ips", "Expressway-C Addresses", "words", size=40, after="(one per line)",
           error="One IP address per line.",
           help="The internal IP addresses of the Expressway-C servers, one per line: requests that come from them go through "
                "MRA."),
)}
assert set(FIELDS) == set(config_mod.PAGE_SETTINGS), "every page setting has a field"


def with_defaults_of(cfg: Config | None) -> dict[str, Field]:
    """FIELDS with the defaults of this configuration, the one without any saved setting: the phones' address follows the
    pages' own (config.py)."""
    if cfg is None:
        return FIELDS
    return {key: dataclasses.replace(field, default=shown(cfg, key)) for key, field in FIELDS.items()}


def normal(key: str, value: Any) -> Any:
    """A value as typed, as it would be stored. Never raises: problem() says what cannot be used."""
    if key == "phones.device_prefixes":
        return [v.upper() for v in value]
    if key == "phones.line_services_excluded":
        # ASCII names only: upper() turns some other letters into A-Z (U+017F into "S"), and problem() must refuse them as
        # typed.
        return [v.upper() if v.isascii() else v for v in value]
    if key == "phones.expressway_ips":
        ips = [parse_ip(v) for v in value]
        return value if None in ips else sorted({str(ip) for ip in ips})
    if key == "general.default_region":
        return value.upper()
    if key == PHONE_URL:
        return value.rstrip("/")
    return value


def problem(field: Field, value: Any, path: Path) -> str:
    """Why this value (as normal() gives it) cannot be used alone, checked as config.py does; "" if it can."""
    key = field.key
    if field.kind == "words" and len(value) > LIST_MAX:
        return f"{LIST_MAX} values at most."
    if key == "phones.line_services_excluded":
        bad = next((v for v in value if not config_mod.DEVICE_NAME_RE.fullmatch(v)), None)
        if bad is not None:
            return f"“{bad[:NAME_SHOWN]}”: {field.error}"
    overrides = {key: value}
    # The rule between the two registration intervals is checked on the whole (whole()): alone, one of them gets a partner
    # that cannot conflict with it.
    if key == "cucm.registration_refresh_seconds":
        overrides["cucm.registration_max_age_seconds"] = max(60, 2 * value)
    elif key == "cucm.registration_max_age_seconds":
        overrides["cucm.registration_refresh_seconds"] = 30
    try:
        config_mod.parse({}, path, overrides)
    except ConfigError:
        return field.error or "This value cannot be used."
    return ""


def whole(path: Path, overrides: Mapping[str, Any]) -> Config:
    """The configuration the file and these settings give, validated as at start (ConfigError)."""
    return config_mod.load(path, {k: v for k, v in overrides.items() if v is not None})


# Problems of the configuration as a whole, as the pages say them (and the field they concern).
WHOLE_PROBLEMS = (
    ("registration_max_age_seconds must be at least twice", "cucm.registration_max_age_seconds",
     "The registration validity must be at least twice the registration refresh."),
)


def whole_problem(exc: ConfigError) -> tuple[str | None, str]:
    """(the field it concerns or None, the page's message) for a refused configuration."""
    text = str(exc)
    for fragment, key, message in WHOLE_PROBLEMS:
        if fragment in text:
            return key, message
    return None, f"The complete configuration is refused ({text})."
