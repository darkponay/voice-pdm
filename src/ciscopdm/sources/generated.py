"""The entries of the sources Cisco PDM computes from CUCM (cucm/catalog.py). Pure: the
caller reads the catalog and stores the result (Store.sync_contacts).

“CUCM Lines” (kind "cucm_lines"): one entry per directory number of the chosen
partitions. Its settings:
    {"v": 1, "partitions": ["PT_HQ", null], "unassigned": false, "dial": "dn",
     "names": ["{alerting|display|label}", "{dn}"], "fixes": "7101;Accueil 20A"}
- partitions: by name, at least one; null is the <None> partition.
- unassigned: also the DNs that are on no device (they may forward somewhere, or ring
  nowhere). A DN only on a device profile (Extension Mobility) counts as on a device.
- dial: "dn", the DN as is (internal: no PSTN route needed); or "e164", the External
  Phone Number Mask of the chosen appearance applied to the DN, the DN when there is
  none (and a note says how many).
- names / fixes: sources/naming.py. A correction's number is the entry's DN, its
  number, or the number the phone dials (as the pages show it, with the outside-line
  prefix when phones.dial_format is "prefix"); corrections that match no entry are
  said.
A shared line gives one entry, its fields from the appearance catalog.Appearance.rank
chooses.

“CUCM Users” (kind "cucm_users"): one entry per active CUCM end user and
chosen number. Its settings:
    {"v": 1, "ldap": ["LDS-Partners"], "local": false,
     "numbers": ["telephone", "lines"], "line_partitions": ["PT_Partners"], "line_dial": "dn",
     "names": ["{lastname} {firstname}", "{displayname}"], "fixes": ""}
- ldap: the LDAP directories (CUCM's names) whose users are taken, or "all"; local:
  also the users not synced from LDAP. At least one of the two.
- numbers: "telephone" (Telephone Number, kind work), "mobile", "homephone" (personal: the
  pages warn), "lines" (kind work): the user's lines in line_partitions, i.e. the
  lines of the devices they own (Owner User ID) and their Primary Extension, dialed
  as line_dial says (as “CUCM Lines”'s dial). A number from LDAP that is one of the
  user's lines (its DN or its +E.164) is kept once, as the line. LDAP numbers go
  through contacts.contact_number (+E.164, or a short internal number).
- A user's name is the same for all their numbers (the phone adds “(mob)”... when
  one person has several); a correction renames or hides one number.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from ciscopdm.contacts import Contact, contact_number
from ciscopdm.cucm.catalog import Catalog, CucmUser, DnRecord
from ciscopdm.numbers import dial_string, line_e164
from ciscopdm.plural import plural
from ciscopdm.sources import naming

VERSION = 1
DIALS = ("dn", "e164")
NO_PARTITION = None  # in "partitions": the <None> partition
_DIALABLE = re.compile(r"\+?[0-9*#]+")  # a DN a phone can dial (not a pattern such as 71XX)
NOTES_SHOWN = 10  # DNs named in one note


NONE_PARTITION = "<None>"  # CUCM's name for the <None> partition


def _and(names: Sequence[str]) -> str:
    """“A and B and C”."""
    text = names[0]
    for name in names[1:]:
        text = "{first} and {second}".format(first=text, second=name)
    return text


class SettingsError(ValueError):
    """A source definition this code cannot use; the message says why (also what a job
    stores)."""

    def __init__(self, template: str, **args: Any) -> None:
        self.message = template.format(**args)
        super().__init__(self.message)


# Why a stored definition cannot be used (SettingsError).
OTHER_VERSION = "This source was saved by another version of Cisco PDM: it cannot be read here."
UNREADABLE = "The definition of this source cannot be read."
INVALID = "The definition of this source is invalid: {reason}"
UNKNOWN_KIND = "Unknown source type: {kind}."
LINES_UNREAD = "CUCM's lines have not been read yet."  # Built.error


@dataclass(frozen=True)
class LinesSettings:
    partitions: tuple[str | None, ...]
    unassigned: bool
    dial: str
    rule: naming.NameRule
    fixes: Mapping[str, str | None]
    fix_problems: tuple[naming.FixProblem, ...]
    names: tuple[str, ...]  # as written
    fixes_text: str

    def to_json(self) -> dict[str, Any]:
        return {
            "v": VERSION, "partitions": list(self.partitions), "unassigned": self.unassigned, "dial": self.dial,
            "names": list(self.names), "fixes": self.fixes_text,
        }


def lines_settings(
    partitions: Sequence[str | None],
    *,
    unassigned: bool = False,
    dial: str = "dn",
    names: Sequence[str] | None = None,
    fixes: str = "",
) -> LinesSettings:
    """A “CUCM Lines” definition, checked. Raises SettingsError or naming.NamingError
    (both with a message). Corrections that cannot be read are in fix_problems."""
    chosen = _partitions(partitions)
    if not chosen:
        raise SettingsError("Check at least one partition.")
    if dial not in DIALS:
        raise SettingsError("Unknown dialed number: {dial}.", dial=repr(dial))
    lines = list(names) if names is not None else list(naming.DEFAULT_RULES["cucm_lines"])
    rule = naming.parse_rule(lines, "cucm_lines")
    fix_map, problems = naming.parse_fixes(fixes)
    return LinesSettings(
        partitions=tuple(chosen), unassigned=bool(unassigned), dial=dial, rule=rule, fixes=fix_map,
        fix_problems=tuple(problems), names=rule.source, fixes_text=fixes.replace("\r\n", "\n").strip("\n"),
    )


def read_lines_settings(settings: Mapping[str, Any]) -> LinesSettings:
    """The definition a source keeps. Raises SettingsError when it is not one this code
    reads (another version): the source then gives no entries and says why."""
    if settings.get("v") != VERSION:
        raise SettingsError(OTHER_VERSION)
    try:
        partitions = settings["partitions"]
        names = settings.get("names")
        if not isinstance(partitions, list) or (names is not None and not isinstance(names, list)):
            raise TypeError
        return lines_settings(partitions, unassigned=bool(settings.get("unassigned")),
                              dial=str(settings.get("dial", "dn")), names=names, fixes=str(settings.get("fixes", "")))
    except (KeyError, TypeError, AttributeError):
        raise SettingsError(UNREADABLE) from None
    except naming.NamingError as exc:  # the Name Template's own message
        raise SettingsError(INVALID, reason=str(exc)) from None


ALL_LDAP = "all"  # in "ldap": every LDAP directory
# The numbers of a “CUCM Users” source: field -> (the entry's kind, its name on the
# pages: CUCM's End User field)
USER_NUMBERS = {
    "telephone": ("work", "Telephone Number"),
    "mobile": ("mobile", "Mobile Number"),
    "homephone": ("home", "Home Number"),
    "lines": ("work", "Lines"),
}
PERSONAL = ("mobile", "homephone")  # readable on every phone that opens the directory: the pages warn


@dataclass(frozen=True)
class UsersSettings:
    ldap: tuple[str, ...] | None  # None: every LDAP directory
    local: bool
    numbers: tuple[str, ...]  # in USER_NUMBERS' order
    line_partitions: tuple[str | None, ...]
    line_dial: str
    rule: naming.NameRule
    fixes: Mapping[str, str | None]
    fix_problems: tuple[naming.FixProblem, ...]
    names: tuple[str, ...]
    fixes_text: str

    @property
    def personal(self) -> tuple[str, ...]:
        """The personal numbers it gives (“Mobile Number”, “Home Number”)."""
        return tuple(n for n in self.numbers if n in PERSONAL)

    def to_json(self) -> dict[str, Any]:
        return {
            "v": VERSION, "ldap": ALL_LDAP if self.ldap is None else list(self.ldap), "local": self.local,
            "numbers": list(self.numbers), "line_partitions": list(self.line_partitions), "line_dial": self.line_dial,
            "names": list(self.names), "fixes": self.fixes_text,
        }


def _partitions(names: Sequence[str | None]) -> tuple[str | None, ...]:
    chosen: list[str | None] = []
    for name in names:
        name = None if name is None else name.strip() or None
        if name not in chosen:
            chosen.append(name)
    return tuple(chosen)


def users_settings(
    ldap: Sequence[str] | str,
    *,
    local: bool = False,
    numbers: Sequence[str] = ("telephone",),
    line_partitions: Sequence[str | None] = (),
    line_dial: str = "dn",
    names: Sequence[str] | None = None,
    fixes: str = "",
) -> UsersSettings:
    """A “CUCM Users” definition, checked. Raises SettingsError or
    naming.NamingError (with a message). Unreadable corrections are in fix_problems."""
    if ldap == ALL_LDAP:
        directories: tuple[str, ...] | None = None
    else:
        if isinstance(ldap, str):
            raise SettingsError("The LDAP directories cannot be read.")
        directories = tuple(dict.fromkeys(n.strip() for n in ldap if n and n.strip()))
    if directories == () and not local:
        raise SettingsError("Check at least one LDAP directory, or the local users.")
    unknown = [n for n in numbers if n not in USER_NUMBERS]
    if unknown:
        raise SettingsError("Unknown number: {number}.", number=repr(unknown[0]))
    chosen = tuple(n for n in USER_NUMBERS if n in numbers)
    if not chosen:
        raise SettingsError("Check at least one number.")
    partitions = _partitions(line_partitions)
    if "lines" in chosen and not partitions:
        raise SettingsError("Check at least one partition for the users' lines.")
    if line_dial not in DIALS:
        raise SettingsError("Unknown dialed number: {dial}.", dial=repr(line_dial))
    lines = list(names) if names is not None else list(naming.DEFAULT_RULES["cucm_users"])
    rule = naming.parse_rule(lines, "cucm_users")
    fix_map, problems = naming.parse_fixes(fixes)
    return UsersSettings(
        ldap=directories, local=bool(local), numbers=chosen, line_partitions=partitions, line_dial=line_dial,
        rule=rule, fixes=fix_map, fix_problems=tuple(problems), names=rule.source,
        fixes_text=fixes.replace("\r\n", "\n").strip("\n"),
    )


def read_users_settings(settings: Mapping[str, Any]) -> UsersSettings:
    """The definition a “CUCM Users” source keeps (see read_lines_settings)."""
    if settings.get("v") != VERSION:
        raise SettingsError(OTHER_VERSION)
    try:
        ldap, numbers = settings["ldap"], settings["numbers"]
        partitions, names = settings.get("line_partitions", []), settings.get("names")
        if (ldap != ALL_LDAP and not isinstance(ldap, list)) or not isinstance(numbers, list) \
                or not isinstance(partitions, list) or (names is not None and not isinstance(names, list)):
            raise TypeError
        return users_settings(ldap, local=bool(settings.get("local")), numbers=numbers, line_partitions=partitions,
                              line_dial=str(settings.get("line_dial", "dn")), names=names,
                              fixes=str(settings.get("fixes", "")))
    except (KeyError, TypeError, AttributeError):
        raise SettingsError(UNREADABLE) from None
    except naming.NamingError as exc:  # the Name Template's own message
        raise SettingsError(INVALID, reason=str(exc)) from None


class Row(NamedTuple):
    """An entry with where it comes from, for the previews."""

    contact: Contact
    dn: str
    partition: str | None
    device: str | None  # the appearance its fields come from (Appearance.rank)
    named_by: str  # "rule" (the “Name Template”), "dn" (no line of it had a value), "fix" (a correction)


class UserRow(NamedTuple):
    """A “CUCM Users” entry with where it comes from, for the previews."""

    contact: Contact
    userid: str
    origin: str  # “Telephone Number”, “Home Number”, “Line 8015 (PT_Users)”...
    ldap: str | None  # the user's LDAP directory; None: a local user
    named_by: str  # "rule", "userid" (no line of the template had a value), "fix"


@dataclass
class Built:
    """What a source gives: its entries, or None when they cannot be computed now
    (`error` says why; the stored entries are then kept). A job stores `error` and `notes`
    as they are."""

    contacts: list[Contact] | None
    error: str | None = None
    notes: list[str] = field(default_factory=list)  # worth telling the admin
    counts: Counter = field(default_factory=Counter)
    rows: list[Row | UserRow] = field(default_factory=list)  # the entries, for the previews


def line_values(record: DnRecord, region: str) -> dict[str, str | None]:
    """The fields a “Name Template” can use for a DN (naming.FIELDS["cucm_lines"])."""
    chosen = record.chosen
    owner = chosen.owner if chosen else None
    return {
        "dn": record.dn,
        "partition": record.partition,
        "e164": line_e164(record.dn, chosen.mask if chosen else None, region),
        "alerting": record.alerting,
        "alerting_ascii": record.alerting_ascii,
        "display": chosen.display if chosen else None,
        "display_ascii": chosen.display_ascii if chosen else None,
        "label": chosen.label if chosen else None,
        "label_ascii": chosen.label_ascii if chosen else None,
        "dn_description": record.description,
        "device": chosen.device if chosen else None,
        "device_description": chosen.device_description if chosen else None,
        "userid": owner.userid if owner else None,
        "firstname": owner.firstname if owner else None,
        "lastname": owner.lastname if owner else None,
        "displayname": owner.displayname if owner else None,
        "department": owner.department if owner else None,
    }


def user_values(user: CucmUser, line: DnRecord | None, region: str) -> dict[str, str | None]:
    """The fields a “Name Template” can use for a user (naming.FIELDS["cucm_users"]);
    `line`: their first line (in the chosen partitions), for {dn}, {partition}, {e164}."""
    chosen = line.chosen if line else None
    return {
        "userid": user.userid,
        "firstname": user.firstname,
        "lastname": user.lastname,
        "displayname": user.displayname,
        "department": user.department,
        "title": user.title,
        "mail": user.mail,
        "ldap": user.ldap,
        "dn": line.dn if line else None,
        "partition": line.partition if line else None,
        "e164": line_e164(line.dn, chosen.mask if chosen else None, region) if line else None,
    }


def _shown(names: Sequence[str]) -> str:
    return ", ".join(names[:NOTES_SHOWN]) + (" …" if len(names) > NOTES_SHOWN else "")


class _Fixes:
    """“Corrections” as applied, remembering which were used (for the notes)."""

    def __init__(self, fixes: Mapping[str, str | None]) -> None:
        self.fixes = fixes
        self.matched: set[str] = set()  # the corrections that named or hid an entry
        self.shadowed: set[str] = set()  # ... and those that would have, after another one for the same entry

    def find(self, *keys: str | None) -> str | None:
        """The correction for an entry known by these numbers (the first one wins)."""
        found = [k for k in dict.fromkeys(keys) if k and k in self.fixes]
        if not found:
            return None
        self.matched.add(found[0])
        self.shadowed.update(found[1:])
        return found[0]

    def notes(self) -> list[str]:
        notes = []
        unused = [k for k in self.fixes if k not in self.matched and k not in self.shadowed]
        if unused:
            notes.append(plural(
                "{n} correction has no effect: no entry has this DN or number ({fixes}).",
                "{n} corrections have no effect: no entry has these DNs or numbers ({fixes}).",
                len(unused)).format(n=len(unused), fixes=_shown(unused)))
        overridden = [k for k in self.fixes if k in self.shadowed and k not in self.matched]
        if overridden:
            notes.append(plural(
                "{n} correction ignored: another correction of the same entry comes first (the DN, then the "
                "number, then the dialed number) ({fixes}).",
                "{n} corrections ignored: another correction of the same entry comes first (the DN, then the "
                "number, then the dialed number) ({fixes}).",
                len(overridden)).format(n=len(overridden), fixes=_shown(overridden)))
        return notes


def _mask_notes(no_mask: Sequence[str], bad_mask: Sequence[str]) -> list[str]:
    notes = []
    if no_mask:
        notes.append(plural(
            "{n} line without an External Phone Number Mask: its DN is dialed ({lines}).",
            "{n} lines without an External Phone Number Mask: their DN is dialed ({lines}).",
            len(no_mask)).format(n=len(no_mask), lines=_shown(no_mask)))
    if bad_mask:
        notes.append(plural(
            "{n} line whose External Phone Number Mask gives no usable number: its DN is dialed ({lines}).",
            "{n} lines whose External Phone Number Mask gives no usable number: their DN is dialed ({lines}).",
            len(bad_mask)).format(n=len(bad_mask), lines=_shown(bad_mask)))
    return notes


def _twin_note(parts_of: Mapping[str, set[str]], dials_dn: set[str]) -> list[str]:
    """The DNs an entry dials as they are while several chosen partitions have them."""
    twice = [f"{dn} ({_and(sorted(parts_of[dn]))})" for dn in sorted(dials_dn) if len(parts_of.get(dn, ())) > 1]
    if not twice:
        return []
    return [("These DNs are in several of the chosen partitions: the phone will call the one its CSS finds "
             "first: {dns}.").format(dns=_shown(twice))]


def _missing_partitions(partitions: Sequence[str | None], catalog: Catalog) -> Built | None:
    missing = [p for p in partitions if p is not NO_PARTITION and p not in catalog.partitions]
    if missing and "partitions" not in catalog.refused:
        return Built(None, ("Partition {partitions} not found in CUCM: renamed or deleted? The previous "
                            "entries are kept.").format(partitions=", ".join(missing)))
    return None


def build_lines(
    settings: LinesSettings, catalog: Catalog, region: str, *, dial_format: str = "e164", outside_prefix: str = ""
) -> Built:
    """The entries of a “CUCM Lines” source from the catalog. A chosen partition CUCM
    no longer has gives no entries (Built.error): the source keeps its previous ones.
    `dial_format` / `outside_prefix` (phones.*): what the phone dials, a correction's key."""
    if not catalog.lines_read:
        return Built(None, LINES_UNREAD)
    gone = _missing_partitions(settings.partitions, catalog)
    if gone is not None:
        return gone
    wanted = set(settings.partitions)
    none = NONE_PARTITION
    built = Built([])
    parts_of: dict[str, set[str]] = defaultdict(set)  # DN -> the chosen partitions that have it
    dials_dn: set[str] = set()  # the DNs a shown entry dials as they are (the phone's CSS picks the partition)
    no_mask: list[str] = []  # e164: shown entries that dial their DN, the line having no mask
    bad_mask: list[str] = []  # ... or a mask that gives no usable number
    fixes = _Fixes(settings.fixes)
    for record in catalog.dns:
        if record.partition not in wanted:
            continue
        parts_of[record.dn].add(record.partition or none)
        if not record.appearances and not settings.unassigned:
            built.counts["unassigned"] += 1
            continue
        if not _DIALABLE.fullmatch(record.dn):
            built.counts["undialable"] += 1
            continue
        values = line_values(record, region)
        name, last_resort = settings.rule.render(values)
        number, e164 = record.dn, record.dn.startswith("+")
        fallback = settings.dial == "e164" and not values["e164"]
        if settings.dial == "e164" and values["e164"]:
            number, e164 = values["e164"], True
        # A correction names the entry by its DN, its number, or the number the phone dials.
        key = fixes.find(record.dn, number, dial_string(number, e164, dial_format, outside_prefix, region))
        named_by = "dn" if last_resort else "rule"
        if key is not None:
            if settings.fixes[key] is None:
                built.counts["hidden"] += 1
                continue
            name, last_resort, named_by = settings.fixes[key], False, "fix"
            built.counts["renamed"] += 1
        if fallback:
            chosen = record.chosen
            (bad_mask if chosen is not None and chosen.mask else no_mask).append(record.dn)
        built.counts["last_resort"] += last_resort
        contact = Contact(name, number, e164, "work")
        built.contacts.append(contact)
        chosen = record.chosen
        built.rows.append(Row(contact, record.dn, record.partition, chosen.device if chosen else None, named_by))
        if number == record.dn:
            dials_dn.add(record.dn)
    built.counts["entries"] = len(built.contacts)
    built.notes += _mask_notes(no_mask, bad_mask)
    built.notes += _twin_note(parts_of, dials_dn)
    built.notes += fixes.notes()
    if built.counts["last_resort"]:
        built.notes.append(plural(
            "{n} entry named by its DN: no line of the name template had a value.",
            "{n} entries named by their DN: no line of the name template had a value.",
            built.counts["last_resort"]).format(n=built.counts["last_resort"]))
    return built


