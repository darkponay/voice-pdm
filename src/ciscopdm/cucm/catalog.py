"""What the sources Cisco PDM generates from CUCM are built from (“CUCM Lines”,
“CUCM Users”): CUCM's directory numbers with each of their appearances, its
users (its own copy, filled by its LDAP sync), their Primary Extensions, and the two
picking lists of the source pages (partitions, LDAP directories). Read-only.

- Every directory number (numplan type 2), also those on no device and those only on a
  device profile: the inventory, which follows the phones, has neither.
- A DN on several devices (a shared line) is one record with several appearances. The
  fields of a line (display, label, mask, device, owner) come from one of them, chosen
  the same way every time (Appearance.rank): desk phones (SEP...) before other phones
  (Jabber...) before device profiles before the rest (CTI ports, CTI Remote Devices...),
  then the one where the DN is line 1, then the lowest device name.
- CUCM writes a +E.164 DN as "\\+33...": records hold "+33...".
- Nothing an admin types goes into this SQL: partitions and LDAP directories are
  chosen in Python, from these lists.

The big queries (lines, users) are read only when a generated source needs them
(load_catalog's need_lines / need_users); the picking lists are two tiny queries, and
a refused one only leaves its list empty (Catalog.refused).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from ciscopdm.cucm import soap
from ciscopdm.cucm.axl import AxlClient

# Every query ends its ORDER BY on a pkid: pages ("{paging}", see AxlClient.sql_all)
# never skip or repeat rows.
LINES_SQL = """
SELECT {paging} n.pkid AS dnid, n.dnorpattern AS dnpattern, rp.name AS partname,
       n.alertingname AS alerting, n.alertingnameascii AS alertingascii, n.description AS dndesc,
       dnpm.pkid AS mapid, dnpm.numplanindex AS lineindex, dnpm.display AS linedisplay,
       dnpm.displayascii AS linedisplayascii, dnpm.label AS linelabel, dnpm.labelascii AS linelabelascii,
       dnpm.e164mask AS e164mask, d.name AS devicename, d.description AS devdesc,
       d.tkclass AS devclass, d.tkmodel AS devmodel,
       eu.userid AS ownerid, eu.firstname AS ownerfirst, eu.lastname AS ownerlast,
       eu.displayname AS ownerdisplay, eu.department AS ownerdept
FROM numplan n
LEFT OUTER JOIN routepartition rp ON rp.pkid = n.fkroutepartition
LEFT OUTER JOIN devicenumplanmap dnpm ON dnpm.fknumplan = n.pkid
LEFT OUTER JOIN device d ON d.pkid = dnpm.fkdevice
LEFT OUTER JOIN enduser eu ON eu.pkid = d.fkenduser
WHERE n.tkpatternusage = 2
ORDER BY n.pkid, dnpm.pkid
"""

USERS_SQL = """
SELECT {paging} eu.userid AS userid, eu.firstname AS firstname, eu.lastname AS lastname,
       eu.displayname AS displayname, eu.telephonenumber AS telephone, eu.mobile AS mobile,
       eu.homephone AS homephone, eu.department AS department, eu.title AS title,
       eu.mailid AS mail, eu.status AS status, dpc.name AS ldapname
FROM enduser eu
LEFT OUTER JOIN directorypluginconfig dpc ON dpc.pkid = eu.fkdirectorypluginconfig
ORDER BY eu.pkid
"""

# Primary Extensions (tkdnusage 1 = "Primary", checked by "cisco-pdm check").
USER_LINES_SQL = """
SELECT {paging} m.pkid AS mapid, eu.userid AS userid, m.fknumplan AS dnid
FROM endusernumplanmap m INNER JOIN enduser eu ON eu.pkid = m.fkenduser
WHERE m.tkdnusage = 1
ORDER BY m.pkid
"""

PARTITIONS_SQL = "SELECT {paging} rp.name AS name FROM routepartition rp ORDER BY rp.name, rp.pkid"
LDAP_SQL = "SELECT {paging} dpc.name AS name FROM directorypluginconfig dpc ORDER BY dpc.name, dpc.pkid"

# What a refusal of each query does, for "cisco-pdm check". The lines, users and Primary
# Extensions are read together (load_catalog): one refused, and the sources generated from
# CUCM keep their last entries. A refused picking list only leaves that list empty.
_NOT_REFRESHED = "sources generated from CUCM cannot be refreshed (they keep their last entries)"
QUERIES = {
    "lines": (LINES_SQL, _NOT_REFRESHED),
    "users": (USERS_SQL, _NOT_REFRESHED),
    "user lines": (USER_LINES_SQL, _NOT_REFRESHED),
    "partitions": (PARTITIONS_SQL, "the source pages cannot offer the partitions"),
    "ldap": (LDAP_SQL, "the source pages cannot offer the LDAP directories"),
}

PHONE, DEVICE_PROFILE = 1, 254  # typeclass
# typemodel: devices of class Phone that are not real phones (ranked with the rest).
CTI_PORT, CTI_REMOTE_DEVICE, UNIVERSAL_TEMPLATE = 72, 635, 645
VIRTUAL_MODELS = (CTI_PORT, CTI_REMOTE_DEVICE, UNIVERSAL_TEMPLATE)
DESK_PREFIXES = ("SEP",)  # desk phones' names (phones.device_prefixes' default); Jabber is CSF, BOT, TCT, TAB...
ACTIVE = "1"  # enduser.status


@dataclass(frozen=True)
class Person:
    """A CUCM end user, as far as a line's owner is concerned."""

    userid: str
    firstname: str | None = None
    lastname: str | None = None
    displayname: str | None = None
    department: str | None = None