def user_lines(catalog: Catalog) -> dict[str, list[DnRecord]]:
    """Each user's lines (casefolded user ID): their Primary Extension first, then the
    lines of the devices they own (Owner User ID), in the catalog's order, each once."""
    by_id = {record.id: record for record in catalog.dns}
    lines: dict[str, list[DnRecord]] = defaultdict(list)
    for user, ids in catalog.primary.items():
        lines[user] += [by_id[i] for i in ids if i in by_id]
    for record in catalog.dns:
        for appearance in record.appearances:
            if appearance.owner is not None:
                mine = lines[appearance.owner.userid.casefold()]
                if record not in mine:
                    mine.append(record)
    return lines


def naming_line(lines: Sequence[DnRecord], partitions: set[str | None] | None) -> DnRecord | None:
    """The line a user's {dn}, {partition}, {e164} come from: their first dialable line in
    `partitions` (the ticked ones when “Lines” is ticked, else None), else their first
    line (Primary Extension first, see user_lines)."""
    if partitions is not None:
        for record in lines:
            if record.partition in partitions and _DIALABLE.fullmatch(record.dn):
                return record
    return lines[0] if lines else None


def build_users(
    settings: UsersSettings, catalog: Catalog, region: str, *, dial_format: str = "e164", outside_prefix: str = ""
) -> Built:
    """The entries of a “CUCM Users” source from the catalog. An LDAP directory
    or a line partition CUCM no longer has gives no entries (Built.error): the source
    keeps its previous ones."""
    if not catalog.users_read:
        return Built(None, "CUCM's users have not been read yet.")
    with_lines = "lines" in settings.numbers
    if not catalog.lines_read:  # also the fields {dn}, {partition}, {e164} and the numbers kept once
        return Built(None, LINES_UNREAD)
    if settings.ldap is not None and "ldap" not in catalog.refused:
        missing = [n for n in settings.ldap if n not in catalog.ldap_names]
        if missing:
            return Built(None, ("LDAP directory {directories} not found in CUCM: renamed or deleted? The "
                                "previous entries are kept.").format(directories=", ".join(missing)))
    if with_lines:
        gone = _missing_partitions(settings.line_partitions, catalog)
        if gone is not None:
            return gone
    wanted = set(settings.line_partitions)
    lines_of = user_lines(catalog)
    none = NONE_PARTITION
    labels = {field_name: label for field_name, (_kind, label) in USER_NUMBERS.items()}
    built = Built([])
    # Lines dialed by their DN for want of a mask: each line once (a shared line has several owners).
    no_mask: dict[str, str] = {}  # the line ("Line 7101 (PT_A)") -> its DN
    bad_mask: dict[str, str] = {}
    parts_of: dict[str, set[str]] = defaultdict(set)  # DN -> the chosen partitions that have it
    dials_dn: set[str] = set()  # the DNs an entry dials as they are
    if with_lines:
        for record in catalog.dns:
            if record.partition in wanted:
                parts_of[record.dn].add(record.partition or none)
    fixes = _Fixes(settings.fixes)
    for user in catalog.users:
        if user.ldap is None:
            if not settings.local:
                continue
        elif settings.ldap is not None and user.ldap not in settings.ldap:
            continue
        if not user.active:
            built.counts["inactive"] += 1
            continue
        everything = lines_of.get(user.userid.casefold(), [])
        mine = [r for r in everything if r.partition in wanted and _DIALABLE.fullmatch(r.dn)]
        first = naming_line(everything, wanted if with_lines else None)
        name, last_resort = settings.rule.render(user_values(user, first, region))
        # (number, e164, kind, origin, DN, how a line dialed by its DN fell back: "no" / "bad" mask)
        entries: list[tuple[str, bool, str, str, str | None, str | None]] = []
        known: set[str] = set()  # the user's numbers so far: their lines' DN and +E.164, then LDAP's
        for record in mine if with_lines else ():
            chosen = record.chosen
            external = line_e164(record.dn, chosen.mask if chosen else None, region)
            number, e164, fallback = record.dn, record.dn.startswith("+"), None
            if settings.line_dial == "e164":
                if external:
                    number, e164 = external, True
                else:
                    fallback = "bad" if chosen is not None and chosen.mask else "no"
            if number in known or record.dn in known:  # the same DN in two partitions, or one external number
                built.counts["same_number"] += 1
                continue
            known.update(n for n in (record.dn, external) if n)
            origin = "Line {dn} ({partition})".format(dn=record.dn, partition=record.partition or none)
            entries.append((number, e164, "work", origin, record.dn, fallback))
        for field_name in ("telephone", "mobile", "homephone"):
            raw = getattr(user, field_name) if field_name in settings.numbers else None
            if not raw:
                continue
            got = contact_number(raw, region, outside_prefix)
            if got is None:
                built.counts["unusable"] += 1
                continue
            if got[0] in known:  # one of their lines, or a number already given
                built.counts["same_number"] += 1
                continue
            known.add(got[0])
            kind = USER_NUMBERS[field_name][0]
            entries.append((got[0], got[1], kind, labels[field_name], None, None))
        if not entries:
            built.counts["no_number"] += 1
            continue
        built.counts["users"] += 1
        for number, e164, kind, origin, dn, fallback in entries:
            key = fixes.find(dn, number, dial_string(number, e164, dial_format, outside_prefix, region))
            entry_name, named_by = name, "userid" if last_resort else "rule"
            if key is not None:
                if settings.fixes[key] is None:
                    built.counts["hidden"] += 1
                    continue
                entry_name, named_by = settings.fixes[key], "fix"
                built.counts["renamed"] += 1
            if fallback:
                (bad_mask if fallback == "bad" else no_mask).setdefault(origin, dn)
            if dn is not None and number == dn:
                dials_dn.add(dn)
            built.counts["last_resort"] += named_by == "userid"
            contact = Contact(entry_name, number, e164, kind)
            built.contacts.append(contact)
            built.rows.append(UserRow(contact, user.userid, origin, user.ldap, named_by))
    built.counts["entries"] = len(built.contacts)
    built.notes += _mask_notes(list(no_mask.values()), list(bad_mask.values()))
    built.notes += _twin_note(parts_of, dials_dn)
    built.notes += fixes.notes()
    if built.counts["last_resort"]:
        built.notes.append(plural(
            "{n} entry named by its User ID: no line of the name template had a value.",
            "{n} entries named by their User ID: no line of the name template had a value.",
            built.counts["last_resort"]).format(n=built.counts["last_resort"]))
    return built


def build_source(
    kind: str, settings: Mapping[str, Any], catalog: Catalog, region: str, *, dial_format: str = "e164",
    outside_prefix: str = "",
) -> Built:
    """What a generated source gives now. Raises SettingsError for a definition this code
    cannot read (the source then gives no entries, and says why)."""
    if kind == "cucm_lines":
        return build_lines(read_lines_settings(settings), catalog, region, dial_format=dial_format,
                           outside_prefix=outside_prefix)
    if kind == "cucm_users":
        return build_users(read_users_settings(settings), catalog, region, dial_format=dial_format,
                           outside_prefix=outside_prefix)
    raise SettingsError(UNKNOWN_KIND, kind=kind)


def read_settings(kind: str, settings: Mapping[str, Any]) -> LinesSettings | UsersSettings:
    """A stored definition of either kind (SettingsError if it cannot be read)."""
    if kind == "cucm_lines":
        return read_lines_settings(settings)
    if kind == "cucm_users":
        return read_users_settings(settings)
    raise SettingsError(UNKNOWN_KIND, kind=kind)