@dataclass(frozen=True)
class Appearance:
    """A DN on one device: the fields of that line appearance."""

    map_id: str
    index: int | None  # line 1, 2...
    display: str | None
    display_ascii: str | None
    label: str | None
    label_ascii: str | None
    mask: str | None  # External Phone Number Mask
    device: str
    device_description: str | None
    device_class: int | None
    device_model: int | None
    owner: Person | None  # the device's Owner User ID

    def rank(self) -> tuple:
        """Which appearance gives a shared line its fields: desk phones (SEP...) before
        other phones (Jabber...) before device profiles before anything else (CTI ports,
        CTI Remote Devices, templates...); then the one where the DN is line 1; then the
        lowest device name."""
        real_phone = self.device_class == PHONE and self.device_model not in VIRTUAL_MODELS
        if real_phone and self.device.upper().startswith(DESK_PREFIXES):
            kind = 0
        elif real_phone:
            kind = 1
        elif self.device_class == DEVICE_PROFILE:
            kind = 2
        else:
            kind = 3
        return (kind, 0 if self.index == 1 else 1, self.device.upper(), self.map_id)


@dataclass(frozen=True)
class DnRecord:
    id: str  # numplan.pkid
    dn: str  # "\+33..." written "+33..."
    partition: str | None  # None: the <None> partition
    alerting: str | None
    alerting_ascii: str | None
    description: str | None
    appearances: tuple[Appearance, ...]  # best first (Appearance.rank)

    @property
    def chosen(self) -> Appearance | None:
        """The appearance that gives the line's fields (None: on no device)."""
        return self.appearances[0] if self.appearances else None


@dataclass(frozen=True)
class CucmUser:
    userid: str
    firstname: str | None
    lastname: str | None
    displayname: str | None
    telephone: str | None
    mobile: str | None
    homephone: str | None
    department: str | None
    title: str | None
    mail: str | None
    active: bool
    ldap: str | None  # the LDAP directory that synced it; None: a local user


@dataclass(frozen=True)
class Catalog:
    dns: tuple[DnRecord, ...]  # by partition, then DN
    users: tuple[CucmUser, ...]  # by user ID
    primary: Mapping[str, tuple[str, ...]]  # casefolded user ID -> DN ids (Primary Extensions)
    partitions: tuple[str, ...]
    ldap_names: tuple[str, ...]
    lines_read: bool  # dns were read, not just left empty
    users_read: bool  # users and primary were read
    refused: tuple[str, ...] = ()  # picking lists CUCM refused ("partitions", "ldap"): left empty

    def dn_counts(self) -> Counter[str | None]:
        """How many DNs each partition holds (None: <None>)."""
        return Counter(record.partition for record in self.dns)

    def user_counts(self) -> Counter[str | None]:
        """How many active users each LDAP directory synced (None: local users)."""
        return Counter(user.ldap for user in self.users if user.active)


def _text(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def dn_text(pattern: str | None) -> str:
    """A DN as Cisco PDM keeps it: CUCM's "\\+33..." written "+33..."."""
    pattern = (pattern or "").strip()
    return "+" + pattern[2:] if pattern.startswith("\\+") else pattern


def catalog_from_rows(
    line_rows: Iterable[Mapping[str, str | None]] = (),
    user_rows: Iterable[Mapping[str, str | None]] = (),
    primary_rows: Iterable[Mapping[str, str | None]] = (),
    partition_rows: Iterable[Mapping[str, str | None]] = (),
    ldap_rows: Iterable[Mapping[str, str | None]] = (),
    *,
    lines_read: bool = True,
    users_read: bool = True,
    refused: tuple[str, ...] = (),
) -> Catalog:
    """The catalog from the rows of the queries above (pure)."""
    heads: dict[str, dict[str, str | None]] = {}
    appearances: dict[str, list[Appearance]] = defaultdict(list)
    for r in line_rows:
        dn_id = r.get("dnid")
        if not dn_id:
            continue
        heads.setdefault(dn_id, dict(r))
        if r.get("mapid") and r.get("devicename"):
            owner = Person(r["ownerid"], _text(r.get("ownerfirst")), _text(r.get("ownerlast")),
                           _text(r.get("ownerdisplay")), _text(r.get("ownerdept"))) if r.get("ownerid") else None
            appearances[dn_id].append(Appearance(
                map_id=r["mapid"],
                index=_int(r.get("lineindex")),
                display=_text(r.get("linedisplay")),
                display_ascii=_text(r.get("linedisplayascii")),
                label=_text(r.get("linelabel")),
                label_ascii=_text(r.get("linelabelascii")),
                mask=_text(r.get("e164mask")),
                device=r["devicename"],
                device_description=_text(r.get("devdesc")),
                device_class=_int(r.get("devclass")),
                device_model=_int(r.get("devmodel")),
                owner=owner,
            ))
    dns = []
    for dn_id, head in heads.items():
        dn = dn_text(head.get("dnpattern"))
        if not dn:
            continue
        dns.append(DnRecord(
            id=dn_id,
            dn=dn,
            partition=_text(head.get("partname")),
            alerting=_text(head.get("alerting")),
            alerting_ascii=_text(head.get("alertingascii")),
            description=_text(head.get("dndesc")),
            appearances=tuple(sorted(appearances.get(dn_id, ()), key=Appearance.rank)),
        ))
    dns.sort(key=lambda d: (d.partition or "", d.dn, d.id))
    users = [
        CucmUser(
            userid=r["userid"],
            firstname=_text(r.get("firstname")),
            lastname=_text(r.get("lastname")),
            displayname=_text(r.get("displayname")),
            telephone=_text(r.get("telephone")),
            mobile=_text(r.get("mobile")),
            homephone=_text(r.get("homephone")),
            department=_text(r.get("department")),
            title=_text(r.get("title")),
            mail=_text(r.get("mail")),
            active=(r.get("status") or "").strip() == ACTIVE,
            ldap=_text(r.get("ldapname")),
        )
        for r in user_rows
        if _text(r.get("userid"))
    ]
    users.sort(key=lambda u: u.userid.casefold())
    primary: dict[str, list[str]] = defaultdict(list)
    for r in primary_rows:
        if r.get("userid") and r.get("dnid") and r["dnid"] not in primary[r["userid"].casefold()]:
            primary[r["userid"].casefold()].append(r["dnid"])
    return Catalog(
        dns=tuple(dns),
        users=tuple(users),
        primary={k: tuple(v) for k, v in primary.items()},
        partitions=tuple(sorted({n for r in partition_rows if (n := _text(r.get("name")))}, key=str.casefold)),
        ldap_names=tuple(sorted({n for r in ldap_rows if (n := _text(r.get("name")))}, key=str.casefold)),
        lines_read=lines_read,
        users_read=users_read,
        refused=refused,
    )


async def load_catalog(axl: AxlClient, *, need_lines: bool, need_users: bool) -> Catalog:
    """The picking lists always; the lines and the users only when a generated source
    needs them (each is a few pages of AXL on a large cluster). A picking list CUCM
    refuses is left empty (Catalog.refused); the lines, users and Primary Extensions are
    read together or not at all (an error: the caller keeps its last catalog)."""
    refused = []
    lists = {}
    for name, sql in (("partitions", PARTITIONS_SQL), ("ldap", LDAP_SQL)):
        try:
            lists[name] = await axl.sql_all(sql)
        except soap.CucmFault:
            refused.append(name)
            lists[name] = []
    lines = await axl.sql_all(LINES_SQL) if need_lines else []
    users = await axl.sql_all(USERS_SQL) if need_users else []
    primary = await axl.sql_all(USER_LINES_SQL) if need_users else []
    return catalog_from_rows(lines, users, primary, lists["partitions"], lists["ldap"],
                             lines_read=need_lines, users_read=need_users, refused=tuple(refused))


_MISSING_COLUMN = re.compile(r"Column \(([^)]+)\) not found", re.IGNORECASE)


async def probe(axl: AxlClient) -> list[str]:
    """Each query run once (a single row): what CUCM refuses, and what it would break.
    For "cisco-pdm check"."""
    problems = []
    for name, (sql, feeds) in QUERIES.items():
        try:
            await axl.sql(sql.replace("{paging}", "FIRST 1"))
        except soap.CucmFault as exc:
            column = _MISSING_COLUMN.search(str(exc))
            what = f"column {column.group(1)} not found" if column else str(exc)
            problems.append(f"the {name} query is refused ({what}): {feeds}")
    return problems
