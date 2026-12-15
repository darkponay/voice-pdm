"""The config page (HTTPS, behind Apache), for Cisco PDM's admins only.

    GET  /ui/, /ui                Cisco PDM's own address (web.admin_base_url): to the login page, then
                                  About (in setup mode: to the setup wizard)
    GET  /ui/login, POST          log in with a CUCM admin account
    POST /ui/logout
    GET  /ui/n/                   every line's directory (Find and List)
    GET  /ui/n/<digits>           one line directory: its sources in "Association", its settings, contacts
    POST /ui/n/<digits>/save      the page's "Save": the directory's name
    POST /ui/n/<digits>/delete    delete a directory no line carries any more (after a confirmation page)
    GET  /ui/n/<digits>/src/new, POST   “Add a New Source” (a CSV file)
    GET  /ui/s/                   the additional directories
    GET  /ui/s/new, POST          add an additional directory
    GET  /ui/s/<key>, POST .../save, .../delete, GET/POST .../src/new   as /ui/n/, for an additional directory
    GET  /ui/src/<id>             a source's page (as CUCM's Directory Number Configuration)
    POST /ui/src/<id>/save        its name, and the file that replaces its contacts
    POST /ui/src/<id>/delete      delete it (after a confirmation page)
    POST /ui/src/<id>/refresh     “Read CUCM Again” / “Read Stalwart Again”: its job runs now (once a minute at most)
    GET  /ui/stalwart             “Stalwart Address Books”: the address books shared with Cisco PDM on each server,
                                  the sources that use them, those Cisco PDM does not read (read-only)
    POST /ui/stalwart/refresh     read them again now
    GET  /ui/stalwart/servers     “Stalwart Servers” (System): the servers Cisco PDM reads (Find and List)
    GET  /ui/stalwart/servers/new, POST   add one, with Cisco PDM's account and its app password
    GET  /ui/stalwart/servers/<name>, POST .../save   its page: address, account, app password, interval
    POST /ui/stalwart/servers/<name>/test     “Test Connection”
    POST /ui/stalwart/servers/<name>/delete   delete it with its “Stalwart Address Book” sources (after a question)
    GET  /ui/admins               who may log in (read from CUCM), read-only
    GET  /ui/settings/cucm, /phones, /access, POST .../save   “CUCM Settings”, “Phone Settings”,
                                  “Configuration Site Access” (web/settings.py)
    POST /ui/settings/restart     “Restart Cisco PDM to Apply”
    GET  /ui/line-services, POST  “Directory Sync Jobs” (System): Find and List Jobs, as CUCM's Job Scheduler:
                                  Start Processing, Stop Processing, Activate Selected (web/linejob.py)
    GET  /ui/line-services/job?id=N   a job's own page (a run), “Directory Sync Jobs”: its details and Job Results
    GET  /ui/setup, POST, /ui/setup/...   the setup wizard, opened by a one-time code (web/setup.py);
                                  in setup mode every other page sends there
    GET  /ui/about                “About” (Help menu, header): the page after login, as CUCM's home
    GET  /ui/help/, /ui/help/<topic>   the online help: Contents, and one topic (“This Page”)
                                  (web/onlinehelp.py)
    GET  /ui/go?to=...            the "Navigation" and "Related Links" menus (fixed targets)
    GET  /ui/session              the inactivity box: seconds left before the session ends (not a use of it)
    POST /ui/session/keepalive    the box's “Continue”: the session counts as used now
    GET  /ui/static/cisco-pdm.css
    GET  /ui/static/idle.js       the inactivity box's script, the pages' only one

CUCM's images, <web.admin_base_url>/static/cucm/<file>, are not served here: Apache serves them from
cisco-apps' folder (deploy/apache/cisco-pdm-ssl.conf; web/theme.py lists the ones the pages use). The
host's root page, https://<host>/, is cisco-apps' too: it lists Cisco PDM.

The pages copy the look and the navigation of CUCM's administration pages
(header, menu bar, title bar, toolbar, Status box, Find and List, configuration
fieldsets): the menus open with CSS only. The one script, static/idle.js, is CUCM's
inactivity box (“Your Session is about to expire.”), allowed by its exact address.

Apache maps web.admin_base_url (e.g. https://host/pdm/) to /ui/ and adds
"X-Cisco-Pdm-Https: 1"; requests without it are refused, so these pages are
never served over plain HTTP.

Who may log in is CUCM's decision (cucm/admins.py): the members of the access
control groups in web.admin_groups and the accounts in web.admin_users. Every
admin manages every directory. The login (see login()) sends the password to
CUCM only for an admin, exactly once: by AXL for an application user
(cucm/logins.py), by UDS for an end user. Every request checks the session's
account against the admin list again, so an account removed from the group in
CUCM loses access within a minute, and nobody gets in while the list is too
old to decide.

Every form posts a per-session CSRF token, and the browser's Origin must be
this site (Sec-Fetch-Site, when sent, must say same-origin). Admins' passwords
are never stored or logged. A Stalwart server's app password and CUCM's AXL
password are kept in the database (“Stalwart Servers”, “CUCM Settings”,
the setup wizard), and never shown back on a page (not even in a form refused
for another field), logged or put in a URL.

“Stalwart Address Book” sources hold someone's own contacts: their names and
numbers are never logged (counts only).
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import html
import ipaddress
import json
import logging
import math
import re
import sqlite3
import time
from collections.abc import Awaitable
from datetime import UTC, datetime
from importlib import resources
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import jinja2
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from ciscopdm.config import (
    STALWART_REFRESH_DEFAULT,
    STALWART_REFRESH_MAX,
    STALWART_REFRESH_MIN,
    StalwartConfig,
    StalwartProblem,
    stalwart_config,
)
from ciscopdm.contacts import clean_text
from ciscopdm.cucm import soap
from ciscopdm.cucm.admins import APPLICATION, STALE, Admin
from ciscopdm.cucm.logins import ACCEPTED, NO_ROLE, REFUSED, AxlLogin, LoginError, valid_password
from ciscopdm.cucm.services import (
    SERVICE_NAME_MAX,
    PhoneService,
    PhoneServices,
    Subscription,
    ascii_service_name,
    normalize_uuid,
    service_description,
    service_name_problem,
    service_url,
)
from ciscopdm.cucm.uds import UdsClient, UdsError, UdsNoAccess, valid_userid
from ciscopdm.net import parse_ip
from ciscopdm.numbers import premium_rate
from ciscopdm.phone.index import PageRow, page_rows
from ciscopdm.phone.texts import TEXTS, kind_names
from ciscopdm.plural import plural
from ciscopdm.proxy import client_ip
from ciscopdm.secrets import SecretError
from ciscopdm.sources import generated, manual, naming
from ciscopdm.sources.csvfile import MAX_BYTES, CsvError, parse_csv, skipped_note
from ciscopdm.stalwart.client import check_app_password
from ciscopdm.stalwart.sync import book_ref, book_settings
from ciscopdm.store import (
    MAX_SHARED,
    SHARED_LABEL_MAX,
    SORTS,
    STALWART_KIND,
    ServerChanged,
    SourceChanged,
    SourceRow,
    StalwartServerRow,
    StoreError,
    is_shared,
    shared_label_problem,
)
from ciscopdm.web import fields as setting_fields
from ciscopdm.web import findlist
from ciscopdm.web.cucmcheck import CucmChecks, sent_key
from ciscopdm.web.findlist import text_key
from ciscopdm.web.linejob import JOB_PATH as LINE_JOB_PATH
from ciscopdm.web.linejob import PATH as LINE_SERVICES_PATH
from ciscopdm.web.linejob import TEMPLATES as LINE_SERVICES_TEMPLATES
from ciscopdm.web.linejob import LineServicesPages
from ciscopdm.web.linelist import (
    SEARCH_FIELDS,
    SEARCH_OPS,
    LineRow,
    line_rows,
    matches,
    row_matches,
)
from ciscopdm.web.onlinehelp import HELP_PATH, HelpPages, long_date, topic_for
from ciscopdm.web.sessions import (
    API_USER_FAILURES,
    MIN_REFUSAL_SECONDS,
    QUIET_SECONDS,
    USER_FAILURES,
    LoginThrottle,
    Session,
    SessionStore,
)
from ciscopdm.web.settings import PAGES as SETTINGS_PAGES
from ciscopdm.web.settings import CUCM_PASSWORD, SETTINGS_BODY, SettingsPages
from ciscopdm.web.setup import SETUP_BODY, SETUP_PATH, SetupPages, Wizard
from ciscopdm.web.status import ADD, DELETE, UPDATE, leading, succeeded

if TYPE_CHECKING:
    from ciscopdm.server import State
    from ciscopdm.stalwart.books import SharedBook
    from ciscopdm.stalwart.sync import ServerState

log = logging.getLogger(__name__)

# __Host-: Secure, Path=/ and no Domain, so no other host (or the plain-HTTP side
# of this one) can plant a session cookie in the browser.
COOKIE = "__Host-cisco-pdm"
HTTPS_HEADER = "x-cisco-pdm-https"
SMALL_BODY = 16 * 1024  # forms other than the CSV upload
DIGITS_RE = re.compile(r"^[0-9]{6,15}$")
LABEL_MAX = 32  # the phone shows the label as a title (32 characters at most)
SOURCE_NAME_MAX = 60
MAX_UPLOAD = MAX_BYTES + 64 * 1024  # the CSV file plus the other form fields
PREVIEW = 500
# The pages' texts below: their {placeholders} are filled where they are shown.
SOURCE_KINDS = {  # a source's type, as the pages name it
    "csv": "CSV File", "manual": "Manual Entries", "cucm_lines": "CUCM Lines",
    "cucm_users": "CUCM Users",
    STALWART_KIND: "Stalwart Address Book",  # offered only with a Stalwart server (AdminViews._source_kinds)
}
MAX_FORM_FIELDS = 400  # a “CUCM Lines” form: one field per partition ticked
PREVIEW_ROWS = 100  # entries a “Preview” lists
SORT_NAMES = {"name": "By name", "number": "By number"}  # a directory's “Entry Sorting”
SORT_SAVED = {"name": "Entries are now sorted by name.", "number": "Entries are now sorted by number."}
# A “Manual Entries” text is one form field. Its part may be as large as the whole body
# (MAX_UPLOAD bounds it): a text over manual.MAX_CHARS then gets the page's own refusal.
MANUAL_PART = MAX_UPLOAD
MANUAL_ERRORS = {  # {lines}: manual.MAX_LINES, {chars}: manual.MAX_CHARS
    "empty": "Type at least one entry, one per line: Name;Number.",
    "lines": "The text has more than {lines} lines.",
    "chars": "The text has more than {chars} characters.",
}
MANUAL_PROBLEMS = {
    "fields": "line {line}: “{value}” is not of the form Name;Number or Name;Number;type",
    "name": "line {line}: the name is missing (“{value}”)",
    "number": "line {line}: “{value}” is not a phone number",
    "kind": "line {line}: unknown type “{value}” (mobile, home or work)",
}
MAX_REMOVE = 200  # sources removed by one "Delete Selected"
SHOWN = 3  # phones and users listed per row of the line directories' list, then "…"


def _line_state(row: LineRow) -> str:
    """A line directory's “State”, as its list shows it (and sorts it)."""
    return "In Service" if row.lines else "No Line" if row.orphan else "To Check"


# Each Find and List's columns, as their headers sort them (web/findlist.py): a sort key per column.
LINE_SORTS = {
    "number": lambda r: r.number,
    "label": lambda r: text_key(r.label),
    "lines": lambda r: text_key(r.lines[0][0] if r.lines else ""),
    "phones": lambda r: text_key(r.phones[0].name if r.phones else ""),
    "users": lambda r: text_key(r.users[0] if r.users else ""),
    "sources": lambda r: r.sources,
    "contacts": lambda r: r.contacts,
    "state": lambda r: text_key(_line_state(r)),
}
SHARED_FIELDS = {"label": "Display Name"}  # the additional directories' search field
SHARED_SORTS = {
    "label": lambda r: text_key(r["label"]),
    "key": lambda r: r["key"],
    "sources": lambda r: r["sources"],
    "contacts": lambda r: r["contacts"],
    "cucm": lambda r: text_key(r["cucm"]),
}
SERVER_SORTS = {
    "name": lambda r: r["name"],
    "url": lambda r: text_key(r["url"]),
    "user": lambda r: text_key(r["user"]),
    "every": lambda r: r["every"],
    # Read, then never read, then in error, then paused (the most recent read first in each).
    "state": lambda r: (2 if r["read"]["paused"] else 1 if r["read"]["error"] else 0 if r["read"]["read_at"] else 0.5,
                        r["read"]["read_at"] or ""),
    "books": lambda r: -1 if r["read"]["books"] is None else r["read"]["books"],
    "sources": lambda r: r["sources"],
}
# “Administrators”: its search fields and its columns' sorts.
ADMIN_FIELDS = {"userid": "User ID", "name": "Name", "group": "Administrator Through"}
ADMIN_SORTS = {
    "userid": lambda a: a.key,
    "name": lambda a: text_key("" if a.kind == APPLICATION else a.display_name),
    "kind": lambda a: text_key("Application User" if a.kind == APPLICATION else "End User"),
    "groups": lambda a: text_key(", ".join(_admin_values(a, "group"))),
    "check": lambda a: a.check,
}


def _admin_values(admin: Admin, field: str) -> list[str]:
    """What “Administrators”' search looks at in a row, for a search field (ADMIN_FIELDS)."""
    if field == "name":
        return ["" if admin.kind == APPLICATION else admin.display_name]
    if field == "group":
        return [*admin.groups, *(["web.admin_users"] if admin.named else [])]
    return [admin.userid]
REFRESH_WAIT_SECONDS = 20  # “Refresh” waits this long for CUCM (Apache's proxy gives up at 30)
SERVICE_NAME_ERRORS = {  # {max}: SERVICE_NAME_MAX
    "empty": "Give the CUCM service a name.",
    "long": "The CUCM service's name has {max} characters at most.",
    "quote": 'The CUCM service\'s name cannot contain a straight double quote (").',
}
CUCM_BUSY = "CUCM is not answering yet: the operation goes on; refresh the page in a moment to see its result."
CUCM_CHANGED = ("This service changed in CUCM since the page was shown (name or state): nothing was written. "
                "Check below, then try again.")
SERVICE_GONE = "This CUCM service no longer opens this directory (or no longer exists): nothing was written."
DIRECTORY_GONE = "This additional directory was deleted meanwhile: nothing was written to CUCM."
# What CUCM does when it deletes a service: it deletes the subscriptions with it and restarts the
# phones subscribed to it at once (seen on SCCP phones; no Apply Config needed).
SUBSCRIBED_RESTART = "CUCM restarts the phones that were subscribed to it, which then no longer list it."
# What a failed write to CUCM did not do (AdminViews._write_failed), by operation; and, without a
# clear answer from CUCM, what to check.
NOT_DONE = {
    "publish": "Nothing was published.",
    "update": "Nothing was updated.",
    "remove": "Nothing was deleted.",
    "remove_service": "Its service was not deleted.",
}
MAYBE_DONE = {
    "publish": "No clear answer from CUCM ({error}): check below whether the service was published.",
    "update": "No clear answer from CUCM ({error}): check below whether the service was updated.",
    "remove": "No clear answer from CUCM ({error}): check below whether the service was deleted.",
    "remove_service": "No clear answer from CUCM ({error}): check below whether the directory's service was "
                      "deleted.",
}

# Said by many forms.
# After an action, the Status box opens with CUCM's own line, "Add successful", "Update successful"
# (web/status.py): these texts are the lines that follow it.
NOTHING_CHANGED = "Nothing changed."  # after "Update successful", as CUCM's Save says it anyway
NOTHING_SAVED = "Nothing was saved."
SOURCE_GONE = "This source was deleted meanwhile: nothing was saved."
PHONES_SOON = "The phones are updated within a few seconds."  # after a source got its entries
ANOTHER_ADMIN = "another admin"  # who saved something meanwhile, when the store does not say

SHARED_LABEL_ERRORS = {  # {max}: SHARED_LABEL_MAX
    "empty": "Give the additional directory a name: it is what the phones show.",
    "long": "The name must not be longer than {max} characters.",
    "taken": "Another additional directory already has this name.",
}
CHANGES_LOGGED = 20  # numbers listed in the log when an import changes an additional directory

# “Stalwart Address Book”: an address book its owner shares with Cisco PDM, read-only, in Stalwart.
BOOK_GONE = "This address book is no longer shared with Cisco PDM (or no longer read-only): nothing was saved."
SEE_BOOKS = "See “Stalwart Address Books”."  # after BOOK_GONE, on a source's form
BOOK_LATER = ("Source saved, but Stalwart could not be read now ({reason}): it will be filled at the next "
              "reading of Stalwart.")
BOOK_BUSY = ("Stalwart is not answering yet: the reading of the address book goes on; refresh the page in a "
             "moment.")
BOOKS_BUSY = ("Stalwart is not answering yet: the reading of the shared address books goes on; refresh the page "
              "in a moment.")
STALWART_PAUSED = ("Stalwart “{name}” refuses Cisco PDM's connection ({user}): its app password was refused. "
                   "Cisco PDM tries again at most once an hour, and the sources keep their entries. Save a new app "
                   "password on the server's page (System > Stalwart Servers): that lifts this pause.")
SERVER_UNCONFIGURED = ("The Stalwart server “{name}” of this source no longer exists in Cisco PDM (System > "
                       "Stalwart Servers): nothing was read again.")
NO_STALWART = "No Stalwart server: add one in System > Stalwart Servers."

# “Stalwart Servers” (System): the Stalwart servers Cisco PDM reads, each with Cisco PDM's own
# account there and its app password. The password is kept in the database as it is (made 0600):
# never shown back on a page, not even in a form refused for another field, never logged.
SERVERS_PATH = "/stalwart/servers"
# Its Find and List's search fields.
SERVER_FIELDS = {"name": "Name", "url": "Address", "user": "Cisco PDM Account"}
SERVER_RESERVED = frozenset({"new"})  # /ui/stalwart/servers/new is “Add New”
SERVER_NAME_MAX = 32
SERVER_URL_MAX = 255
SERVER_USER_MAX = 320
MINUTES_RE = re.compile(r"^[0-9]{1,6}$")  # “Refresh Interval (minutes)”, in minutes
SERVER_ERRORS = {  # config.StalwartProblem.field (and the app password's), as the page says it
    "name": "The name must have 1 to 32 characters among a-z, 0-9 and “-”, starting with a letter or a digit (for "
            "example “mail” or “stalwart-2”).",
    "name_taken": "Another Stalwart server already has this name.",
    "name_reserved": "The name “{name}” is reserved: choose another one.",
    "url": "The address must be https://server or https://server:port, without a path or a user name: Cisco PDM "
           "sends its app password there.",
    "user": "The account must be Cisco PDM's own on this server (for example cisco-pdm@example.net), without a "
            "space, “:” or “%”.",
    "user_taken": "The Stalwart server “{other}” already connects with this account: an account serves only one "
                  "server (Stalwart counts refused connections per account).",
    # {min} and {max}: STALWART_REFRESH_MIN and STALWART_REFRESH_MAX, in minutes
    "refresh": "The reading interval must be {min} to {max} minutes.",
    "password_missing": "Type the app password of Cisco PDM's account on this server.",
    "password": "This is not a Stalwart app password: “app_” followed by 36 characters (lower-case letters and "
                "digits). Create one in Stalwart with Cisco PDM's account: Account > Credentials > App Passwords.",
}
PASSWORD_NOT_KEPT = "The app password typed was not kept (it is never shown again): type it again."
SERVER_GONE = "This Stalwart server was deleted meanwhile: nothing was saved."
SERVER_TAKEN = ("Another Stalwart server has this name or connects with this account (saved meanwhile): nothing "
                "was saved.")
NO_CONNECTION = "Cisco PDM cannot connect to Stalwart from here: the connection was not tested."
TEST_BUSY = ("Stalwart is not answering yet: the connection test goes on; refresh the page in a moment to see its "
             "result.")
NOT_APPLIED = ("The service has not taken this change into account yet (a reading of Stalwart is in progress): it "
               "does so within a few seconds.")

# Login messages. A wrong password, an account that is not an admin and a missing
# role get the same answer, so the page does not tell who is an admin.
LOGIN_EMPTY = "Enter your username and your password."
LOGIN_REFUSED = "Wrong username or password, or account not authorized."
LOGIN_BUSY = "A check is already in progress. Try again in a few seconds."
LOGIN_CHECK_DOWN = "The password check by CUCM is unavailable. Try again later."
LOGIN_LIST_DOWN = ("The list of administrators could not be read from CUCM: no login possible for now. Try again "
                   "later.")
SESSION_ENDED = ("Your account is no longer a member of a Cisco PDM administration group in CUCM: the session is "
                 "closed.")
RIGHTS_UNKNOWN = ("The rights cannot be checked: the list of administrators could not be read from CUCM for 15 "
                  "minutes. Try again later.")
SESSION_EXPIRED = "Your session has expired. Please log in again."

# The inactivity box (CUCM's “Your Session is about to expire.”): opened WARNING_SECONDS before
# the session ends by static/idle.js, the only script of the pages, served from this address
# under web.admin_base_url (the CSP names it exactly). “Continue” posts to SESSION_PATH +
# "/keepalive" with the session's CSRF token in CSRF_HEADER.
WARNING_SECONDS = 5 * 60
IDLE_SCRIPT = "/static/idle.js"
SESSION_PATH = "/session"
CSRF_HEADER = "x-csrf-token"

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self' data:; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def csp_path(path: str) -> str:
    """A path as a CSP source expression may hold it (no trailing "/"): percent-encoded where
    it is not a plain URL path character, ";" and "," (which end a directive) included.
    Browsers compare CSP paths percent-decoded."""
    return quote(path.rstrip("/"), safe="/-._~!$&()*+=:@%")


def public_origin(url: str) -> str:
    """The Origin browsers send for pages under this https:// URL: lower-case
    host, no default port ("https://Host.example.net:443/x" -> "https://host.example.net")."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" + (f":{parts.port}" if parts.port not in (None, 443) else "")


ID_RE = re.compile(r"^[0-9]{1,18}$")  # a source id from a form (str.isdigit() also accepts "²")


def _source_id(raw: object) -> int | None:
    text = str(raw or "")
    return int(text) if ID_RE.match(text) else None


def _directory_key(key: str) -> bool:
    """A directory key from a form: "+" and digits (a line's number), or an additional directory's key."""
    if key.startswith("+"):
        return bool(DIGITS_RE.fullmatch(key[1:]))
    return is_shared(key)


def _kind_of(key: str, label: str | None = None) -> dict[str, object]:
    """What the pages say of a directory's kind: `shared`, the targets of their
    “Related Links” (its own page, its list: see AdminViews.go) and its name as
    “Directory:” shows it."""
    shared = is_shared(key)
    label = label or ""
    if shared:
        name = f"{label} ({key})"
    else:
        name = f"{key} ({label})" if label else key
    return {
        "shared": shared,
        "dir_target": "s" + key if shared else "n" + key[1:],
        "list_target": "shared" if shared else "lines",
        "directory_label": label,
        "directory_name": name,
    }


def _book_text(book: SharedBook) -> str:
    """A shared book as a list shows it: its owner, its name and its server."""
    owner = f"{book.owner_name} ({book.owner})" if book.owner_name else book.owner
    return "{owner}: “{book}” on {server}".format(owner=owner, book=book.name, server=book.server)


def _quoted(name: str) -> str:
    """A name quoted as the pages quote it: “Clients”."""
    return "“{name}”".format(name=name)


def _source_added(name: str, count: int) -> str:
    """The Status box's line for a source just added, with its entries."""
    text = plural("Source “{name}” added: {n} entry.", "Source “{name}” added: {n} entries.", count)
    return f"{text.format(name=name, n=count)} {PHONES_SOON}"


def _source_saved(name: str, count: int) -> str:
    """The Status box's line for a source just saved, with its entries."""
    text = plural("Source “{name}” saved: {n} entry.", "Source “{name}” saved: {n} entries.", count)
    return f"{text.format(name=name, n=count)} {PHONES_SOON}"


def _epoch_iso(moment: float | None) -> str | None:
    """A time.time() value as the pages' `when` filter takes it (ISO, UTC)."""
    return None if moment is None else datetime.fromtimestamp(moment, UTC).isoformat()


def _minutes(seconds: int) -> int:
    """A Stalwart server's reading interval as the pages give it: in minutes."""
    return max(1, round(seconds / 60))


def _server_values(form, name: str | None = None) -> dict[str, str]:
    """A Stalwart server's form as posted, to check and to show again: never its app
    password (_typed_password). `name`: the server's own, fixed once it was added."""
    return {
        "name": clean_text(str(form.get("name") or "")) if name is None else name,
        "url": clean_text(str(form.get("url") or "")),
        "user": clean_text(str(form.get("user") or "")),
        "minutes": clean_text(str(form.get("minutes") or "")),
    }


def _values_of(cfg: StalwartConfig | None) -> dict[str, str]:
    """A server's form as its page shows it (None: “Add New”)."""
    if cfg is None:
        return {"name": "", "url": "", "user": "", "minutes": str(_minutes(STALWART_REFRESH_DEFAULT))}
    return {"name": cfg.name, "url": cfg.url, "user": cfg.user, "minutes": str(_minutes(cfg.refresh_seconds))}


def _typed_password(form) -> str:
    """The app password typed on a server's page ("": none). The white space around it is
    dropped (an app password has none: a copy and paste may add some). Never log it, show
    it or put it back in a page."""
    return str(form.get("password") or "").strip()


def _server_problem(problem: StalwartProblem, values: dict[str, str], others: list[StalwartConfig]) -> str:
    """What config.stalwart_config refused, as the page says it next to the field."""
    if problem.field == "name" and any(o.name == values["name"] for o in others):
        return SERVER_ERRORS["name_taken"]
    if problem.field == "user":
        taken = next((o for o in others if o.user.casefold() == values["user"].casefold()), None)
        if taken is not None:
            return SERVER_ERRORS["user_taken"].format(other=taken.name)
    if problem.field == "refresh":
        return SERVER_ERRORS["refresh"].format(min=STALWART_REFRESH_MIN // 60, max=STALWART_REFRESH_MAX // 60)
    if problem.field in SERVER_ERRORS:
        return SERVER_ERRORS[problem.field]
    return "Setting refused: {problem}.".format(problem=problem)


GENERATED = ("cucm_lines", "cucm_users")  # the kinds with a definition form (store.GENERATED_KINDS)
GENERATED_DEFAULTS = {
    "cucm_lines": {
        "partitions": [], "unassigned": False, "dial": "dn",
        "names": "\n".join(naming.DEFAULT_RULES["cucm_lines"]), "fixes": "",
    },
    "cucm_users": {
        "ldap": [], "all_ldap": False, "local": False, "numbers": ["telephone"], "partitions": [], "dial": "dn",
        "names": "\n".join(naming.DEFAULT_RULES["cucm_users"]), "fixes": "",
    },
}


def _gen_values(kind: str, form) -> dict:
    """A generated source's form as posted ("" is the <None> partition). “CUCM Users” reuses
    “partition” and “dial” for its users' lines."""
    values = {
        "partitions": [str(p) for p in form.getlist("partition")],
        "dial": str(form.get("dial") or "dn"),
        "names": str(form.get("names") or "").replace("\r\n", "\n"),
        "fixes": str(form.get("fixes") or "").replace("\r\n", "\n"),
    }
    if kind == "cucm_lines":
        values["unassigned"] = form.get("unassigned") == "1"
    else:
        values.update(ldap=[str(n) for n in form.getlist("ldap")], all_ldap=form.get("all_ldap") == "1",
                      local=form.get("local") == "1", numbers=[str(n) for n in form.getlist("number")])
    return values


def _gen_values_of(kind: str, settings: dict) -> dict:
    """A stored definition as the form shows it."""
    def strings(key: str) -> list:
        value = settings.get(key)
        return value if isinstance(value, list) else []

    names = settings.get("names") if isinstance(settings.get("names"), list) else list(naming.DEFAULT_RULES[kind])
    values = {
        "partitions": ["" if p is None else str(p) for p in strings("partitions" if kind == "cucm_lines" else
                                                                     "line_partitions")],
        "dial": str(settings.get("dial" if kind == "cucm_lines" else "line_dial") or "dn"),
        "names": "\n".join(str(n) for n in names),
        "fixes": str(settings.get("fixes") or ""),
    }
    if kind == "cucm_lines":
        values["unassigned"] = bool(settings.get("unassigned"))
    else:
        all_ldap = settings.get("ldap") == generated.ALL_LDAP
        values.update(ldap=[] if all_ldap else [str(n) for n in strings("ldap")], all_ldap=all_ldap,
                      local=bool(settings.get("local")), numbers=[str(n) for n in strings("numbers")])
    return values


class AdminViews(SetupPages, SettingsPages, LineServicesPages, CucmChecks, HelpPages):
    def __init__(
        self,
        state: State,
        uds: UdsClient | None,
        axl_login: AxlLogin | None = None,
        *,
        sessions: SessionStore | None = None,
        throttle: LoginThrottle | None = None,
        sleep=asyncio.sleep,
    ) -> None:
        self.state = state
        self.uds = uds  # checks end users' passwords; None in setup mode (nobody can log in yet)
        self.axl_login = axl_login  # checks application users' passwords; None: they cannot log in
        self.sessions = sessions or SessionStore()
        self.throttle = throttle or LoginThrottle()  # also counts the live tests of Cisco PDM's CUCM account
        # The setup wizard (web/setup.py): its own sessions (never an admin's), one wizard at a
        # time, and its own limit of wrong setup codes per client address.
        self.setup_sessions = SessionStore()
        self.setup_throttle = LoginThrottle()
        self._wizard: Wizard | None = None
        # The AXL password as this process started with it: one saved since is not applied yet.
        self._password_at_start = state.store.secret_info(CUCM_PASSWORD)
        # The failures CUCM saw before a restart still count (step 14).
        streaks = state.store.login_failures(time.time() - QUIET_SECONDS)
        restored = self.throttle.load(streaks, time.time())
        # The API account's stored streak is of passwords CUCM saw: it also counts for the live
        # CUCM tests (web/cucmcheck.py), whose count ignores names only typed on this page.
        api = state.cfg.cucm.api_user.casefold()
        self.throttle.load([(sent_key(u), c, t) for u, c, t in streaks if api and u == api], time.time())
        if restored:
            log.info("login throttle: %d admin account(s) still have recent failed logins", restored)
        self._sleep = sleep  # for the padding of refusals (tests replace it)
        self.base = state.cfg.web.admin_base_url
        self.origin = public_origin(self.base)
        # The "Navigation" menu's other application, as on CUCM's own pages. Browsers
        # apply form-action to the redirect of the menu's "Go" form too: CUCM's origin
        # (and only it) is added there, or the redirect would be blocked.
        publisher = state.cfg.cucm.publisher  # "" in setup mode: no CUCM to go to yet
        cucm_origin = f"https://{soap.url_host(publisher)}:8443" if publisher else ""
        self.ccmadmin_url = f"{cucm_origin}/ccmadmin/" if publisher else ""
        csp = SECURITY_HEADERS["Content-Security-Policy"].replace(
            "form-action 'self'", f"form-action 'self' {cucm_origin}".rstrip()
        )
        # The inactivity box's script and the two addresses it calls, each by its exact URL (not
        # 'self': the same HTTPS origin may serve other sites). No inline script, no eval.
        here = self.origin + csp_path(urlsplit(self.base).path)
        csp += (f"; script-src {here}{IDLE_SCRIPT}; "
                f"connect-src {here}{SESSION_PATH} {here}{SESSION_PATH}/keepalive")
        self._headers = {**SECURITY_HEADERS, "Content-Security-Policy": csp}
        zone = state.cfg.web.timezone
        self._tz = ZoneInfo(zone) if zone else None  # None: the server's time zone
        self._logging_in: set[str] = set()  # user IDs with a login check in progress
        self._cucm_tasks: set[asyncio.Task] = set()  # CUCM operations that outlived their page (see _bounded)
        self._env = jinja2.Environment(
            loader=jinja2.PackageLoader("ciscopdm.web", "templates"),
            autoescape=True,
            undefined=jinja2.StrictUndefined,
        )
        self._env.tests["shared"] = is_shared
        self._env.filters["when"] = self._when
        self._env.filters["long_when"] = self._long_when
        self._env.globals["plural"] = plural  # {{ n }} {{ plural("entry", "entries", n) }}
        self._env.tests["application"] = lambda kind: kind == APPLICATION
        # A setting's value as its form field shows it (the settings pages and the setup wizard).
        self._env.globals["as_text"] = lambda key, value: setting_fields.as_text(setting_fields.FIELDS[key], value)
        self._css = resources.files("ciscopdm.web").joinpath("static/cisco-pdm.css").read_bytes()
        # In the stylesheet's URL: browsers keep it an hour, a new version must not wait for that.
        self._css_version = hashlib.sha256(self._css).hexdigest()[:12]
        self._idle_js = resources.files("ciscopdm.web").joinpath("static/idle.js").read_bytes()
        self._idle_js_version = hashlib.sha256(self._idle_js).hexdigest()[:12]

    def routes(self) -> list[Route]:
        pages = [
            Route("/ui", self.redirect_login),
            Route("/ui/", self.redirect_login),
            Route("/ui/login", self.login, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route("/ui/logout", self.logout, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/n", self.redirect_lines),
            Route("/ui/n/", self.line_directories),
            Route("/ui/n/{digits}", self.directory),
            Route("/ui/n/{digits}/save", self.save, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/n/{digits}/delete", self.delete_directory, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/n/{digits}/src/new", self.source_new, methods=["GET", "POST"], max_body_size=MAX_UPLOAD),
            Route("/ui/s", self.redirect_shared),
            Route("/ui/s/", self.shared_home),
            Route("/ui/s/new", self.shared_new, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route("/ui/s/{sid}", self.directory),
            Route("/ui/s/{sid}/save", self.save, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/s/{sid}/delete", self.delete_directory, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/s/{sid}/cucm/refresh", self.cucm_refresh, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/s/{sid}/cucm/publish", self.cucm_publish, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/s/{sid}/cucm/update", self.cucm_update, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/s/{sid}/cucm/remove", self.cucm_remove, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/s/{sid}/src/new", self.source_new, methods=["GET", "POST"], max_body_size=MAX_UPLOAD),
            Route("/ui/stalwart", self.stalwart_books),
            Route("/ui/stalwart/refresh", self.stalwart_refresh, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/stalwart/servers", self.stalwart_servers),
            Route("/ui/stalwart/servers/", self.redirect_servers),
            # Before /{name}: "new" is never a server's name (SERVER_RESERVED).
            Route("/ui/stalwart/servers/new", self.stalwart_server_new, methods=["GET", "POST"],
                  max_body_size=SMALL_BODY),
            Route("/ui/stalwart/servers/{name}", self.stalwart_server_page),
            Route("/ui/stalwart/servers/{name}/save", self.stalwart_server_save, methods=["POST"],
                  max_body_size=SMALL_BODY),
            Route("/ui/stalwart/servers/{name}/test", self.stalwart_server_test, methods=["POST"],
                  max_body_size=SMALL_BODY),
            Route("/ui/stalwart/servers/{name}/delete", self.stalwart_server_delete, methods=["POST"],
                  max_body_size=SMALL_BODY),
            Route("/ui/src/{source_id}", self.source_page),
            Route("/ui/src/{source_id}/save", self.source_save, methods=["POST"], max_body_size=MAX_UPLOAD),
            Route("/ui/src/{source_id}/delete", self.source_delete, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/src/{source_id}/move", self.source_move, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/src/{source_id}/refresh", self.source_refresh, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/admins", self.admins),
            *(route for page in SETTINGS_PAGES.values() for route in (
                Route(f"/ui{page.path}", self.settings_view),
                Route(f"/ui{page.path}/save", self.settings_save, methods=["POST"], max_body_size=SETTINGS_BODY),
            )),
            Route("/ui/settings/restart", self.settings_restart, methods=["POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{LINE_SERVICES_PATH}", self.line_services_page, methods=["GET", "POST"],
                  max_body_size=SMALL_BODY),
            Route(f"/ui{LINE_JOB_PATH}", self.line_job_page),
            Route("/ui/go", self.go),
            Route("/ui/about", self.about),
            Route(f"/ui{HELP_PATH}", self.redirect_help),
            Route(f"/ui{HELP_PATH}/", self.help_contents),
            Route(f"/ui{HELP_PATH}/{{topic}}", self.help_topic),
            Route(f"/ui{SESSION_PATH}", self.session_left),
            Route(f"/ui{SESSION_PATH}/keepalive", self.session_keepalive, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/static/cisco-pdm.css", self.css),
            Route(f"/ui{IDLE_SCRIPT}", self.idle_script),
        ]
        setup = [
            Route(f"/ui{SETUP_PATH}", self.setup_code, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{SETUP_PATH}/cucm", self.setup_cucm, methods=["GET", "POST"], max_body_size=SETUP_BODY),
            Route(f"/ui{SETUP_PATH}/admins", self.setup_admins, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{SETUP_PATH}/phones", self.setup_phones, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{SETUP_PATH}/finish", self.setup_finish, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{SETUP_PATH}/quit", self.setup_quit, methods=["POST"], max_body_size=SMALL_BODY),
        ]
        if not self.state.setup_mode:
            return [*pages, *setup]
        # Setup mode: nobody can log in yet. Every page but the wizard (and the stylesheet and
        # the script) sends to it, the login page too.
        kept = ("/ui/static/",)
        return [*setup, *(
            route if route.path.startswith(kept) else
            Route(route.path, self.to_setup, methods=["GET", "POST"])
            for route in pages
        )]

    async def to_setup(self, request: Request) -> Response:
        """Setup mode: every config page sends to the setup wizard."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        return self._redirect(SETUP_PATH)

    # ----- request checks -----------------------------------------------

    def _https(self, request: Request) -> bool:
        """True if Apache's HTTPS site sent the request. Only Apache (and the
        cisco-pdm group) can reach the Unix socket; over TCP, only trusted proxies."""
        if request.headers.get(HTTPS_HEADER) != "1":
            return False
        if self.state.cfg.web.listen_socket:
            return True
        peer = parse_ip(request.client.host) if request.client else None
        return peer is not None and peer in self.state.cfg.web.trusted_proxies

    def _address(self, request: Request) -> str:
        """The client's address ("?" when unknown), as the About page shows a login's."""
        peer = request.client.host if request.client else ""
        forwarded = ", ".join(request.headers.getlist("x-forwarded-for")) or None
        cfg = self.state.cfg.web
        ip = client_ip(peer, forwarded, cfg.trusted_proxies, via_socket=bool(cfg.listen_socket))
        parsed = parse_ip(ip) if ip else None
        return "?" if parsed is None else str(parsed)

    def _ip(self, request: Request) -> str:
        """The client address for logs and login limits. IPv6 clients count per
        /64 network: one machine can pick any address in its /64."""
        parsed = parse_ip(self._address(request))
        if parsed is None:
            return "?"
        if parsed.version == 6:
            return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
        return str(parsed)

    def _same_origin(self, request: Request) -> bool:
        """Browsers send Origin with every form post; a missing or "null" Origin is refused."""
        site = request.headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return False
        return request.headers.get("origin") == self.origin

    def _session(self, request: Request) -> Session | None:
        return self.sessions.get(request.cookies.get(COOKIE))

    def _url(self, path: str) -> str:
        return self.base + path

    def _when(self, iso: str | None) -> str:
        """A stored time (ISO, UTC) as users read it: "2026-11-19 17:30 CET" in web.timezone."""
        local = self._local(iso)
        if local is None:
            return str(iso or "")
        return f"{local[0]:%Y-%m-%d %H:%M} {local[1]}"

    def _long_when(self, iso: str | None) -> str:
        """A stored time as CUCM's home page writes “last logged in … on”: "Tuesday, November
        24, 2026 2:10 AM CET" (long_date), in web.timezone."""
        local = self._local(iso)
        if local is None:
            return str(iso or "")
        return long_date(*local)

    def _local(self, iso: str | None) -> tuple[datetime, str] | None:
        """A stored time (ISO, UTC) in web.timezone, with the zone's short name (else its offset)."""
        if not iso:
            return None
        try:
            moment = datetime.fromisoformat(str(iso))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        try:
            local = moment.astimezone(self._tz)
        except (OverflowError, ValueError, OSError):  # e.g. a certificate "valid until 9999-12-31", east of UTC
            return None
        zone = local.strftime("%Z")
        if not zone or " " in zone or len(zone) > 6:  # e.g. Windows' "Paris, Madrid": the offset instead
            offset = local.strftime("%z")
            zone = f"UTC{offset[:3]}:{offset[3:]}"
        return local, zone

    def _redirect(self, path: str) -> Response:
        return RedirectResponse(self._url(path), status_code=303, headers=self._headers)

    def _cucm_notice(self) -> str | None:
        """While CUCM refuses Cisco PDM's own password: what is happening, and until when."""
        retry_at = self.state.cucm_retry_at()
        if retry_at is None:
            return None
        when = datetime.fromtimestamp(retry_at, self._tz or UTC).astimezone(self._tz).strftime("%H:%M")
        return (
            "CUCM refuses the password of Cisco PDM's account {user} (locked?): Cisco PDM no longer reads CUCM and will "
            "try again at {time}. If it changed in CUCM: save the new one in System > CUCM Settings, then restart "
            "Cisco PDM (if nobody can log in any more: sudo -u cisco-pdm cisco-pdm setup-code)."
        ).format(user=self.state.cfg.cucm.api_user, time=when)

    def _line_notice(self) -> str | None:
        """While the directory sync job's brake holds (3.18): it stopped itself, when and why. The
        reason names devices, numbers and services by their 8-character uuid only. An admin's own
        Stop, or one from the command line, shows nothing."""
        found = self.state.line_brake()
        if found is None:
            return None
        at, reason = found
        when = ""
        if at is not None:
            when = " at " + datetime.fromtimestamp(at, self._tz or UTC).astimezone(self._tz).strftime("%H:%M")
        return (f"Directory sync stopped by Cisco PDM{when}: {reason.rstrip('.')}. See System > Directory Sync Jobs "
                "(Find and List Jobs), then Start Processing.")

    def _render(self, template: str, session: Session | None, status: int = 200, **context) -> Response:
        flash = []
        form_token = ""
        left = None
        if session is not None:
            flash, session.flash = session.flash, []
            at = leading(flash)
            # System > Directory Sync Jobs' two pages say it in their own Status box.
            line_notice = self._line_notice() if template not in LINE_SERVICES_TEMPLATES else None
            for notice in (self._cucm_notice(), line_notice):
                if notice:
                    flash.insert(at, ("warning", notice))
                    at += 1
            form_token = session.new_form()
            left = self._seconds_left(self.sessions.peek(session.id))
        # “Help > This Page”: the page's help topic (web/onlinehelp.py), unless it gives its own.
        context.setdefault("help_topic", topic_for(template, context))
        html = self._env.get_template(template).render(
            base=self.base,
            css=f"{self.base}/static/cisco-pdm.css?v={self._css_version}",
            session=session,
            flash=flash,
            form_token=form_token,
            stalwart_menu=self._any_server(),  # “Stalwart Address Books” in the menu bar
            # The inactivity box (base.html, pages with a session): its script, and the seconds
            # left as the server counts them now (None: the session ended meanwhile).
            idle_js=f"{self.base}{IDLE_SCRIPT}?v={self._idle_js_version}",
            session_left=left,
            warning_seconds=WARNING_SECONDS,
            **context,
        )
        return HTMLResponse(html, status_code=status, headers=self._headers)

    def _refuse(self, status: int, text: str) -> Response:
        return PlainTextResponse(text, status_code=status, headers=self._headers)

    async def _guard(
        self, request: Request, *, post: bool, check_admin: bool = True
    ) -> tuple[Session | None, Response | None]:
        """Common checks. Returns the session, or the response to send instead.
        check_admin=False only for logging out, which must work whatever CUCM says."""
        if not self._https(request):
            return None, self._refuse(403, "HTTPS only.")
        if self.state.setup_mode:  # nobody can log in yet (routes() already sends there)
            return None, self._redirect(SETUP_PATH)
        session = self._session(request)
        if session is None:
            return None, self._login_again(request)
        if post and not self._same_origin(request):
            log.warning("refused a form from another site for %s (Origin %r)", session.userid, request.headers.get("origin"))
            return None, self._refuse(403, "Form refused (wrong origin).")
        if not check_admin:
            return session, None
        # Still an admin? Read from memory (the admin list), so on every click.
        admin = self.state.admin(session.userid, session.kind)
        if admin is STALE:
            notice = self._cucm_notice()
            return None, self._refuse(503, RIGHTS_UNKNOWN + (f"\n\n{notice}" if notice else ""))
        if admin is None:
            self.sessions.end(session.id)
            log.warning("session of %s ended: no longer an admin in CUCM", session.userid)
            response = self._redirect("/login?ended=1")
            response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
            return None, response
        return session, None

    def _login_again(self, request: Request) -> Response:
        """To the login page, for a request without a session. With the cookie of a session that
        ended (inactivity, its age, a restart), the login page says so ("expired=1", CUCM's
        message) and the dead cookie is deleted."""
        if not request.cookies.get(COOKIE):
            return self._redirect("/login")
        response = self._redirect("/login?expired=1")
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response

    def _line_numbers(self) -> set[str]:
        """Every +E.164 number of a line CUCM has, on a phone now, hidden by an
        Extension Mobility login or on a device profile (empty while CUCM is being read)."""
        inventory = self.state.inventory
        return set() if inventory is None else inventory.configured_numbers()

    async def _key(self, session: Session, request: Request) -> str | None:
        """The directory a /ui/n/<digits> or /ui/s/<key> address names: any line's
        number, any line directory already in the database, any additional directory."""
        params = request.path_params
        labels = await asyncio.to_thread(self.state.store.labels)
        if "digits" in params:
            digits = params["digits"]
            if not DIGITS_RE.match(digits):
                return None
            number = "+" + digits
            return number if number in labels or number in self._line_numbers() else None
        key = params.get("sid", "")
        return key if is_shared(key) and key in labels else None

    @staticmethod
    def _path(key: str) -> str:
        """The page of a directory: /n/<digits> for a number, /s/<key> for an additional one."""
        if is_shared(key):
            return f"/s/{key}"
        return f"/n/{key[1:]}"

    @staticmethod
    def _back(key: str) -> str:
        """Where a form about something deleted meanwhile leads: a line's directory page
        (a line's number always has one), else the additional directories' list (the additional
        directory may be gone too)."""
        if is_shared(key):
            return "/s/"
        return f"/n/{key[1:]}"

    async def _not_found(self, session: Session, request: Request) -> Response:
        """404, leading back to the list it came from (line or additional directories)."""
        path = request.url.path
        if "source_id" in request.path_params:
            return self._render(
                "notfound.html", session, 404, title="Source Configuration", list_target="lines",
                missing="This source does not exist (or no longer exists).", help_topic="sources",
            )
        if "sid" in request.path_params or path == "/ui/s" or path.startswith("/ui/s/"):
            title, target = "Additional Directory Configuration", "shared"
        else:
            title, target = "Directory Configuration", "lines"
        return self._render(
            "notfound.html", session, 404, title=title, list_target=target,
            missing="This directory does not exist (or no longer exists).",
        )

    # ----- pages ----------------------------------------------------------

    async def css(self, request: Request) -> Response:
        return Response(self._css, media_type="text/css", headers={"Cache-Control": "max-age=3600"})

    async def idle_script(self, request: Request) -> Response:
        """static/idle.js, the inactivity box's script: the pages' only script, which the CSP
        allows by this exact address (its ?v= query does not count there)."""
        return Response(
            self._idle_js,
            media_type="text/javascript",
            headers={"Cache-Control": "max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    # ----- the inactivity box (static/idle.js) ----------------------------------------------
    # As CUCM's: it opens WARNING_SECONDS before the session ends, “Continue” or “Sign Out”.
    # One deliberate difference: “Continue” really extends the session (CUCM's sends nothing).
    # The server stays the authority: a page that never calls still ends on time (SessionStore).

    @staticmethod
    def _seconds_left(left: tuple[float, float] | None) -> dict[str, int] | None:
        if left is None:
            return None
        idle, absolute = left
        return {"idle_left": max(0, int(idle)), "max_left": max(0, int(absolute))}

    def _session_over(self, refused: Response) -> Response:
        """A call of the box refused with a redirect to the login page (no session any more, or
        no longer an admin): 401, with where its page goes ("login") and the redirect's cookies."""
        response = JSONResponse({"login": refused.headers["location"]}, status_code=401, headers=self._headers)
        response.raw_headers.extend((name, value) for name, value in refused.raw_headers if name == b"set-cookie")
        return response

    async def session_left(self, request: Request) -> Response:
        """GET /ui/session: {idle_left, max_left}, the seconds before this session ends; 401
        once it ended. Asking is no activity: the session is not refreshed (peek())."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        site = request.headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return self._refuse(403, "Refused (another site).")
        quiet = self.sessions.get(request.cookies.get(COOKIE), refresh=False)
        token = request.headers.get(CSRF_HEADER)
        if quiet is not None and token is not None and not quiet.check_csrf(token):
            # The page belongs to an earlier session (logged in again in another tab): its box
            # stops; it must neither extend nor end the session the cookie now carries.
            return JSONResponse({"stale": True}, status_code=409, headers=self._headers)
        left = self._seconds_left(self.sessions.peek(request.cookies.get(COOKIE)))
        if left is None:
            return self._session_over(self._login_again(request))
        return JSONResponse(left, headers=self._headers)

    async def session_keepalive(self, request: Request) -> Response:
        """POST /ui/session/keepalive, the box's “Continue”: the session counts as used now,
        through the checks of every form (this site's Origin, still an admin), with the CSRF
        token in CSRF_HEADER. Origin and token are checked before the session is touched, so a
        refused call extends nothing. Returns the new {idle_left, max_left}; MAX_AGE_SECONDS
        is never extended."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        quiet = self.sessions.get(request.cookies.get(COOKIE), refresh=False)
        if quiet is not None and not (self._same_origin(request) and quiet.check_csrf(request.headers.get(CSRF_HEADER))):
            log.warning("refused a keep-alive for %s (Origin %r, or an expired page)", quiet.userid,
                        request.headers.get("origin"))
            return self._refuse(403, "Refused (wrong origin or expired page).")
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return self._session_over(refused) if refused.status_code == 303 else refused
        left = self._seconds_left(self.sessions.peek(session.id))
        if left is None:  # its age ran out a moment after the guard
            return self._session_over(self._login_again(request))
        return JSONResponse(left, headers=self._headers)

    async def go(self, request: Request) -> Response:
        """The "Go" button of the "Navigation" and "Related Links" menus. Only
        fixed targets: never a URL taken from the request."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        target = request.query_params.get("to")
        if target == "ccmadmin" and self.ccmadmin_url:
            return RedirectResponse(self.ccmadmin_url, status_code=303, headers=self._headers)
        if target in ("home", "about"):  # "Navigation" > Cisco Phone Directories Manager: the home page (About), as CUCM's
            return self._redirect("/about")
        if target == "lines":  # the line directories' Find and List
            return self._redirect("/n/")
        settings = {f"settings_{name}": page.path for name, page in SETTINGS_PAGES.items()}
        if target in settings:
            return self._redirect(settings[target])
        if target == "shared":
            return self._redirect("/s/")
        if target == "stalwart":
            return self._redirect("/stalwart")
        if target == "servers":
            return self._redirect(SERVERS_PATH)
        if target == "admins":
            return self._redirect("/admins")
        if target == "jobs":  # a run's page's "Back To Find/List": System > Directory Sync Jobs
            return self._redirect(LINE_SERVICES_PATH)
        # A directory's page ("Back To Directory" on a source's page): checked digits or key only.
        if target and target.startswith("n") and DIGITS_RE.fullmatch(target[1:]):
            return self._redirect(f"/n/{target[1:]}")
        if target and target.startswith("s") and is_shared(target[1:]):
            return self._redirect(f"/s/{target[1:]}")
        return self._redirect("/about")  # anything else: the home page

    async def redirect_login(self, request: Request) -> Response:
        """GET /ui/ (and /ui), Cisco PDM's own address: its login page, which leads to About once logged
        in, as CUCM's administration's address leads to its home page through its login page."""
        return self._redirect("/login")

    async def redirect_lines(self, request: Request) -> Response:
        return self._redirect("/n/")

    async def redirect_shared(self, request: Request) -> Response:
        return self._redirect("/s/")

    async def redirect_servers(self, request: Request) -> Response:
        return self._redirect(SERVERS_PATH)

    async def login(self, request: Request) -> Response:
        """Log in with a CUCM admin account. The password goes to CUCM only for an
        account in the admin list, exactly once, with the check of its kind (AXL
        for an application user, UDS for an end user), never both and never again.
        Every refusal (wrong password, not an admin, missing role) gets the same
        answer, no earlier than MIN_REFUSAL_SECONDS after the request arrived, and
        is counted against the typed account and the client address: the page
        does not tell who is an admin, and Cisco PDM stops before CUCM (or AD)
        would lock the account."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        if request.method == "GET":
            if request.query_params.get("expired") == "1":
                # The <noscript> refresh of an idle page: a session still alive (used in another tab)
                # is not refreshed by it; the page waits for the new end instead of counting as activity.
                left = self.sessions.peek(request.cookies.get(COOKIE))
                if left is not None:
                    wait = int(max(0.0, min(left))) + 2
                    url = html.escape(f"{self.base}/login?expired=1", quote=True)
                    page = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                            f'<meta http-equiv="refresh" content="{wait};url={url}"><title>Cisco PDM</title></head>'
                            "<body></body></html>")
                    return HTMLResponse(page, headers=self._headers)
            if self._session(request) is not None:
                return self._redirect("/about")
            notice = None
            if request.query_params.get("ended") == "1":
                notice = SESSION_ENDED
            elif request.query_params.get("expired") == "1":
                notice = SESSION_EXPIRED
            return self._render("login.html", None, error=None, notice=notice, username="")

        if not self._same_origin(request):
            return self._refuse(403, "Form refused (wrong origin).")
        arrived = self.throttle.now()
        form = await request.form(max_files=0, max_fields=4, max_part_size=1024)
        typed = clean_text(str(form.get("username") or ""))
        password = str(form.get("password") or "")
        ip = self._ip(request)

        def again(status: int, error: str) -> Response:
            return self._render("login.html", None, status, error=error, notice=None, username=typed)

        if not typed or not password:
            return again(400, LOGIN_EMPTY)
        # One attempt at a time per typed name, admin or not: the marker comes from
        # the typed text only, so it cannot tell an admin's name from another.
        flight = typed.casefold()
        if flight in self._logging_in or self.throttle.busy(ip):
            log.info("login from %s while a check is in progress", ip)
            await self._pad(arrived)
            return again(429, LOGIN_BUSY)
        self._logging_in.add(flight)
        try:
            return await self._login_attempt(typed, password, ip, arrived, again,
                                             address=self._address(request))
        finally:
            self._logging_in.discard(flight)
            del password

    async def _login_attempt(self, typed: str, password: str, ip: str, arrived: float, again, *,
                             address: str = "?") -> Response:
        """The rest of login(), with the typed name marked as in progress. Every
        refusal is padded while it still holds its place in the per-address count
        of checks in progress, admin or not, so neither the timing nor a 429 for a
        concurrent attempt tells who is an admin. A login lands on the About page,
        which shows the one before it (stored with the client's `address`)."""
        cfg = self.state.cfg
        admin = self.state.find_admin(typed)
        if admin is None and valid_userid(typed):
            # Someone added to the group a moment ago need not wait for the next read;
            # but the answer must not come later than a refusal would.
            remaining = arrived + MIN_REFUSAL_SECONDS - self.throttle.now()
            if remaining > 0:
                try:
                    await asyncio.wait_for(asyncio.shield(self.state.reload_admins()), remaining)
                except TimeoutError:
                    pass  # the read goes on; this attempt uses the list as it is
            admin = self.state.find_admin(typed)
        if admin is STALE:
            log.error("login from %s refused: the admin list could not be read from CUCM (nothing sent)", ip)
            notice = self._cucm_notice()
            await self._pad(arrived)
            return again(503, LOGIN_LIST_DOWN + (f" {notice}" if notice else ""))
        # The throttle's key: CUCM's spelling for an admin, else what was typed.
        key = admin.userid if admin is not None else typed
        api_user = admin is not None and admin.key == cfg.cucm.api_user.casefold()
        wait = self.throttle.wait(key, ip, limit=API_USER_FAILURES if api_user else USER_FAILURES)
        if wait > 0:
            log.warning("login throttled from %s%s", ip, f" for {admin.userid}" if admin is not None else "")
            await self._pad(arrived)
            minutes = math.ceil(wait / 60)
            return again(429, plural(
                "Too many attempts. Try again in {n} minute: Cisco PDM stops before CUCM locks the account.",
                "Too many attempts. Try again in {n} minutes: Cisco PDM stops before CUCM locks the account.", minutes,
            ).format(n=minutes))

        sendable = admin is not None and valid_userid(admin.userid) and valid_password(password)
        self.throttle.start(ip)
        pending = True
        started = self.throttle.now()
        outcome, error, display_name = None, None, admin.display_name if admin is not None else ""
        try:
            if sendable:
                try:
                    if admin.kind == APPLICATION:
                        if self.axl_login is None:
                            raise LoginError("no AXL password check configured", delivered=False)
                        outcome = (await self.axl_login.check(admin.userid, password)).outcome
                    else:
                        try:
                            user = await self.uds.authenticate(admin.userid, password)
                        except UdsNoAccess:
                            outcome = NO_ROLE
                        else:
                            outcome = REFUSED if user is None else ACCEPTED
                            display_name = user.display_name if user is not None else display_name
                except (LoginError, UdsError) as exc:
                    error = exc
            del password
            if outcome == ACCEPTED:
                self.throttle.finish(ip)
                pending = False
                self.throttle.succeeded(key)
                if api_user:
                    self.throttle.succeeded(sent_key(key))
                await self._remember_failures(key, cleared=True)
                session = self.sessions.create(admin.userid, display_name or admin.userid, admin.kind)
                session.previous_login = await self._record_login(admin.userid, address)
                via = ", ".join([*admin.groups, *(["web.admin_users"] if admin.named else [])])
                log.info("admin login %s (%s, %s, %s) from %s", admin.userid, admin.kind, via, admin.check, ip)
                response = self._redirect("/about")  # as CUCM's: its home page, “About”
                response.set_cookie(COOKIE, session.id, path="/", secure=True, httponly=True, samesite="strict")
                return response
            if error is None:
                await self._pad(arrived)  # still counted as in progress meanwhile
        finally:
            if pending:
                self.throttle.finish(ip)
        # Counted once the attempt no longer counts as in progress (never twice at once).
        if error is not None:
            if error.delivered:  # CUCM (or AD behind it) may have checked the password: count it
                self.throttle.failed(key, ip, started=started)
                if api_user:  # the API account's password reached CUCM: the live tests' count too
                    self.throttle.failed_user(sent_key(key), started=started)
                await self._remember_failures(key)
            log.error("login check failed for %s from %s: %s", admin.userid, ip, error)
            return again(503, LOGIN_CHECK_DOWN)
        self.throttle.failed(key, ip, started=started if sendable else None)
        if sendable and api_user:  # the API account's password reached CUCM: the live tests' count too
            self.throttle.failed_user(sent_key(key), started=started)
        if sendable:  # CUCM checked it: kept across a restart (a name only typed is never stored)
            await self._remember_failures(key)
        if not sendable:
            # Nothing was sent. The typed text is not logged: it may be a password typed in the wrong field.
            reason = "not an admin account" if admin is None else f"{admin.userid}: a value CUCM cannot take"
            log.warning("login refused from %s: %s (password not sent)", ip, reason)
        elif outcome == NO_ROLE:
            role = "an AXL role" if admin.kind == APPLICATION else '"Standard CCM End Users"'
            log.warning("login of %s from %s: password accepted, but CUCM refuses the check (no %s)",
                        admin.userid, ip, role)
        else:
            log.warning("login refused for %s from %s: CUCM refused the password", admin.userid, ip)
        return again(401, LOGIN_REFUSED)

    async def _remember_failures(self, userid: str, *, cleared: bool = False) -> None:
        """Store an admin account's failure streak (or its end), so that a restart
        does not clear it. A database error is logged: the login itself goes on."""
        store = self.state.store
        try:
            if cleared:
                await asyncio.to_thread(store.clear_login_failure, userid)
                return
            streak = self.throttle.streak(userid, time.time())
            if streak is not None:
                await asyncio.to_thread(store.record_login_failure, userid, *streak)
        except sqlite3.Error as exc:
            log.warning("login throttle: could not store the failures of %s: %s", userid, exc)

    async def _pad(self, arrived: float) -> None:
        """Answer a refusal no earlier than MIN_REFUSAL_SECONDS after the request arrived."""
        delay = arrived + MIN_REFUSAL_SECONDS - self.throttle.now()
        if delay > 0:
            await self._sleep(delay)

    async def logout(self, request: Request) -> Response:
        # Logging out only takes rights away: it needs no proof of current rights,
        # and must work while the admin list cannot be read (e.g. on a shared PC).
        # The token is checked before the session is touched: a page of an earlier session
        # (logged in again in another tab) extends nothing.
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        form = await request.form(max_files=0, max_fields=2, max_part_size=1024)
        quiet = self.sessions.get(request.cookies.get(COOKIE), refresh=False)
        if quiet is not None and not quiet.check_csrf(str(form.get("csrf") or "")):
            return self._refuse(403, "Form refused (expired page).")
        session, refused = await self._guard(request, post=True, check_admin=False)
        if refused is not None:
            return refused
        if not session.check_csrf(str(form.get("csrf") or "")):
            return self._refuse(403, "Form refused (expired page).")
        self.sessions.end(session.id)
        log.info("logout %s", session.userid)
        response = self._redirect("/login")
        # No Clear-Site-Data: browsers apply it to the whole domain (every *.example.net site).
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response

    async def line_directories(self, request: Request) -> Response:
        """GET /ui/n/, “Find and List Directories”: every line directory (web/linelist.py),
        with CUCM's search row, sort links, "Rows per Page" and pages (web/findlist.py)."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        state = self.state
        directories = await asyncio.to_thread(state.store.directories)
        loading = state.inventory is None
        every = [] if loading else line_rows(state.inventory, directories, state.cfg.cucm.device_ownership)
        found = findlist.listing(request.query_params, session.lists, "lines", path="/n/", fields=SEARCH_FIELDS,
                                 default_field="number", sorts=LINE_SORTS, default_sort="number")
        region = state.cfg.general.default_region
        rows = found.show(every, lambda r: row_matches(r, found.field, found.op, found.query, region), LINE_SORTS)
        return self._render(
            "numbers.html",
            session,
            title="Find and List Directories",
            loading=loading,
            rows=rows,
            listing=found,
            fields=SEARCH_FIELDS,
            ops=SEARCH_OPS,
            shown=SHOWN,
        )

    async def directory(self, request: Request) -> Response:
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        number = await self._key(session, request)
        if number is None:
            return await self._not_found(session, request)
        shared = is_shared(number)
        line = not shared
        store = self.state.store
        labels = await asyncio.to_thread(store.labels)
        sources = await asyncio.to_thread(store.sources, number)
        entries = await asyncio.to_thread(self._page_rows, number)  # as its phones list them
        total, contacts = len(entries), entries[:PREVIEW]
        sort = await asyncio.to_thread(store.directory_sort, number)
        updates = [s.synced_at or s.created_at for s in sources]
        inventory = self.state.inventory
        # Where CUCM carries this number: every phone with a line that has it.
        appearances = inventory.appearances(number) if inventory is not None and line else []
        # A directory no line carries any more, for sure, may be deleted ("Delete").
        orphan = line and inventory is not None and inventory.carries(number) is False and number in labels
        title = "Additional Directory Configuration" if shared else "Directory Configuration"
        return self._render(
            "directory.html",
            session,
            title=title,
            number=number,
            path=self._path(number),
            **_kind_of(number, labels.get(number)),
            label=labels.get(number) or "",
            label_max=SHARED_LABEL_MAX if shared else LABEL_MAX,
            sources=sources,  # “Association”: the directory's own parts, as a phone's lines in CUCM
            total=total,
            contacts=contacts,
            last_update=max(updates) if updates else None,
            appearances=appearances,  # (device, line): the phones that carry this number
            # (holder, line, kind): lines not in use now (Extension Mobility, device profiles)
            elsewhere=inventory.other_lines.get(number, ()) if inventory is not None and line else (),
            orphan=orphan,
            deletable=shared or orphan,
            new_path="/s/new" if shared else "",  # the toolbar's “Add New”
            # An additional directory's CUCM IP Phone Service URL ("" when phones cannot reach Cisco PDM).
            service_url=self._service_url(number) if shared else "",
            service_name_max=SERVICE_NAME_MAX,
            source_kinds=SOURCE_KINDS,
            sort=sort,
            sort_names=SORT_NAMES,
            **(self._cucm_context(number) if shared else {}),
        )

    def _page_rows(self, number: str) -> list[PageRow]:
        """A directory's entries exactly as its phones list them (name, dialed number,
        order, one entry for the same name and number in two sources), with their
        sources; a person's several numbers named as an English phone names them
        (“(mob)”). Reads the whole directory: run it in a worker thread."""
        cfg = self.state.cfg
        store = self.state.store
        return page_rows(
            store.directory_rows(number),
            sort=store.directory_sort(number),
            kind_names=kind_names("en"),
            dial_format=cfg.phones.dial_format,
            outside_prefix=cfg.phones.outside_prefix,
            region=cfg.general.default_region,
        )

    def _service_url(self, key: str) -> str:
        """An additional directory's CUCM IP Phone Service URL ("" when phones cannot reach Cisco PDM)."""
        base = self.state.cfg.web.phone_base_url
        return service_url(base, key) if base else ""

    def _cucm_context(self, key: str) -> dict[str, object]:
        """What CUCM does with an additional directory, as Cisco PDM last read it: the IP Phone
        Services that open it (or whose subscriptions still do, through an older URL
        copy), and the phones and profiles subscribed to them."""
        services = self.state.services
        age = self.state.services_age()
        checked = {
            "checked": self.state.cfg.phones.check_subscriptions,  # only those phones may open it
            "every": max(1, round(self.state.cfg.cucm.inventory_refresh_seconds / 60)),  # minutes between reads
        }
        if services is None:
            return {"cucm_read": False, "cucm_read_at": None, "published": (), "everywhere": False,
                    "visible": [], "per_service": {}, "subscriptions": [], "can_write": False,
                    "can_publish": False, **checked}
        published = services.related(key)
        return {
            "cucm_read": True,
            **checked,
            # The buttons that write to CUCM: only with the CUCM data read, and a URL to publish.
            "can_write": self.state.axl is not None and bool(self._service_url(key)),
            # “Publish to CUCM” while no service's URL opens it (one that did, with subscriptions
            # still opening it through an older URL copy, is listed but does not count).
            "can_publish": self.state.axl is not None and bool(self._service_url(key)) and not services.services(key),
            "cucm_read_at": None if age is None else datetime.fromtimestamp(time.time() - age, UTC).isoformat(),
            "published": published,
            "everywhere": services.everywhere(key),
            "visible": services.visible_devices(key),  # the devices that list it
            "per_service": {s.uuid: len(services.visible_devices(key, s.uuid)) for s in published},
            "subscriptions": [
                (sub, services.by_uuid[sub.service], self._subscription_notes(key, sub, services.by_uuid[sub.service]))
                for sub in services.rows(key)
            ],
        }

    @staticmethod
    def _subscription_notes(key: str, sub: Subscription, service: PhoneService) -> list[str]:
        """The “Note” of a subscription in an additional directory's page."""
        notes = []
        if not service.enabled:
            notes.append("service disabled: does not show it")
        if sub.key != key:  # an older copy that opens something else
            notes.append(("subscription to an old URL ({url}): will show it only after “Update Subscriptions” in "
                          "CUCM").format(url=sub.url or "empty"))
        elif service.key != key:  # an older copy that still opens it
            notes.append("its service now opens another URL: shows it until “Update Subscriptions” in CUCM")
        elif not service.current(sub):
            notes.append("subscription to an old URL ({url}): “Update Subscriptions” in CUCM".format(
                url=sub.url or "empty"))
        if sub.button:
            notes.append("Service URL button {button}".format(button=sub.button))
        return notes

    def _cucm_summary(self, key: str) -> str:
        """The “CUCM Service” column of the additional directories' list."""
        services = self.state.services
        if services is None:
            return "?"
        published = services.related(key)
        if not published:
            return "Not Published"
        if services.everywhere(key):
            return "All Phones"
        if not any(s.enabled for s in published):
            return "Disabled"
        count = len(services.visible_devices(key))
        return plural("{n} device", "{n} devices", count).format(n=count)

    # ----- actions ------------------------------------------------------

    async def _form(
        self, request: Request, session: Session, *, max_files: int, max_fields: int, back: str,
        max_part_size: int = 4096, keep_token: bool = False,
    ):
        """Size, CSRF and single-use token of a form post. Returns (form, None), or
        (None, the response to send): an already used form goes back to `back`.
        keep_token: the token is checked but not used up; the caller uses it right
        before writing (session.use_form), so that a refused text can be sent again."""
        length = request.headers.get("content-length")
        if length is None or not length.isdigit() or int(length) > MAX_UPLOAD:
            return None, self._refuse(413, f"Request too large (at most {MAX_BYTES // (1024 * 1024)} MB).")
        form = await request.form(max_files=max_files, max_fields=max_fields, max_part_size=max_part_size)
        if not session.check_csrf(str(form.get("csrf") or "")):
            return None, self._refuse(403, "Form refused (expired page): reload the page and try again.")
        token = str(form.get("form") or "")
        if not (token in session.forms if keep_token else session.use_form(token)):
            # This page's form was already sent (double click, back button): do nothing again.
            log.info("%s sent an already used form (%s)", session.userid, back)
            return None, self._redirect(back)
        return form, None

    async def _action(
        self, request: Request, *, max_files: int = 0, max_fields: int = 6, max_part_size: int = 4096,
        keep_token: bool = False,
    ):
        """Checks for a form post on a directory (/ui/n/<digits>/... or /ui/s/<key>/...)."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return None, None, None, refused
        number = await self._key(session, request)
        if number is None:
            return None, None, None, await self._not_found(session, request)
        form, refused = await self._form(
            request, session, max_files=max_files, max_fields=max_fields, back=self._path(number),
            max_part_size=max_part_size, keep_token=keep_token,
        )
        if refused is not None:
            return None, None, None, refused
        return session, number, form, None

    async def _source(self, request: Request) -> tuple[Session | None, SourceRow | None, Response | None]:
        """The source a /ui/src/<id> address names. Any admin manages any source."""
        session, refused = await self._guard(request, post=request.method == "POST")
        if refused is not None:
            return None, None, refused
        source_id = _source_id(request.path_params.get("source_id"))
        source = await asyncio.to_thread(self.state.store.source, source_id) if source_id is not None else None
        if source is None and request.method == "POST":
            # A form of a source page that is gone (deleted meanwhile, or the second click of a
            # double click): back to its directory, which the page posted, not to a 404.
            form = await request.form(max_files=1, max_fields=MAX_FORM_FIELDS, max_part_size=MANUAL_PART)
            key = str(form.get("dir") or "")
            if session.check_csrf(str(form.get("csrf") or "")) and _directory_key(key):
                if session.use_form(str(form.get("form") or "")):  # not a resent form: say why
                    session.flash.append(("error", SOURCE_GONE))
                return session, None, self._redirect(self._path(key))
        if source is None:
            return session, None, await self._not_found(session, request)
        return session, source, None

    async def save(self, request: Request) -> Response:
        """The directory page's "Save", as CUCM's Save: the directory's own
        settings (its name, the sort of its entries). Its sources have pages of their
        own (Association)."""
        session, number, form, refused = await self._action(request)
        if refused is not None:
            return refused
        store = self.state.store
        shared = is_shared(number)
        limit = SHARED_LABEL_MAX if shared else LABEL_MAX
        label = clean_text(str(form.get("label") or ""))[:limit]
        labels = await asyncio.to_thread(store.labels)
        stored_label = labels.get(number) or ""
        stored_sort = await asyncio.to_thread(store.directory_sort, number)
        # Only what the admin changed on the page is written: another admin may have changed
        # the other setting since the page was shown, and that must not be undone.
        label_was = form.get("label_was")
        shown_label = stored_label if label_was is None else clean_text(str(label_was))[:limit]
        sort_was = str(form.get("sort_was") or "")
        shown_sort = sort_was if sort_was in SORTS else stored_sort
        sort = str(form.get("sort") or "")
        sort = sort if sort in SORTS else shown_sort
        new_label = label if label != shown_label and label != stored_label else None
        new_sort = sort if sort != shown_sort and sort != stored_sort else None
        if new_label is None and new_sort is None:
            succeeded(session.flash, UPDATE, NOTHING_CHANGED, kind="info")
            return self._redirect(self._path(number))
        if new_label is not None and shared:
            problem = shared_label_problem(new_label, [v for k, v in labels.items() if is_shared(k) and k != number])
            if problem:
                text = SHARED_LABEL_ERRORS[problem].format(max=SHARED_LABEL_MAX)
                session.flash.append(("error", f"{text} {NOTHING_SAVED}"))
                return self._redirect(self._path(number))
        try:  # the name and the sort together: both are saved, or neither
            if new_label is not None:
                await asyncio.to_thread(store.set_label, number, new_label or None, new_sort)
            else:
                await asyncio.to_thread(store.set_sort, number, new_sort)
        except StoreError as exc:  # deleted or renamed by another admin meanwhile
            return self._gone(session, number, exc)
        if new_label is not None:
            log.info("%s set the label of %s to %r", session.userid, number, new_label)
            succeeded(session.flash, UPDATE, "Directory name saved." if new_label else "Directory name cleared.")
        if new_sort is not None:
            log.info("%s sorted the directory %s by %s", session.userid, number, new_sort)
            succeeded(session.flash, UPDATE, SORT_SAVED[new_sort])
        return self._redirect(self._path(number))

    def _gone(self, session: Session, key: str, exc: StoreError) -> Response:
        """An additional directory deleted (or its name taken) by another admin while this one
        worked on it: back to the list of its kind."""
        log.warning("%s could not change %s: %s", session.userid, key, exc)
        if is_shared(key):
            text = "This additional directory was changed or deleted meanwhile: nothing was saved."
        else:
            text = "This directory was changed or deleted meanwhile: nothing was saved."
        session.flash.append(("error", text))
        return self._redirect(self._back(key))

    async def _import(
        self, session: Session, number: str, upload: UploadFile, *, source: SourceRow | None = None, name: str = ""
    ) -> int | None:
        """Reads an uploaded CSV file into a new source of `number` (named `name`, or
        after the file), or into `source`, replacing its contacts. The outcome goes to
        the Status box. Returns the source's id; None if the file was refused.
        Raises StoreError if the directory or the source went meanwhile."""
        data = await upload.read(MAX_BYTES + 1)
        await upload.close()
        filename = clean_text(upload.filename.replace("\\", "/").rsplit("/", 1)[-1])[:SOURCE_NAME_MAX] or "contacts.csv"
        cfg = self.state.cfg
        try:
            result = await asyncio.to_thread(parse_csv, data, cfg.general.default_region, cfg.phones.outside_prefix)
        except CsvError as exc:
            session.flash.append(("error", "File refused: {error}.".format(error=str(exc))))
            return None
        message = skipped_note(result.skipped)
        store = self.state.store
        before: set[str] = set()
        if source is not None:
            before = await asyncio.to_thread(store.source_numbers, source.id)
            stored = await asyncio.to_thread(
                store.replace_contacts, source.id, result.contacts, message=message, by=session.userid,
                settings={**source.settings, "file": filename},
            )
            source_id = source.id
            what = plural("File “{file}” imported into the source “{name}”: {n} contact.",
                          "File “{file}” imported into the source “{name}”: {n} contacts.",
                          stored).format(file=filename, name=source.label, n=stored)
        else:
            name = name or filename
            source_id = await asyncio.to_thread(
                store.add_source,
                number,
                "csv",
                name,
                owner=session.userid,
                settings={"file": filename},
                contacts=result.contacts,
                message=message,
            )
            count = len(result.contacts)
            what = plural("Source “{name}” added: {n} contact.", "Source “{name}” added: {n} contacts.",
                          count).format(name=name, n=count)
        log.info("%s loaded %d contacts into %s (%s)", session.userid, len(result.contacts), number, filename)
        succeeded(session.flash, ADD if source is None else UPDATE, f"{what} {PHONES_SOON}")
        if result.skipped:
            details = "; ".join(result.warnings[:5])
            skipped = plural("{n} line skipped: {details}", "{n} lines skipped: {details}", result.skipped)
            session.flash.append(("warning", skipped.format(n=result.skipped, details=details)))
        self._report_changes(session, number, before, result.contacts, "file")
        return source_id

    def _report_changes(self, session: Session, number: str, before: set[str], contacts, where: str) -> None:
        """After a source's entries changed: what changed in an additional directory goes to the
        log (many phones may dial it), and premium-rate numbers are pointed out (on the
        page only, `where`: in this "file" or "text")."""
        if is_shared(number):
            after = {c.number for c in contacts}
            added, removed = sorted(after - before), sorted(before - after)
            log.info(
                "%s changed additional directory %s: %d number(s) added %s, %d removed %s",
                session.userid,
                number,
                len(added),
                added[:CHANGES_LOGGED],
                len(removed),
                removed[:CHANGES_LOGGED],
            )
        premium = sorted({c.number for c in contacts if c.e164 and premium_rate(c.number)})
        if premium:
            numbers = ", ".join(premium[:5]) + (" …" if len(premium) > 5 else "")
            if where == "file":
                text = plural("{n} premium-rate number in this file: {numbers}. Check that it is wanted.",
                              "{n} premium-rate numbers in this file: {numbers}. Check that they are wanted.",
                              len(premium))
            else:
                text = plural("{n} premium-rate number in this text: {numbers}. Check that it is wanted.",
                              "{n} premium-rate numbers in this text: {numbers}. Check that they are wanted.",
                              len(premium))
            session.flash.append(("warning", text.format(n=len(premium), numbers=numbers)))

    def _parse_manual(self, text: str) -> tuple[manual.ManualResult | None, str | None, list[str]]:
        """A “Manual Entries” text read: (result, None, []) when it can be saved; else
        (None, the reason for the Status box, the problems with their line numbers)."""
        cfg = self.state.cfg
        try:
            result = manual.parse_manual(text, cfg.general.default_region, cfg.phones.outside_prefix)
        except manual.ManualError as exc:
            reason = MANUAL_ERRORS[exc.code].format(lines=manual.MAX_LINES, chars=manual.MAX_CHARS)
            return None, f"{reason} {NOTHING_SAVED}", []
        if result.problem_count:
            problems = [MANUAL_PROBLEMS[p.code].format(line=p.line, value=p.value) for p in result.problems]
            if result.problem_count > len(problems):
                more = result.problem_count - len(problems)
                problems.append(plural("… and {n} other", "… and {n} others", more).format(n=more))
            reason = plural("{n} line to correct (under the text): nothing was saved.",
                            "{n} lines to correct (under the text): nothing was saved.", result.problem_count)
            return None, reason.format(n=result.problem_count), problems
        return result, None, []

    # ----- sources (the directory's Association, as a phone's lines in CUCM) ----

    async def source_new(self, request: Request) -> Response:
        """“Add a New Source”, Association's last entry (as CUCM's "Add a New Phone"):
        the type first (“Next”), then its form: a CSV file, or the entries typed
        in (“Manual Entries”)."""
        if request.method == "POST":
            session, number, form, refused = await self._action(
                request, max_files=1, max_fields=MAX_FORM_FIELDS, max_part_size=MANUAL_PART, keep_token=True
            )
        else:
            session, refused = await self._guard(request, post=False)
            number = form = None
            if refused is None:
                number = await self._key(session, request)
                if number is None:
                    return await self._not_found(session, request)
        if refused is not None:
            return refused
        labels = await asyncio.to_thread(self.state.store.labels)
        kinds = self._source_kinds()
        kind = str((form if form is not None else request.query_params).get("kind") or "")
        kind = kind if kind in kinds else ""

        def page(status: int = 200, name: str = "", error: str | None = None, text: str = "",
                 problems: list[str] | None = None, gen: dict | None = None, books: dict | None = None) -> Response:
            return self._render(
                "source_new.html",
                session,
                status,
                title="Source Configuration",
                number=number,
                path=self._path(number),
                **_kind_of(number, labels.get(number)),
                kind=kind,
                source_kinds=kinds,
                name=name,
                error=error,
                text=text,
                problems=problems or [],
                name_max=SOURCE_NAME_MAX,
                max_mb=MAX_BYTES // (1024 * 1024),
                manual_max_chars=manual.MAX_CHARS,
                manual_max_lines=manual.MAX_LINES,
                gen=gen,
                books=books,  # “Stalwart Address Book”: the books Cisco PDM may read (_book_choices)
            )

        if form is None:
            if kind in GENERATED:
                catalog = await self._gen_catalog(session, kind)
                return page(gen=self._gen_context(kind, number, GENERATED_DEFAULTS[kind], catalog=catalog))
            if kind == STALWART_KIND:
                return page(books=await self._book_choices(session))
            return page()
        token = str(form.get("form") or "")
        if kind not in ("manual", STALWART_KIND, *GENERATED) and not session.use_form(token):  # a file is acted on once
            return self._redirect(self._path(number))
        if not kind:
            return page(400, error="Choose the source's type.")
        if kind in GENERATED:
            return await self._gen_new(kind, session, number, form, page)
        if kind == STALWART_KIND:
            return await self._book_new(session, number, form, page)
        name = clean_text(str(form.get("name") or ""))[:SOURCE_NAME_MAX]
        if kind == "manual":
            text = manual.normalize(str(form.get("text") or ""))
            result, error, problems = self._parse_manual(text)
            if result is None:
                return page(400, name, error, text, problems)
            name = name or SOURCE_KINDS["manual"]
            if not session.use_form(token):  # the same text sent twice (double click): saved once
                return self._redirect(self._path(number))
            try:
                source_id = await asyncio.to_thread(
                    self.state.store.add_source, number, "manual", name, owner=session.userid,
                    settings=manual.settings_for(text), contacts=result.contacts,
                )
            except StoreError as exc:  # an additional directory deleted meanwhile
                return self._gone(session, number, exc)
            log.info("%s added manual source %d %r to %s: %d entries", session.userid, source_id, name, number,
                     len(result.contacts))
            succeeded(session.flash, ADD, _source_added(name, len(result.contacts)))
            self._report_changes(session, number, set(), result.contacts, "text")
            return self._redirect(f"/src/{source_id}")
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            return page(400, name, "Choose the source's CSV file.")
        try:
            source_id = await self._import(session, number, upload, name=name)
        except StoreError as exc:  # an additional directory deleted meanwhile
            return self._gone(session, number, exc)
        if source_id is None:
            return page(400, name)  # the file's problem is in the Status box
        return self._redirect(f"/src/{source_id}")

    async def source_page(self, request: Request) -> Response:
        """A source's configuration page, as CUCM's Directory Number Configuration."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        return await self._source_view(session, source)

    async def _source_view(
        self, session: Session, source: SourceRow, status: int = 200, *, name: str | None = None,
        text: str | None = None, revision: int | None = None, problems: list[str] | None = None,
        theirs: str | None = None, gen: dict | None = None,
    ) -> Response:
        """A source's page; for a refused “Manual Entries”, with what the admin typed."""
        store = self.state.store
        labels = await asyncio.to_thread(store.labels)
        # This source's entries as the directory's phones list them: an entry another source
        # also has is shown once on the phones (with the first source's name).
        entries = [r for r in await asyncio.to_thread(self._page_rows, source.number)
                   if any(sid == source.id for sid, _label in r.sources)]
        total, contacts = len(entries), entries[:PREVIEW]
        stored_text = manual.text_of(source.settings) if source.kind == "manual" else None
        rev = source.settings.get("rev", 0)
        order = [s.id for s in await asyncio.to_thread(store.sources, source.number)]
        return self._render(
            "source.html",
            session,
            status,
            title="Source Configuration",
            source=source,
            number=source.number,
            path=self._path(source.number),
            **_kind_of(source.number, labels.get(source.number)),
            book=self._book_context(source) if source.kind == STALWART_KIND else None,
            total=total,
            contacts=contacts,
            source_kinds=SOURCE_KINDS,
            name=source.label if name is None else name,
            name_max=SOURCE_NAME_MAX,
            max_mb=MAX_BYTES // (1024 * 1024),
            # “Manual Entries”: the text to edit, and the revision it was read at.
            editable=source.kind == "manual" and stored_text is not None,
            text=stored_text or "" if text is None else text,
            revision=(rev if isinstance(rev, int) else 0) if revision is None else revision,
            problems=problems or [],
            manual_max_chars=manual.MAX_CHARS,
            manual_max_lines=manual.MAX_LINES,
            position=order.index(source.id) + 1 if source.id in order else 1,
            source_count=len(order),
            sort=await asyncio.to_thread(store.directory_sort, source.number),
            theirs=theirs,  # after a conflict: the text the other admin saved, to compare
            gen=gen if gen is not None else (
                self._gen_context(source.kind, source.number, _gen_values_of(source.kind, source.settings),
                                  source_id=source.id)
                if source.kind in GENERATED else None
            ),
        )

    async def source_save(self, request: Request) -> Response:
        """The source page's "Save": its name and, when a file was chosen, the
        file that replaces its contacts."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        back = f"/src/{source.id}"
        form, refused = await self._form(
            request, session, max_files=1, max_fields=MAX_FORM_FIELDS, back=back, max_part_size=MANUAL_PART,
            keep_token=source.kind == "manual" or source.kind in GENERATED,
        )
        if refused is not None:
            return refused
        if source.kind == "manual":
            return await self._manual_save(session, source, form)
        if source.kind in GENERATED:
            return await self._gen_save(session, source, form)
        name = clean_text(str(form.get("name") or ""))[:SOURCE_NAME_MAX]
        upload = form.get("file")
        changed = False
        try:
            if not name:
                session.flash.append(("error", "Give the source a name. The name did not change."))
            elif name != source.label:
                await asyncio.to_thread(self.state.store.rename_source, source.id, name, session.userid)
                log.info("%s renamed source %d of %s to %r", session.userid, source.id, source.number, name)
                succeeded(session.flash, UPDATE, "Source name saved.")
                source = dataclasses.replace(source, label=name)
                changed = True
            if isinstance(upload, UploadFile) and upload.filename and source.kind != "csv":
                # Only a CSV source takes a file; other kinds will be filled from their own settings.
                session.flash.append(("error", "This source is not a CSV file: no file was imported."))
            elif isinstance(upload, UploadFile) and upload.filename:
                changed = await self._import(session, source.number, upload, source=source) is not None or changed
            elif form.get("action") == "import":
                session.flash.append(("error", "Choose a CSV file."))
        except StoreError as exc:  # the source (or its additional directory) went meanwhile
            log.warning("%s could not change source %d: %s", session.userid, source.id, exc)
            session.flash.append(("error", SOURCE_GONE))
            return self._redirect(self._back(source.number))
        if not changed and name and not session.flash:
            succeeded(session.flash, UPDATE, NOTHING_CHANGED, kind="info")
        return self._redirect(back)

    async def _manual_save(self, session: Session, source: SourceRow, form) -> Response:
        """“Save” on a “Manual Entries” source: its name and its text. A text
        with a line to correct, or one another admin changed meanwhile, is shown again
        as typed, and nothing is saved."""
        back = f"/src/{source.id}"
        store = self.state.store
        name = clean_text(str(form.get("name") or ""))[:SOURCE_NAME_MAX]
        text = manual.normalize(str(form.get("text") or ""))
        field = str(form.get("revision") or "")
        revision = int(field) if ID_RE.match(field) else -1  # anything else: a conflict, not a crash
        token = str(form.get("form") or "")
        stored = manual.text_of(source.settings)
        if stored is None:
            session.flash.append(("error", "This source was saved by another version of Cisco PDM: it cannot be "
                                           "changed here. Nothing was saved."))
            return self._redirect(back)
        if not name:
            session.flash.append(("error", "Give the source a name. Nothing was saved."))
            return await self._source_view(session, source, 400, name=name, text=text, revision=revision)
        try:
            if text == stored:  # the name only (or nothing)
                if name == source.label:
                    session.use_form(token)
                    succeeded(session.flash, UPDATE, NOTHING_CHANGED, kind="info")
                elif not session.use_form(token):  # sent twice: done once
                    return self._redirect(back)
                else:  # checked as a text save: a newer save by another admin is not undone
                    await asyncio.to_thread(store.rename_source, source.id, name, session.userid, revision)
                    log.info("%s renamed source %d of %s to %r", session.userid, source.id, source.number, name)
                    succeeded(session.flash, UPDATE, "Source name saved.")
                return self._redirect(back)
            result, error, problems = self._parse_manual(text)
            if result is None:
                session.flash.append(("error", error))
                return await self._source_view(
                    session, source, 400, name=name, text=text, revision=revision, problems=problems
                )
            if not session.use_form(token):  # the same text sent twice (double click): saved once
                return self._redirect(back)
            before = await asyncio.to_thread(store.source_numbers, source.id)
            await asyncio.to_thread(
                store.update_source, source.id, settings=manual.settings_for(text), contacts=result.contacts,
                revision=revision, label=name, by=session.userid,
            )
        except SourceChanged as exc:
            fresh = await asyncio.to_thread(store.source, source.id)
            if fresh is None:
                session.flash.append(("error", SOURCE_GONE))
                return self._redirect(self._back(source.number))
            rev = fresh.settings.get("rev", 0)
            session.flash.append(("error", (
                "This source was changed meanwhile by {who}: your text was not saved. It is kept below, with the "
                "other admin's version underneath to compare. “Save” will replace their version with yours."
            ).format(who=exc.by or ANOTHER_ADMIN)))
            return await self._source_view(
                session, fresh, 409, name=name, text=text, revision=rev if isinstance(rev, int) else 0,
                theirs=manual.text_of(fresh.settings),
            )
        except StoreError as exc:  # the source (or its additional directory) went meanwhile
            log.warning("%s could not change source %d: %s", session.userid, source.id, exc)
            session.flash.append(("error", SOURCE_GONE))
            return self._redirect(self._back(source.number))
        log.info("%s changed manual source %d %r of %s: %d entries", session.userid, source.id, name,
                 source.number, len(result.contacts))
        succeeded(session.flash, UPDATE, _source_saved(name, len(result.contacts)))
        self._report_changes(session, source.number, before, result.contacts, "text")
        return self._redirect(back)

    async def source_move(self, request: Request) -> Response:
        """“Move Up” / “Move Down” on a source's page: its place in the directory's order
        (the first source that has a number names it on the phones)."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        back = f"/src/{source.id}"
        form, refused = await self._form(request, session, max_files=0, max_fields=6, back=back)
        if refused is not None:
            return refused
        up = form.get("to") == "up"
        moved = await asyncio.to_thread(self.state.store.move_source, source.id, up)
        if moved is None:  # deleted by another admin meanwhile
            session.flash.append(("error", SOURCE_GONE))
            return self._redirect(self._back(source.number))
        if moved:
            order = [s.id for s in await asyncio.to_thread(self.state.store.sources, source.number)]
            position = order.index(source.id) + 1 if source.id in order else 0
            log.info("%s moved source %d of %s %s (now %d of %d)", session.userid, source.id, source.number,
                     "up" if up else "down", position, len(order))
            succeeded(session.flash, UPDATE, ("Order saved: the source is now source [{position}] of {count}. The "
                                              "phones follow within a few seconds.").format(position=position,
                                                                                            count=len(order)))
        else:
            succeeded(session.flash, UPDATE, "Nothing changed (the source is already the first)."
                      if up else "Nothing changed (the source is already the last).", kind="info")
        return self._redirect(back)

    # ----- “CUCM Lines”, “CUCM Users”: sources computed from CUCM ----------

    async def _gen_catalog(self, session: Session, kind: str):
        """The catalog with what `kind` is built from (read now, within
        REFRESH_WAIT_SECONDS, when no such source made the job read it yet). None, with
        the reason in a message, if it cannot be read."""
        users = kind == "cucm_users"
        catalog = self.state.catalog
        if catalog is not None and catalog.lines_read and (catalog.users_read or not users):
            return catalog
        if self.state.axl is None:
            return None
        try:
            return await self._bounded(session, self.state.load_catalog(lines=True, users=users))
        except Exception as exc:
            text = ("Cisco PDM cannot read CUCM's users ({error})." if users
                    else "Cisco PDM cannot read CUCM's lines ({error}).")
            session.flash.append(("error", text.format(error=str(exc) or type(exc).__name__)))
            return None

    def _gen_context(self, kind: str, number: str, values: dict, *, catalog=None, source_id: int | None = None,
                     error: str | None = None, problems: list[str] | None = None, preview: dict | None = None) -> dict:
        """What a generated source's form shows: its choices (partitions with their DNs,
        LDAP directories with their users...), “Available Fields” with an example
        from CUCM, and a preview. `catalog`: the one the request read (its preview's),
        else the service's latest."""
        users = kind == "cucm_users"
        catalog = catalog or self.state.catalog
        lines_ready = catalog is not None and catalog.lines_read
        ready = lines_ready and (catalog.users_read or not users)
        region = self.state.cfg.general.default_region
        counts = catalog.dn_counts() if lines_ready else {}
        chosen = list(values["partitions"])
        names = [p for p in (catalog.partitions if catalog else ()) if counts.get(p)]
        names += [p for p in chosen if p and p not in names]  # kept, even if CUCM lost it
        known = catalog is not None and "partitions" not in catalog.refused  # else no partition is "gone"
        options = [(p, p, counts.get(p, 0), p in chosen, known and p not in catalog.partitions) for p in names]
        if counts.get(None) or "" in chosen:
            options.append(("", generated.NONE_PARTITION, counts.get(None, 0), "" in chosen, False))
        context = {
            "kind": kind, "ready": ready, "options": options, "dial": values["dial"], "names": values["names"],
            "fixes": values["fixes"], "error": error, "problems": problems or [], "preview": preview,
            "source_id": source_id, "partitions_refused": catalog is not None and "partitions" in catalog.refused,
            "every": max(1, round(self.state.cfg.cucm.inventory_refresh_seconds / 60)),
            "last_resort": "its User ID" if users else "its DN",
        }
        samples: list[dict] = []
        if users:
            user_counts = catalog.user_counts() if ready else {}
            ldap_names = list(catalog.ldap_names if catalog else ())
            ldap_names += [n for n in values["ldap"] if n not in ldap_names]
            ldap_known = catalog is not None and "ldap" not in catalog.refused
            context.update(
                ldap=[(n, user_counts.get(n, 0), n in values["ldap"], ldap_known and n not in catalog.ldap_names)
                      for n in ldap_names],
                all_ldap=values["all_ldap"], local=values["local"], local_count=user_counts.get(None, 0),
                ldap_refused=catalog is not None and "ldap" in catalog.refused,
                numbers=[(n, label, n in values["numbers"], n in generated.PERSONAL)
                         for n, (_kind, label) in generated.USER_NUMBERS.items()],
                personal=any(n in generated.PERSONAL for n in values["numbers"]),
            )
            if ready:
                wanted = set(values["ldap"])
                pool = [u for u in catalog.users if u.active and (
                    (u.ldap is None and values["local"]) or (u.ldap is not None and (values["all_ldap"] or u.ldap in wanted)))]
                lines_of = generated.user_lines(catalog)
                parts = {None if p == "" else p for p in chosen}
                for user in (pool or [u for u in catalog.users if u.active])[:200]:
                    mine = lines_of.get(user.userid.casefold(), [])
                    first = generated.naming_line(mine, parts if "lines" in values["numbers"] else None)
                    samples.append(generated.user_values(user, first, region))
        else:
            context["unassigned"] = values["unassigned"]
            if ready:
                wanted = {None if p == "" else p for p in chosen}
                records = [r for r in catalog.dns if r.partition in wanted] or list(catalog.dns)
                samples = [generated.line_values(r, region) for r in records[:200]]
        context["fields"] = [(name, meaning, next((v[name] for v in samples if v.get(name)), ""))
                             for name, meaning in naming.FIELDS[kind].items()]
        return context

    def _gen_settings(self, kind: str, values: dict):
        """The posted form as a definition: (settings, None, []) when it can be saved; else
        (None or the settings, the reason, the corrections that cannot be read)."""
        partitions = [None if p == "" else p for p in values["partitions"]]
        try:
            if kind == "cucm_lines":
                settings = generated.lines_settings(
                    partitions, unassigned=values["unassigned"], dial=values["dial"],
                    names=values["names"].split("\n"), fixes=values["fixes"],
                )
            else:
                settings = generated.users_settings(
                    generated.ALL_LDAP if values["all_ldap"] else values["ldap"], local=values["local"],
                    numbers=values["numbers"], line_partitions=partitions,
                    line_dial=values["dial"], names=values["names"].split("\n"), fixes=values["fixes"],
                )
        except (generated.SettingsError, naming.NamingError) as exc:
            return None, str(exc), []
        if settings.fix_problems:
            problems = ["Corrections, line {line}: {text}".format(line=p.line, text=p.text)
                        for p in settings.fix_problems]
            reason = plural("{n} unreadable correction: nothing was saved.",
                            "{n} unreadable corrections: nothing was saved.", len(problems))
            return settings, reason.format(n=len(problems)), problems
        return settings, None, []

    def _gen_preview(self, kind: str, number: str, source_id: int | None, settings, catalog) -> dict:
        """What the source would give, exactly as the directory's phones would list it
        once saved (merged with the other sources, in their order). In a worker thread."""
        cfg = self.state.cfg
        build = generated.build_lines if kind == "cucm_lines" else generated.build_users
        built = build(settings, catalog, cfg.general.default_region, dial_format=cfg.phones.dial_format,
                      outside_prefix=cfg.phones.outside_prefix)
        headers = ("DN", "Partition", "Named After") if kind == "cucm_lines" else (
            "User", "Number Taken From", "Named After")
        empty = {"rows": [], "total": 0, "named_elsewhere": 0, "headers": headers, "kind": kind}
        if built.contacts is None:
            return {**empty, "error": built.error, "notes": [], "counts": {}}
        store = self.state.store
        stored = store.source(source_id) if source_id else None
        if not built.contacts and stored is not None and stored.contacts:  # what the save will do (State.sync_source)
            error = plural(
                "This definition gives no entry: when saved, the {n} current entry would be kept and the source "
                "flagged as in error. To empty it, delete it.",
                "This definition gives no entry: when saved, the {n} current entries would be kept and the source "
                "flagged as in error. To empty it, delete it.", stored.contacts,
            ).format(n=stored.contacts)
            return {**empty, "error": error, "notes": built.notes, "counts": dict(built.counts)}
        mine = source_id or 0
        others = store.directory_rows(number)
        merged, placed = [], False
        for s in store.sources(number):
            if s.id == mine:
                merged += [(c, mine, s.label) for c in built.contacts]
                placed = True
            else:
                merged += [row for row in others if row[1] == s.id]
        if not placed:  # a new source goes last
            merged += [(c, mine, "(this source)") for c in built.contacts]
        entries = [r for r in page_rows(
            merged, sort=store.directory_sort(number), kind_names=kind_names("en"),
            dial_format=cfg.phones.dial_format, outside_prefix=cfg.phones.outside_prefix,
            region=cfg.general.default_region,
        ) if any(sid == mine for sid, _label in r.sources)]
        # Each row's details: the entry's own (two DNs may dial the same number), else
        # those of this source's first entry with its number (the one another source names).
        named = {"dn": "its DN (template without a value)", "userid": "its User ID (template without a value)",
                 "fix": "a correction"}
        none = generated.NONE_PARTITION
        mine_of, first_of = {}, {}
        for row in built.rows:
            if kind == "cucm_lines":
                where = (row.dn, row.partition or none, named.get(row.named_by) or row.device or "no device")
            else:
                where = (row.userid, row.origin, named.get(row.named_by) or row.ldap or "local user")
            mine_of[id(row.contact)] = where
            first_of.setdefault(row.contact.number, where)
        rows = []
        for r in entries[:PREVIEW_ROWS]:
            c = r.contact
            where = mine_of.get(id(c))
            if where is None:  # named by a source placed before
                first, second, _named = (first_of.get(c.number) if c else None) or ("", "", "")
                where = (first, second, "the source “{name}”, placed before".format(name=r.sources[0][1]))
            rows.append((r, where))
        return {
            **empty, "error": None, "total": len(entries), "notes": built.notes, "counts": dict(built.counts),
            "named_elsewhere": sum(1 for r in entries if r.sources[0][0] != mine), "rows": rows,
        }

    def _log_personal(self, session: Session, source_id: int, number: str, settings, before: dict | None) -> None:
        """Who switched on personal numbers (“Mobile Number”, “Home Number”) in a source."""
        personal = getattr(settings, "personal", ())
        was = {n for n in (before or {}).get("numbers", []) if n in generated.PERSONAL} if before else set()
        added = [n for n in personal if n not in was]
        if added:
            log.warning("%s switched on personal numbers (%s) in source %d of %s: readable on every phone that opens "
                        "this directory", session.userid, ", ".join(added), source_id, number)

    async def _gen_new(self, kind: str, session: Session, number: str, form, page) -> Response:
        """“Add a New Source” of a generated kind: “Preview”, or “Save”."""
        name = clean_text(str(form.get("name") or ""))[:SOURCE_NAME_MAX]
        values = _gen_values(kind, form)
        settings, error, problems = self._gen_settings(kind, values)
        catalog = await self._gen_catalog(session, kind)
        if form.get("action") == "preview" or error:
            preview = None
            if settings is not None and catalog is not None:
                preview = await asyncio.to_thread(self._gen_preview, kind, number, None, settings, catalog)
            return page(400 if error else 200, name, error,
                        gen=self._gen_context(kind, number, values, catalog=catalog, error=error, problems=problems,
                                              preview=preview))
        if not session.use_form(str(form.get("form") or "")):  # sent twice: saved once
            return self._redirect(self._path(number))
        name = name or SOURCE_KINDS[kind]
        try:
            source_id = await asyncio.to_thread(
                self.state.store.add_source, number, kind, name, owner=session.userid, settings=settings.to_json(),
            )
        except StoreError as exc:  # an additional directory deleted meanwhile
            return self._gone(session, number, exc)
        log.info("%s added “%s” source %d %r to %s: %s", session.userid, SOURCE_KINDS[kind], source_id, name, number,
                 json.dumps(settings.to_json(), ensure_ascii=False))
        self._log_personal(session, source_id, number, settings, None)
        await self._gen_fill(session, source_id, catalog, ADD)
        return self._redirect(f"/src/{source_id}")

    async def _gen_fill(self, session: Session, source_id: int, catalog, action: str = UPDATE) -> None:
        """Compute a generated source now (from the catalog just read), and say so, after CUCM's
        line for the `action` that saved it (ADD or UPDATE)."""
        source = await asyncio.to_thread(self.state.store.source, source_id)
        if source is None:
            return
        if catalog is None:
            self.state.wake_sources()
            succeeded(session.flash, action, "Source saved: it will be filled at the next reading of CUCM.",
                      kind="warning")
            return
        await asyncio.to_thread(self.state.sync_source, source, catalog)
        source = await asyncio.to_thread(self.state.store.source, source_id)
        if source is None:
            return
        if source.status == "error":
            succeeded(session.flash, action, "Source saved, but it is in error. {message}".format(
                message=source.message), kind="error")
        else:
            succeeded(session.flash, action, _source_saved(source.label, source.contacts))

    async def _gen_save(self, session: Session, source: SourceRow, form) -> Response:
        """“Save” (or “Preview”) on a generated source's page. A source another
        admin saved meanwhile is not overwritten unseen (its revision)."""
        kind = source.kind
        back = f"/src/{source.id}"
        name = clean_text(str(form.get("name") or ""))[:SOURCE_NAME_MAX]
        values = _gen_values(kind, form)
        settings, error, problems = self._gen_settings(kind, values)
        field = str(form.get("revision") or "")
        revision = int(field) if ID_RE.match(field) else -1
        catalog = await self._gen_catalog(session, kind)
        if form.get("action") == "preview" or error or not name:
            if not name and not error:
                error = "Give the source a name. Nothing was saved."
            preview = None
            if settings is not None and catalog is not None:
                preview = await asyncio.to_thread(self._gen_preview, kind, source.number, source.id, settings, catalog)
            context = self._gen_context(kind, source.number, values, catalog=catalog, source_id=source.id, error=error,
                                        problems=problems, preview=preview)
            if error:
                session.flash.append(("error", error))
            return await self._source_view(session, source, 400 if error else 200, name=name, revision=revision,
                                           gen=context)
        if not session.use_form(str(form.get("form") or "")):  # sent twice: saved once
            return self._redirect(back)
        try:
            await asyncio.to_thread(
                self.state.store.update_source, source.id, settings=settings.to_json(), contacts=None,
                revision=revision, label=name, by=session.userid,
            )
        except SourceChanged as exc:
            fresh = await asyncio.to_thread(self.state.store.source, source.id)
            if fresh is None:
                session.flash.append(("error", SOURCE_GONE))
                return self._redirect(self._back(source.number))
            session.flash.append(("error", (
                "This source was changed meanwhile by {who}: nothing was saved. The form keeps your choices; “Save” "
                "will replace their version with yours."
            ).format(who=exc.by or ANOTHER_ADMIN)))
            rev = fresh.settings.get("rev", 0)
            context = self._gen_context(kind, source.number, values, catalog=catalog, source_id=source.id)
            return await self._source_view(session, fresh, 409, name=name, revision=rev if isinstance(rev, int) else 0,
                                           gen=context)
        except StoreError as exc:  # gone meanwhile
            log.warning("%s could not change source %d: %s", session.userid, source.id, exc)
            session.flash.append(("error", SOURCE_GONE))
            return self._redirect(self._back(source.number))
        log.info("%s changed “%s” source %d of %s: %r, %s", session.userid, SOURCE_KINDS[kind], source.id,
                 source.number, name, json.dumps(settings.to_json(), ensure_ascii=False))
        self._log_personal(session, source.id, source.number, settings, source.settings)
        await self._gen_fill(session, source.id, catalog)
        return self._redirect(back)

    async def source_refresh(self, request: Request) -> Response:
        """“Read CUCM Again” on a generated source's page: the sources job runs now (at
        most once a minute); “Read Stalwart Again” on a “Stalwart Address Book” source's page:
        its server's job."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        back = f"/src/{source.id}"
        form, refused = await self._form(request, session, max_files=0, max_fields=6, back=back)
        if refused is not None:
            return refused
        if source.kind == STALWART_KIND:
            session.flash.append(self._wake_stalwart(source))
        elif self.state.wake_sources():
            session.flash.append(("info", "CUCM is being read again now: refresh the page in a few seconds."))
        else:
            session.flash.append(("info", "CUCM was read again less than a minute ago: try again in a moment."))
        return self._redirect(back)

    async def source_delete(self, request: Request) -> Response:
        """The source page's "Delete", after a question (here a page), as CUCM's Delete."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        form, refused = await self._form(request, session, max_files=0, max_fields=6, back=f"/src/{source.id}")
        if refused is not None:
            return refused
        if form.get("confirm") != "1":
            labels = await asyncio.to_thread(self.state.store.labels)
            return self._render(
                "confirm.html",
                session,
                title="Source Configuration",
                source=source,
                number=source.number,
                **_kind_of(source.number, labels.get(source.number)),
            )
        await asyncio.to_thread(self.state.store.remove_source, source.id)
        log.info("%s removed source %d (%s) from %s", session.userid, source.id, source.label, source.number)
        succeeded(session.flash, DELETE, "Source “{name}” deleted.".format(name=source.label))
        return self._redirect(self._path(source.number))

    # ----- “Stalwart Address Book”: a book its owner shares with Cisco PDM, read-only --------

    def _any_server(self) -> bool:
        """At least one Stalwart server, as the service follows them (“Stalwart Servers”):
        “Stalwart Address Books” and the “Stalwart Address Book” sources need one."""
        sync = self.state.stalwart
        return sync is not None and bool(sync.servers)

    def _no_server(self, session: Session) -> Response:
        """“Stalwart Address Books” without a server: where to add one."""
        return self._render("notfound.html", session, 404, title="Stalwart Address Books", list_target="servers",
                            missing=NO_STALWART, link=(SERVERS_PATH, "System > Stalwart Servers"),
                            help_topic="stalwart-books")

    def _source_kinds(self) -> dict[str, str]:
        """The kinds “Add a New Source” offers, as the page names them: “Stalwart Address Book”
        only with a Stalwart server."""
        kinds = dict(SOURCE_KINDS)
        if not self._any_server():
            del kinds[STALWART_KIND]
        return kinds

    def _server_of(self, source: SourceRow) -> ServerState | None:
        """The Stalwart server a “Stalwart Address Book” source reads (None: Cisco PDM has none of that name now)."""
        ref = book_ref(source.settings)
        sync = self.state.stalwart
        return sync.servers.get(ref.server) if sync is not None and ref is not None else None

    def _paused_text(self, server: ServerState) -> str:
        cfg = server.cfg
        return STALWART_PAUSED.format(name=cfg.name, user=cfg.user)

    def _book_context(self, source: SourceRow) -> dict[str, object]:
        """What a “Stalwart Address Book” source's page shows of its book: its server (no URL
        when Cisco PDM has no server of that name any more), its owner and its name as
        Stalwart last listed them (else the owner the source was added with, and no name)."""
        ref = book_ref(source.settings)
        server = self._server_of(source)
        owner, owner_name, name = (ref.owner if ref is not None else ""), "", None
        discovery = server.discovery if server is not None else None
        if discovery is not None:
            book = next((b for b in discovery.books if (b.account_id, b.book_id) == (ref.account, ref.book)), None)
            refused = next((r for r in discovery.refused if (r.account_id, r.book_id) == (ref.account, ref.book)), None)
            if book is not None:
                owner, owner_name, name = book.owner, book.owner_name, book.name
            elif refused is not None:
                owner, name = refused.owner, refused.book_name or None
        return {
            "server": ref.server if ref is not None else str(source.settings.get("server") or "?"),
            "url": server.cfg.url if server is not None else None,
            "owner": owner,
            "owner_name": owner_name,
            "name": name,
            "read_at": _epoch_iso(server.read_at) if server is not None else None,
            "every": max(1, round(server.cfg.refresh_seconds / 60)) if server is not None else 0,
            "paused": self._paused_text(server) if server is not None and server.paused else None,
        }

    def _wake_stalwart(self, source: SourceRow) -> tuple[str, str]:
        """“Read Stalwart Again”: the source's server's job runs now (at most once a minute)."""
        server = self._server_of(source)
        if server is None:
            ref = book_ref(source.settings)
            name = ref.server if ref is not None else str(source.settings.get("server") or "?")
            return "error", SERVER_UNCONFIGURED.format(name=name)
        if server.paused:  # woken, the job sends nothing while the pause holds (a new app password ends it)
            server.wake.set()
            return "warning", self._paused_text(server) + " " + (
                "If the pause was just lifted, the reading resumes now: refresh the page in a few seconds.")
        if self.state.stalwart.wake(server.cfg.name):
            return "info", "Stalwart is being read again now: refresh the page in a few seconds."
        return "info", "Stalwart was read again less than a minute ago: try again in a moment."

    async def _read_unread(self, session: Session) -> None:
        """Read now (within REFRESH_WAIT_SECONDS) the shared books of each server never read
        yet: a page about books must not stay empty until the job's first run ends."""
        sync = self.state.stalwart
        unread = [name for name, server in sync.servers.items() if server.discovery is None]
        if unread:  # discover() keeps its errors in ServerState.error: it never raises
            await self._bounded(session, asyncio.gather(*(sync.discover(name) for name in unread)), busy=BOOKS_BUSY)

    async def _book_choices(self, session: Session, chosen: str = "") -> dict[str, object]:
        """The books “Add a New Source” offers: every book shared read-only with Cisco PDM
        that Stalwart last listed, as "server|account|book" (JMAP ids and server names
        never hold a "|"), with what keeps a server's list from being complete."""
        await self._read_unread(session)
        options: list[tuple[str, str]] = []
        notes: list[str] = []
        every = 0
        for name, server in self.state.stalwart.servers.items():
            every = max(every, round(server.cfg.refresh_seconds / 60))
            if server.paused:
                notes.append(self._paused_text(server))
            elif server.error:
                text = ("The last reading of Stalwart “{name}” failed ({error}): its address books are those of "
                        "the previous reading." if server.discovery
                        else "The last reading of Stalwart “{name}” failed ({error}).")
                notes.append(text.format(name=name, error=server.error))
            if server.discovery is None:
                if not server.error and not server.paused:
                    notes.append("Stalwart “{name}” has not been read yet.".format(name=name))
                continue
            options += [(f"{b.server}|{b.account_id}|{b.book_id}", _book_text(b)) for b in server.discovery.books]
        return {"options": options, "chosen": chosen, "notes": notes, "every": max(1, every)}

    def _shared_book(self, server: str, account: str, book: str) -> SharedBook | None:
        """The book, if Stalwart listed it as shared read-only with Cisco PDM at its last read."""
        sync = self.state.stalwart
        state = sync.servers.get(server) if sync is not None else None
        if state is None or state.discovery is None:
            return None
        return next((b for b in state.discovery.books if (b.account_id, b.book_id) == (account, book)), None)

    async def _book_new(self, session: Session, number: str, form, page) -> Response:
        """“Add a New Source” of the kind “Stalwart Address Book”: the book chosen in the list,
        read at once (within REFRESH_WAIT_SECONDS; it goes on if Stalwart takes longer)."""
        name = clean_text(str(form.get("name") or ""))[:SOURCE_NAME_MAX]
        choice = str(form.get("book") or "")
        parts = choice.split("|")
        book = self._shared_book(*parts) if len(parts) == 3 else None
        if book is None:
            error = f"{BOOK_GONE} {SEE_BOOKS}" if choice else "Choose the source's address book."
            return page(400, name, error, books=await self._book_choices(session, choice))
        if not session.use_form(str(form.get("form") or "")):  # sent twice: added once
            return self._redirect(self._path(number))
        name = name or book.name[:SOURCE_NAME_MAX]
        try:
            source_id = await self._add_book(session, number, book, name)
        except StoreError as exc:  # an additional directory deleted meanwhile
            return self._gone(session, number, exc)
        mark = len(session.flash)
        source = await self._fill_book(session, source_id)
        if source is not None and source.status == "error":
            session.flash.insert(mark, ("error", "Source saved, but it is in error. {message}".format(
                message=source.message)))
        elif source is not None:
            session.flash.insert(mark, ("ok", _source_added(source.label, source.contacts)))
        succeeded(session.flash, ADD)  # first: the source is added, whatever its reading said
        return self._redirect(f"/src/{source_id}")

    async def _add_book(self, session: Session, number: str, book: SharedBook, name: str) -> int:
        """Add a book as a source of `number` (empty: _fill_book reads it). Raises StoreError
        if the directory went meanwhile. Logged without anything of the book's contents."""
        settings = book_settings(book.server, book.account_id, book.book_id, book.owner)
        source_id = await asyncio.to_thread(
            self.state.store.add_source, number, STALWART_KIND, name, owner=session.userid, settings=settings,
        )
        log.info("%s added “Stalwart Address Book” source %d to %s: server %s, account %s, book %s", session.userid,
                 source_id, number, book.server, book.account_id, book.book_id)
        return source_id

    async def _fill_book(self, session: Session, source_id: int) -> SourceRow | None:
        """Read a new “Stalwart Address Book” source now, within REFRESH_WAIT_SECONDS. Returns it as
        stored then; None when Stalwart cannot be read now (the Status box says so, and the
        job fills it later) or answers later (the read goes on; its messages show on a
        later page)."""
        sync = self.state.stalwart

        async def fill() -> SourceRow | None:
            try:
                await sync.fill(source_id)
            except Exception as exc:  # the source keeps saying why (sync._keep_all)
                reason = (str(exc) or type(exc).__name__)[:300]
                log.warning("%s: source %d: reading its Stalwart book failed: %s", session.userid, source_id, reason)
                session.flash.append(("warning", BOOK_LATER.format(reason=reason)))
                return None
            return await asyncio.to_thread(self.state.store.source, source_id)

        return await self._bounded(session, fill(), busy=BOOK_BUSY)

    # ----- additional directories ----------------------------------------

    async def shared_home(self, request: Request) -> Response:
        """Find and List of the additional directories."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        rows = [
            {
                "key": r.number, "path": self._path(r.number), "label": r.label or "", "sources": r.sources,
                "contacts": r.contacts, "cucm": self._cucm_summary(r.number),
            }
            for r in await asyncio.to_thread(self.state.store.shared_directories)
        ]
        found = findlist.listing(request.query_params, session.lists, "shared", path="/s/", fields=SHARED_FIELDS,
                                 default_field="label", sorts=SHARED_SORTS, default_sort="label")
        return self._render(
            "shared.html",
            session,
            title="Find and List Additional Directories",
            rows=found.show(rows, lambda r: matches([r[found.field]], found.op, found.query), SHARED_SORTS),
            listing=found,
            fields=SHARED_FIELDS,
            ops=SEARCH_OPS,
            max_shared=MAX_SHARED,
        )

    async def shared_new(self, request: Request) -> Response:
        """"Add New": a page with the name only; "Save" creates the directory."""
        session, refused = await self._guard(request, post=request.method == "POST")
        if refused is not None:
            return refused

        def page(status: int = 200, label: str = "", error: str | None = None) -> Response:
            return self._render(
                "shared_new.html",
                session,
                status,
                title="Additional Directory Configuration",
                label=label,
                label_max=SHARED_LABEL_MAX,
                error=error,
            )

        if request.method == "GET":
            return page()
        form = await request.form(max_files=0, max_fields=4, max_part_size=4096)
        if not session.check_csrf(str(form.get("csrf") or "")):
            return self._refuse(403, "Form refused (expired page): reload the page and try again.")
        if not session.use_form(str(form.get("form") or "")):
            log.info("%s sent an already used form for a new additional directory", session.userid)
            return self._redirect("/s/")
        label = clean_text(str(form.get("label") or ""))
        store = self.state.store
        existing = await asyncio.to_thread(store.shared_directories)
        if len(existing) >= MAX_SHARED:
            return page(400, label, ("There are already {max} additional directories: that is the limit. Delete one to "
                                     "create another.").format(max=MAX_SHARED))
        problem = shared_label_problem(label, [r.label or "" for r in existing])
        if problem:
            return page(400, label[: SHARED_LABEL_MAX * 2], SHARED_LABEL_ERRORS[problem].format(max=SHARED_LABEL_MAX))
        try:
            key = await asyncio.to_thread(store.add_shared, label)
        except StoreError as exc:  # changed meanwhile (another editor)
            log.warning("%s could not add additional directory %r: %s", session.userid, label, exc)
            return page(409, label, "The directory could not be created: reload the list and try again.")
        log.info("%s created additional directory %s %r", session.userid, key, label)
        succeeded(session.flash, ADD, "To show it on phones, create the phone service in CUCM with the URL below "
                                      "(“CUCM Service”), then subscribe the phones to it.")
        return self._redirect(self._path(key))

    async def delete_directory(self, request: Request) -> Response:
        """The toolbar's "Delete": as CUCM's Delete, after a question (here a page).
        An additional directory, or a line directory that no line of CUCM carries
        any more (one a line still carries would only come back: remove its sources instead)."""
        session, key, form, refused = await self._action(request)
        if refused is not None:
            return refused
        shared = is_shared(key)
        store = self.state.store
        row = next((r for r in await asyncio.to_thread(store.directories) if r.number == key), None)
        if row is None:  # a line's number with nothing stored: nothing to delete
            return await self._not_found(session, request)
        carried = None if self.state.inventory is None else self.state.inventory.carries(key)
        if not shared and carried is not False:  # deleted only when no line carries it, for sure
            session.flash.append(
                ("error", "A CUCM line still carries this number: its directory cannot be deleted. Delete its "
                          "sources instead.")
                if carried
                else ("error", "Cisco PDM cannot check for now that no CUCM line carries this number: nothing was "
                               "deleted.")
            )
            return self._redirect(self._path(key))
        # The CUCM services that open it (None: CUCM not read yet), and those that opened it
        # and still have subscriptions that do (an older URL copy).
        published: tuple[PhoneService, ...] | None = ()
        moved: tuple[PhoneService, ...] = ()
        if shared:
            services = self.state.services
            published = None if services is None else services.services(key)
            moved = () if services is None else tuple(s for s in services.related(key) if s.key != key)
        if form.get("confirm") != "1":
            return self._render(
                "confirm_delete.html",
                session,
                title="Additional Directory Configuration" if shared else "Directory Configuration",
                number=key,
                path=self._path(key),
                row=row,
                shared=shared,
                published=published,
                moved=moved,
                can_write=self.state.axl is not None,
                subscriptions={s.uuid: len(services.subscriptions_of(s.uuid)) for s in published or ()} if shared else {},
            )
        if shared:
            label = row.label or key
            wanted = form.get("cucm") == "1"

            async def finish() -> bool:
                # Under the write lock: a publish still running ends first, and none can start
                # for this directory meanwhile (publish() checks it still exists).
                async with self.state.cucm_write_lock:
                    if wanted and not await self._remove_services(session, key, label):
                        return False  # its services first: if CUCM refuses, nothing is deleted
                    await asyncio.to_thread(store.remove_shared, key)
                    log.info("%s deleted additional directory %s %r (%d contacts)", session.userid, key, row.label,
                             row.contacts)
                    services = self.state.services  # read again by a publish or removal that just ended
                    left = None if services is None else services.services(key)
                    gone = TEXTS["en"]["gone_title"]  # what those phones show (in English)
                    deleted = "Additional directory “{name}” deleted.".format(name=row.label)
                    if wanted:
                        text = "Additional directory “{name}” and its CUCM service deleted.".format(
                            name=row.label) + " " + SUBSCRIBED_RESTART
                    elif left:
                        names = ", ".join(_quoted(s.name) for s in left)
                        text = deleted + " " + (
                            "Also delete its service {services} in CUCM (Device > Device Settings > Phone Services), "
                            "then Apply Config: the phones that still show it get “{gone}”."
                        ).format(services=names, gone=gone)
                    elif left is None:  # CUCM not read yet: it may have one
                        text = deleted + " " + (
                            "If it has a service in CUCM, delete it too: the phones that still show it get “{gone}”."
                        ).format(gone=gone)
                    else:
                        text = deleted
                    succeeded(session.flash, DELETE, text)
                    return True

            done = await self._bounded(
                session, finish(),
                busy="CUCM is not answering yet: the deletion goes on (its CUCM service, then the directory). "
                     "Refresh the list in a moment to see its result.",
            )
            if done is False:
                return self._redirect(self._path(key))
            return self._redirect("/s/")
        await asyncio.to_thread(store.remove_directory, key)
        log.info("%s deleted the directory of %s, a number no line carries (%d contacts)", session.userid, key, row.contacts)
        succeeded(session.flash, DELETE, "Directory of {number} deleted.".format(number=key))
        return self._redirect("/n/")

    # ----- “Stalwart Address Books”: the books shared with Cisco PDM -----------

    async def stalwart_books(self, request: Request) -> Response:
        """“Stalwart Address Books”, read-only: each Stalwart server, the books shared with
        Cisco PDM (with the sources that read them), those it does not read and why, the
        owners Stalwart could not list, and how an owner shares one. Nothing of CUCM."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        if not self._any_server():
            return self._no_server(session)
        sync = self.state.stalwart
        await self._read_unread(session)
        store = self.state.store
        labels = await asyncio.to_thread(store.labels)
        used: dict[tuple[str, str, str], list[dict]] = {}
        for source in await asyncio.to_thread(store.stalwart_sources):
            ref = book_ref(source.settings)
            if ref is not None:
                kind = _kind_of(source.number, labels.get(source.number))
                used.setdefault((ref.server, ref.account, ref.book), []).append(
                    {"id": source.id, "label": source.label, "directory": kind["directory_name"],
                     "path": self._path(source.number), "contacts": source.contacts, "status": source.status})
        servers = [self._server_context(server, used) for server in sync.servers.values()]
        return self._render(
            "stalwart.html",
            session,
            title="Stalwart Address Books",
            servers=servers,
            books=sum(len(s["books"]) for s in servers),
        )

    def _server_context(self, server: ServerState, used: dict) -> dict[str, object]:
        """One server on “Stalwart Address Books”: its state, its readable books (each with the
        sources that read it), and what it does not read."""
        discovery = server.discovery
        name = server.cfg.name
        books = [{"book": book, "used": used.get(book.key, [])}
                 for book in (discovery.books if discovery is not None else ())]
        owners = {b.account_id: b.owner for b in discovery.books} if discovery is not None else {}
        owners.update({r.account_id: r.owner for r in discovery.refused} if discovery is not None else {})
        return {
            "name": name,
            "page": f"{SERVERS_PATH}/{name}",  # its settings (“Stalwart Servers”)
            "url": server.cfg.url,
            "account": discovery.own_name if discovery is not None else server.cfg.user,
            "read_at": _epoch_iso(server.read_at),
            "error": server.error,
            "paused": self._paused_text(server) if server.paused else None,
            "read": discovery is not None,
            "books": books,
            "refused": list(discovery.refused) if discovery is not None else [],
            "unknown": [(owners.get(a, a), why) for a, why in discovery.unknown.items()] if discovery is not None else [],
            "notes": list(discovery.notes) if discovery is not None else [],
        }

    async def stalwart_refresh(self, request: Request) -> Response:
        """“Refresh” on “Stalwart Address Books”: read the books shared with Cisco PDM again now
        (each server at most once every few seconds; read-only)."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        if not self._any_server():
            return self._no_server(session)
        sync = self.state.stalwart
        form, refused = await self._form(request, session, max_files=0, max_fields=4, back="/stalwart")
        if refused is not None:
            return refused
        names = list(sync.servers)
        was_paused = {name for name, server in sync.servers.items() if server.paused}
        done = await self._bounded(session, asyncio.gather(*(sync.discover(n) for n in names)), busy=BOOKS_BUSY)
        if done is None:
            return self._redirect("/stalwart")
        for name in names:
            server = sync.servers.get(name)
            if server is None:  # deleted on its page meanwhile
                session.flash.append(("info", "The Stalwart server “{name}” was deleted meanwhile.".format(
                    name=name)))
                continue
            if name in was_paused and not server.paused:  # the pause was lifted: read the sources now
                server.wake.set()
            if server.paused:
                session.flash.append(("warning", self._paused_text(server)))
            elif server.error:
                session.flash.append(("error", "The reading of Stalwart “{name}” failed: {error}".format(
                    name=name, error=server.error)))
            elif server.discovery is not None:
                count = len(server.discovery.books)
                session.flash.append(("ok", plural(
                    "Stalwart “{name}” read again: {n} address book shared with Cisco PDM read-only.",
                    "Stalwart “{name}” read again: {n} address books shared with Cisco PDM read-only.", count,
                ).format(name=name, n=count)))
        return self._redirect("/stalwart")

    # ----- an additional directory's CUCM service: the admin site's writes to CUCM (the directory sync
    # job writes too, by itself once started: cucm/linejob.py, System > Directory Sync Jobs) ---

    def _cucm_unwritable(self, session: Session, key: str) -> bool:
        """Say why Cisco PDM cannot write the service now, if it cannot."""
        if self.state.axl is None:
            session.flash.append(("error", "Cisco PDM has no AXL access to CUCM: nothing was written."))
            return True
        if not self._service_url(key):
            session.flash.append(("error", "web.phone_base_url is not set: the phones would not reach Cisco PDM. "
                                           "Nothing was written."))
            return True
        return False

    async def _bounded(
        self, session: Session, work: Awaitable[object], busy: str | None = CUCM_BUSY,
        wait: float = REFRESH_WAIT_SECONDS,
    ) -> object | None:
        """Run a CUCM (or Stalwart) operation and wait for it within `wait` seconds (at most
        REFRESH_WAIT_SECONDS, under the proxy's timeout). One that takes longer goes on,
        never cut half-way: its messages then show on a later page, and `busy` (None: the caller
        says it) now. Returns its result, None if still running."""
        task = asyncio.ensure_future(work)
        self._cucm_tasks.add(task)
        task.add_done_callback(self._cucm_tasks.discard)
        try:
            return await asyncio.wait_for(asyncio.shield(task), min(wait, REFRESH_WAIT_SECONDS))
        except TimeoutError:
            if busy:
                session.flash.append(("warning", busy))
            return None

    @staticmethod
    def _left(started: float) -> float:
        """What a page that started waiting at `started` (monotonic) may still wait: two
        reads in one request (a Stalwart server applied, then its connection tested) share
        REFRESH_WAIT_SECONDS."""
        return max(1.0, REFRESH_WAIT_SECONDS - (time.monotonic() - started))

    async def _fresh_services(self, session: Session) -> PhoneServices | None:
        """CUCM's services read right now (before a write: what an admin may have changed
        in CUCM meanwhile counts). None, with the reason, if CUCM cannot be read."""
        try:
            return await self.state.load_services()
        except Exception as exc:
            session.flash.append(("error", "Cisco PDM cannot read CUCM ({error}): nothing was written.".format(
                error=str(exc) or type(exc).__name__)))
            return None

    async def _read_after_write(self) -> None:
        try:
            await self.state.load_services()
        except Exception as exc:  # the page says how old its data is; the job reads again
            log.warning("services: reading them after a write to CUCM failed: %s", exc)

    def _write_failed(self, session: Session, exc: Exception, what: str) -> None:
        """What to tell the admin when a write to CUCM failed, or may have. `what`: the
        operation, a key of NOT_DONE and MAYBE_DONE."""
        user = self.state.cfg.cucm.api_user
        if isinstance(exc, soap.CucmForbidden):
            text = ("CUCM refuses to write for the account {user}: it needs the role “Standard AXL API "
                    "Access”.").format(user=user) + " " + NOT_DONE[what]
        elif isinstance(exc, soap.CucmAuthError):
            text = "CUCM refuses the password of the account {user}:".format(user=user) + " " + NOT_DONE[what]
        elif isinstance(exc, soap.CucmFault):
            text = "CUCM refused: {error}.".format(error=exc) + " " + NOT_DONE[what]
        else:  # no answer, or an unexpected one: the write may have happened
            text = MAYBE_DONE[what].format(error=str(exc) or type(exc).__name__)
        session.flash.append(("error", text))

    def _service_changes(self, service: PhoneService, key: str, name: str, enabled: bool):
        """What “Update in CUCM” changes: the name and enabled state the admin
        chose; Cisco PDM's URL, type and category. Returns (AXL fields, [(what, old, new)])."""
        url = self._service_url(key)
        fields: dict[str, str] = {}
        shown: list[tuple[str, str, str]] = []
        if name != service.name:
            fields["newServiceName"] = name
            shown.append(("Service Name", service.name, name))
        ascii_name = ascii_service_name(name)
        if name != service.name and ascii_name != (service.ascii_name or ""):  # with the name only
            fields["asciiServiceName"] = ascii_name
            shown.append(("ASCII Service Name", service.ascii_name or "", ascii_name))
        if service.url != url:
            fields["serviceUrl"] = url
            shown.append(("Service URL", service.url or "", url))
        if service.secure_url not in (None, url):
            fields["secureServiceUrl"] = url
            shown.append(("Secure-Service URL", service.secure_url, url))
        if not service.xml:
            fields["serviceCategory"] = "XML Service"
            shown.append(("Service Category", "other", "XML Service"))
        if not service.directories:
            fields["serviceType"] = "Directories"
            shown.append(("Service Type", "other", "Directories"))
        if enabled != service.enabled:
            fields["enabled"] = "true" if enabled else "false"
            shown.append(("Enable", "Yes" if service.enabled else "No", "Yes" if enabled else "No"))
        return fields, shown

    @staticmethod
    def _changed_since(service: PhoneService, form) -> bool:
        """The admin's form was built from another name or state than CUCM has now
        (changed in CUCM Administration since): writing it would undo that unseen."""
        return service.name != str(form.get("was_name") or "") or service.enabled != (form.get("was_enabled") == "1")

    async def _directory_exists(self, key: str) -> bool:
        return key in await asyncio.to_thread(self.state.store.labels)

    def _own_service(self, services: PhoneServices | None, uuid: str, key: str) -> PhoneService | None:
        """The service a form names, if it still opens this directory."""
        service = services.service(uuid) if services is not None and uuid else None
        return service if service is not None and service.key == key else None

    async def cucm_publish(self, request: Request) -> Response:
        """“Publish to CUCM”: create the directory's IP Phone Service (after a question)."""
        session, key, form, refused = await self._action(request, max_fields=10)
        if refused is not None:
            return refused
        back = self._path(key)
        name = clean_text(str(form.get("name") or ""))
        everywhere = form.get("everywhere") == "1"
        problem = service_name_problem(name)
        if problem is not None:
            session.flash.append(("error", SERVICE_NAME_ERRORS[problem].format(max=SERVICE_NAME_MAX)))
            return self._redirect(back)
        if self._cucm_unwritable(session, key):
            return self._redirect(back)
        url = self._service_url(key)
        if form.get("confirm") != "1":
            label = (await asyncio.to_thread(self.state.store.labels)).get(key) or key
            return self._render(
                "confirm_cucm.html",
                session,
                title="Additional Directory Configuration",
                path=back,
                action="publish",
                label=label,
                fields={"name": name, "everywhere": "1" if everywhere else ""},
                facts=[
                    ("Service Name", name), ("ASCII Service Name", ascii_service_name(name)),
                    ("Service Description", service_description(key)), ("Service URL", url),
                    ("Service Category", "XML Service"), ("Service Type", "Directories"), ("Enable", "Yes"),
                    ("Enterprise Subscription", "Yes: on all phones" if everywhere
                     else "No: on the phones you subscribe to it in CUCM"),
                ],
                warning="Cisco PDM is going to create this phone service in CUCM." + " " + (
                    "It will be on all phones, after Apply Config or a restart; this choice cannot change later (the "
                    "service would have to be deleted and created again)." if everywhere else
                    "Then subscribe the wanted phones (and the Extension Mobility profiles) to it in CUCM. “On all "
                    "phones” can no longer be chosen."),
                button="Publish to CUCM",
            )

        async def publish() -> None:
            async with self.state.cucm_write_lock:
                if not await self._directory_exists(key):
                    session.flash.append(("error", DIRECTORY_GONE))
                    return
                services = await self._fresh_services(session)
                if services is None:
                    return
                existing = services.services(key)
                if existing:
                    names = ", ".join(_quoted(s.name) for s in existing)
                    session.flash.append(("error", ("This directory is already published in CUCM (service "
                                                    "{services}): nothing was written.").format(services=names)))
                    return
                try:
                    uuid = await self.state.axl.add_phone_service(
                        name=name, ascii_name=ascii_service_name(name), description=service_description(key),
                        url=url, enterprise=everywhere,
                    )
                except Exception as exc:
                    log.warning("%s could not publish additional directory %s in CUCM: %s", session.userid, key, exc)
                    self._write_failed(session, exc, "publish")
                else:
                    log.info("%s published additional directory %s in CUCM: service %r (%s)%s", session.userid, key,
                             name, uuid, ", Enterprise Subscription" if everywhere else "")
                    succeeded(session.flash, ADD, "Service “{name}” created in CUCM.".format(name=name) + " " + (
                        "The phones will show it after Apply Config or a restart." if everywhere else
                        "Now subscribe the wanted phones to it in CUCM, then Apply Config."))
                finally:
                    await self._read_after_write()

        await self._bounded(session, publish())
        return self._redirect(back)

    async def cucm_update(self, request: Request) -> Response:
        """“Update in CUCM”: the service's name and enabled state, and Cisco PDM's
        URL, type and category (after a question showing each change)."""
        session, key, form, refused = await self._action(request, max_fields=10)
        if refused is not None:
            return refused
        back = self._path(key)
        uuid = normalize_uuid(str(form.get("uuid") or ""))
        name = clean_text(str(form.get("name") or ""))
        enabled = form.get("enabled") == "1"
        problem = service_name_problem(name)
        if problem is not None:
            session.flash.append(("error", SERVICE_NAME_ERRORS[problem].format(max=SERVICE_NAME_MAX)))
            return self._redirect(back)
        if self._cucm_unwritable(session, key):
            return self._redirect(back)
        if form.get("confirm") != "1":  # the question shows CUCM as it is now
            services = await self._bounded(session, self._fresh_services(session))
            if services is None:
                return self._redirect(back)
        else:
            services = self.state.services
        service = self._own_service(services, uuid, key)
        if service is None:
            session.flash.append(("error", SERVICE_GONE))
            return self._redirect(back)
        if self._changed_since(service, form):
            session.flash.append(("error", CUCM_CHANGED))
            return self._redirect(back)
        fields, shown = self._service_changes(service, key, name, enabled)
        if not fields:
            succeeded(session.flash, UPDATE, "Nothing changed in CUCM.", kind="info")
            return self._redirect(back)
        if form.get("confirm") != "1":
            label = (await asyncio.to_thread(self.state.store.labels)).get(key) or key
            count = len(services.subscriptions_of(uuid))
            return self._render(
                "confirm_cucm.html",
                session,
                title="Additional Directory Configuration",
                path=back,
                action="update",
                label=label,
                fields={"uuid": uuid, "name": name, "enabled": "1" if enabled else "",
                        "was_name": service.name, "was_enabled": "1" if service.enabled else ""},
                facts=[(what, f"{old} → {new}") for what, old, new in shown],
                warning=("Cisco PDM is going to change the service “{name}” in CUCM.".format(name=service.name)
                         + (" " + plural(
                             "Its {n} subscription keeps its copy of the old name and the old URL: then click "
                             "“Update Subscriptions” on the service's page in CUCM.",
                             "Its {n} subscriptions keep their copy of the old name and the old URL: then click "
                             "“Update Subscriptions” on the service's page in CUCM.", count,
                         ).format(n=count) if count and any(f in fields for f in ("newServiceName", "serviceUrl"))
                            else "")),
                button="Update in CUCM",
            )

        async def update() -> None:
            async with self.state.cucm_write_lock:
                if not await self._directory_exists(key):
                    session.flash.append(("error", DIRECTORY_GONE))
                    return
                services = await self._fresh_services(session)
                if services is None:
                    return
                current = self._own_service(services, uuid, key)
                if current is None:
                    session.flash.append(("error", SERVICE_GONE))
                    return
                if self._changed_since(current, form):
                    session.flash.append(("error", CUCM_CHANGED))
                    return
                changes, _shown = self._service_changes(current, key, name, enabled)
                if not changes:
                    succeeded(session.flash, UPDATE, "Nothing changed in CUCM.", kind="info")
                    return
                try:
                    await self.state.axl.update_phone_service(uuid, changes)
                except Exception as exc:
                    log.warning("%s could not update CUCM service %s (%s): %s", session.userid, uuid, key, exc)
                    self._write_failed(session, exc, "update")
                else:
                    log.info("%s updated CUCM service %r (%s) of additional directory %s: %s", session.userid,
                             current.name, uuid, key, ", ".join(sorted(changes)))
                    text = "Service “{name}” updated in CUCM.".format(name=name)
                    if services.subscriptions_of(uuid) and ("newServiceName" in changes or "serviceUrl" in changes):
                        text += " " + "Click “Update Subscriptions” on its page in CUCM for its subscriptions."
                    succeeded(session.flash, UPDATE, text)
                finally:
                    await self._read_after_write()

        await self._bounded(session, update())
        return self._redirect(back)

    async def cucm_remove(self, request: Request) -> Response:
        """“Delete from CUCM”: delete the service, and with it its subscriptions (after a question)."""
        session, key, form, refused = await self._action(request, max_fields=10)
        if refused is not None:
            return refused
        back = self._path(key)
        uuid = normalize_uuid(str(form.get("uuid") or ""))
        if self._cucm_unwritable(session, key):
            return self._redirect(back)
        if form.get("confirm") != "1":  # the question counts the subscriptions as they are now
            services = await self._bounded(session, self._fresh_services(session))
            if services is None:
                return self._redirect(back)
            service = self._own_service(services, uuid, key)
            if service is None:
                session.flash.append(("error", SERVICE_GONE))
                return self._redirect(back)
            label = (await asyncio.to_thread(self.state.store.labels)).get(key) or key
            count = len(services.subscriptions_of(uuid))
            return self._render(
                "confirm_cucm.html",
                session,
                title="Additional Directory Configuration",
                path=back,
                action="remove",
                label=label,
                fields={"uuid": uuid, "count": str(count)},
                facts=[("Service Name", service.name), ("Service URL", service.url or ""),
                       ("Enterprise Subscription", "Yes" if service.enterprise else "No"),
                       ("Subscriptions", str(count))],
                warning=(
                    "Cisco PDM is going to delete the service “{name}” from CUCM; no phone is subscribed to it. The "
                    "directory stays in Cisco PDM." if count == 0 else plural(
                        "Cisco PDM is going to delete the service “{name}” from CUCM, with its {n} subscription: "
                        "CUCM restarts that phone at once, and it no longer lists the service. The directory stays "
                        "in Cisco PDM.",
                        "Cisco PDM is going to delete the service “{name}” from CUCM, with its {n} subscriptions: "
                        "CUCM restarts those phones at once, and they no longer list the service. The directory "
                        "stays in Cisco PDM.",
                        count,
                    )
                ).format(name=service.name, n=count),
                button="Delete from CUCM",
            )

        count_field = str(form.get("count") or "")
        confirmed = int(count_field) if count_field.isdigit() else 0

        async def remove() -> None:
            async with self.state.cucm_write_lock:
                services = await self._fresh_services(session)
                if services is None:
                    return
                current = self._own_service(services, uuid, key)
                if current is None:
                    session.flash.append(("error", SERVICE_GONE))
                    return
                count = len(services.subscriptions_of(uuid))
                if count > confirmed:  # subscribed since the question: they would go unseen
                    session.flash.append(("error", plural(
                        "This service now has {n} subscription, not {confirmed}: nothing was deleted. Check below, then "
                        "try again.",
                        "This service now has {n} subscriptions, not {confirmed}: nothing was deleted. Check below, "
                        "then try again.", count,
                    ).format(n=count, confirmed=confirmed)))
                    return
                try:
                    await self.state.axl.remove_phone_service(uuid)
                except Exception as exc:
                    log.warning("%s could not delete CUCM service %s (%s): %s", session.userid, uuid, key, exc)
                    self._write_failed(session, exc, "remove")
                else:
                    log.info("%s deleted CUCM service %r (%s) of additional directory %s, with %d subscription(s)",
                             session.userid, current.name, uuid, key, len(services.subscriptions_of(uuid)))
                    succeeded(session.flash, DELETE, "Service “{name}” deleted from CUCM.".format(name=current.name)
                              + " " + SUBSCRIBED_RESTART)
                finally:
                    await self._read_after_write()

        await self._bounded(session, remove())
        return self._redirect(back)

    async def _remove_services(self, session: Session, key: str, label: str) -> bool:
        """Delete the CUCM services that open an additional directory being deleted (the
        caller holds cucm_write_lock). True when none is left (then the directory may
        go); False, with the reason, if one stays."""
        services = await self._fresh_services(session)
        if services is None:
            session.flash.append(("error", "The directory was not deleted."))
            return False
        removed: list[str] = []
        try:
            for service in services.services(key):
                await self.state.axl.remove_phone_service(service.uuid)
                removed.append(service.name)
                log.info("%s deleted CUCM service %r (%s) with additional directory %s %r, with %d subscription(s)",
                         session.userid, service.name, service.uuid, key, label,
                         len(services.subscriptions_of(service.uuid)))
        except Exception as exc:
            log.warning("%s could not delete a CUCM service of %s: %s", session.userid, key, exc)
            self._write_failed(session, exc, "remove_service")
            if removed:
                names = ", ".join(_quoted(name) for name in removed)
                session.flash.append(("error", "Already deleted from CUCM: {services}.".format(services=names)))
            session.flash.append(("error", "The directory was not deleted."))
            return False
        finally:
            await self._read_after_write()
        return True

    async def cucm_refresh(self, request: Request) -> Response:
        """“Refresh” in an additional directory's “CUCM Service”: read CUCM's phone
        services and subscriptions again now (read-only)."""
        session, key, form, refused = await self._action(request)
        if refused is not None:
            return refused
        try:  # well within the proxy's timeout; the read goes on if it takes longer
            error = await asyncio.wait_for(asyncio.shield(self.state.reload_services()), REFRESH_WAIT_SECONDS)
        except TimeoutError:
            session.flash.append(
                ("warning", "CUCM is not answering yet: the reading goes on, refresh the page in a moment.")
            )
            return self._redirect(self._path(key))
        if error is not None:
            reason = str(error) or type(error).__name__
            session.flash.append(("error", "Reading CUCM's services failed: {reason}".format(reason=reason)))
        return self._redirect(self._path(key))

    # ----- system -----------------------------------------------------------

    async def admins(self, request: Request) -> Response:
        """“Administrators”: who may log in, as Cisco PDM last read it from CUCM.
        Read-only: CUCM's access control groups decide (see "cisco-pdm admins")."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        state = self.state
        age = state.admins_age()
        read_at = None if age is None else datetime.fromtimestamp(time.time() - age, UTC).isoformat()
        listed: list[Admin] = list(state.admins) if state.admins is not None else []
        found = findlist.listing(request.query_params, session.lists, "admins", path="/admins", fields=ADMIN_FIELDS,
                                 default_field="userid", sorts=ADMIN_SORTS, default_sort="userid")
        return self._render(
            "admins.html",
            session,
            title="Cisco PDM Administrators",
            admins=found.show(listed, lambda a: matches(_admin_values(a, found.field), found.op, found.query),
                              ADMIN_SORTS),
            listed=len(listed),
            listing=found,
            fields=ADMIN_FIELDS,
            ops=SEARCH_OPS,
            groups=state.cfg.web.admin_groups,
            users=state.cfg.web.admin_users,
            notes=[("warning", note) for note in (state.admins.notes if state.admins is not None else ())],
            read_at=read_at,
            api_user=state.cfg.cucm.api_user.casefold(),
            refresh=state.cfg.web.admin_refresh_seconds,
        )

    # ----- “Stalwart Servers”: the servers Cisco PDM reads, with their app passwords ---

    async def stalwart_servers(self, request: Request) -> Response:
        """“Stalwart Servers”: Find and List of the Stalwart servers Cisco PDM reads, with
        what the service last read from each and the sources that name it."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        sources = await self._sources_by_server()
        rows = []
        for row in await asyncio.to_thread(self.state.store.stalwart_servers):
            cfg = row.config
            rows.append({
                "name": cfg.name, "path": f"{SERVERS_PATH}/{cfg.name}", "url": cfg.url, "user": cfg.user,
                "every": _minutes(cfg.refresh_seconds), "read": self._server_read(cfg.name),
                "sources": len(sources.get(cfg.name, ())),
            })
        found = findlist.listing(request.query_params, session.lists, "servers", path=SERVERS_PATH,
                                 fields=SERVER_FIELDS, default_field="name", sorts=SERVER_SORTS, default_sort="name")
        return self._render(
            "stalwart_servers.html",
            session,
            title="Find and List Stalwart Servers",
            rows=found.show(rows, lambda r: matches([r[found.field]], found.op, found.query), SERVER_SORTS),
            listing=found,
            fields=SERVER_FIELDS,
            ops=SEARCH_OPS,
        )

    def _server_read(self, name: str) -> dict[str, object]:
        """What the service last read from a server: when, the error or the pause, Cisco PDM's
        account as Stalwart names it and how many books are shared with it (None: not read)."""
        sync = self.state.stalwart
        server = sync.servers.get(name) if sync is not None else None
        discovery = server.discovery if server is not None else None
        return {
            "read_at": _epoch_iso(server.read_at) if server is not None else None,
            "error": server.error if server is not None else None,
            "paused": self._paused_text(server) if server is not None and server.paused else None,
            "account": discovery.own_name if discovery is not None else None,
            "books": len(discovery.books) if discovery is not None else None,
        }

    async def _sources_by_server(self) -> dict[str, list[SourceRow]]:
        """The “Stalwart Address Book” sources by the server they name (as store.remove_stalwart_server finds them)."""
        by: dict[str, list[SourceRow]] = {}
        for source in await asyncio.to_thread(self.state.store.stalwart_sources):
            by.setdefault(str(source.settings.get("server") or ""), []).append(source)
        return by

    async def _server_sources(self, name: str) -> list[dict[str, object]]:
        """A server's “Stalwart Address Book” sources, with their directories: deleted with it."""
        store = self.state.store
        labels = await asyncio.to_thread(store.labels)
        sources = []
        for source in await asyncio.to_thread(store.stalwart_sources, name):
            kind = _kind_of(source.number, labels.get(source.number))
            sources.append({"id": source.id, "label": source.label, "directory": kind["directory_name"],
                            "path": self._path(source.number), "contacts": source.contacts, "status": source.status})
        return sources

    async def _server(self, request: Request) -> tuple[Session | None, StalwartServerRow | None, Response | None]:
        """The Stalwart server a /ui/stalwart/servers/<name> address names."""
        session, refused = await self._guard(request, post=request.method == "POST")
        if refused is not None:
            return None, None, refused
        row = await asyncio.to_thread(self.state.store.stalwart_server, request.path_params["name"])
        if row is None and request.method == "POST":
            # A form of a server page that is gone (deleted meanwhile, or the second click of a
            # double click on “Delete”): back to the list, not to a 404.
            form = await request.form(max_files=0, max_fields=10, max_part_size=4096)
            if session.check_csrf(str(form.get("csrf") or "")):
                if session.use_form(str(form.get("form") or "")):  # not a resent form: say why
                    session.flash.append(("error", SERVER_GONE))
                return session, None, self._redirect(SERVERS_PATH)
        if row is None:
            return session, None, self._render(
                "notfound.html", session, 404, title="Stalwart Server Configuration", list_target="servers",
                missing="This Stalwart server does not exist (or no longer exists).",
            )
        return session, row, None

    async def _server_view(
        self, session: Session, status: int = 200, *, row: StalwartServerRow | None,
        values: dict[str, str] | None = None, errors: dict[str, str] | None = None, revision: int | None = None,
        typed: bool = False, error: str | None = None,
    ) -> Response:
        """A Stalwart server's page (row None: “Add New”); after a refusal, with
        what was typed, but never the app password (`typed`: one was, to type again)."""
        errors = errors or {}
        name = row.config.name if row is not None else ""
        if not error and errors:
            error = plural("{n} value to correct (shown under the fields): nothing was saved.",
                           "{n} values to correct (shown under the fields): nothing was saved.",
                           len(errors)).format(n=len(errors))
        return self._render(
            "stalwart_server.html",
            session,
            status,
            title="Stalwart Server Configuration",
            new=row is None,
            row=row,
            path=f"{SERVERS_PATH}/{name}" if row is not None else f"{SERVERS_PATH}/new",
            values=values if values is not None else _values_of(row.config if row is not None else None),
            errors=errors,
            error=error,
            typed=typed,
            typed_note=PASSWORD_NOT_KEPT,
            every=_minutes(row.config.refresh_seconds) if row is not None else 0,
            revision=(row.rev if revision is None else revision) if row is not None else 0,
            read=self._server_read(name) if row is not None else None,
            sources=await self._server_sources(name) if row is not None else [],
            connected=self.state.stalwart is not None,  # this process reads Stalwart
            name_max=SERVER_NAME_MAX,
            url_max=SERVER_URL_MAX,
            user_max=SERVER_USER_MAX,
            refresh_min=STALWART_REFRESH_MIN // 60,
            refresh_max=STALWART_REFRESH_MAX // 60,
        )

    @staticmethod
    def _server_checks(
        values: dict[str, str], password: str, others: list[StalwartConfig], *, new: bool,
    ) -> tuple[StalwartConfig | None, dict[str, str]]:
        """A server's settings as typed, checked as config.stalwart_config does (against the
        other servers), and its app password (required for a new server; else empty keeps the
        stored one). (config, {}) when they can be saved; else (None, {field: what to correct})."""
        minutes = values["minutes"]
        seconds = int(minutes) * 60 if MINUTES_RE.fullmatch(minutes) else -1
        errors: dict[str, str] = {}
        cfg = None
        try:
            cfg = stalwart_config(values["name"], values["url"], values["user"], seconds, others=others)
        except StalwartProblem as problem:
            errors[problem.field] = _server_problem(problem, values, others)
        if new and values["name"] in SERVER_RESERVED and "name" not in errors:
            errors["name"] = SERVER_ERRORS["name_reserved"].format(name=values["name"])
        if password:
            try:
                check_app_password(password, "the app password typed")
            except SecretError:
                errors["password"] = SERVER_ERRORS["password"]
        elif new:
            errors["password"] = SERVER_ERRORS["password_missing"]
        return (None if errors else cfg), errors

    async def stalwart_server_new(self, request: Request) -> Response:
        """“Add New”: a server's name (fixed once added), its address, Cisco PDM's
        account there with its app password, and how often it is read. “Save” adds
        it; the service follows it at once, and the connection is tested."""
        session, refused = await self._guard(request, post=request.method == "POST")
        if refused is not None:
            return refused
        if request.method == "GET":
            return await self._server_view(session, row=None)
        form, refused = await self._form(request, session, max_files=0, max_fields=10, back=SERVERS_PATH,
                                         keep_token=True)
        if refused is not None:
            return refused
        started = time.monotonic()
        store = self.state.store
        values = _server_values(form)
        password = _typed_password(form)
        others = [r.config for r in await asyncio.to_thread(store.stalwart_servers)]
        cfg, errors = self._server_checks(values, password, others, new=True)
        if cfg is None:
            return await self._server_view(session, 400, row=None, values=values, errors=errors, typed=bool(password))
        if not session.use_form(str(form.get("form") or "")):  # sent twice (double click): added once
            return self._redirect(SERVERS_PATH)
        try:
            await asyncio.to_thread(store.add_stalwart_server, cfg, password, session.userid)
        except StoreError as exc:  # the same name or account, added meanwhile by another admin
            log.warning("%s could not add Stalwart server %s: %s", session.userid, cfg.name, exc)
            return await self._server_view(session, 409, row=None, values=values, typed=True, error=SERVER_TAKEN)
        del password
        # A new app password: an old refused-login pause of this login (a server deleted and
        # added again) ends, as when a server's password is replaced.
        if self.state.stalwart is not None:
            await self.state.stalwart.forget_pause(cfg)
        log.info("%s added Stalwart server %s: %s, account %s, read every %d min", session.userid, cfg.name, cfg.url,
                 cfg.user, _minutes(cfg.refresh_seconds))
        succeeded(session.flash, ADD, "Stalwart server “{name}” added.".format(name=cfg.name))
        await self._server_applied(session, cfg.name, started, test=True)
        return self._redirect(f"{SERVERS_PATH}/{cfg.name}")

    async def stalwart_server_page(self, request: Request) -> Response:
        """A Stalwart server's page, as CUCM's configuration pages: its settings, what the
        service last read from it, and its “Stalwart Address Book” sources."""
        session, row, refused = await self._server(request)
        if refused is not None:
            return refused
        return await self._server_view(session, row=row)

    async def stalwart_server_save(self, request: Request) -> Response:
        """“Save” on a server's page: its address, account and reading interval (its
        name is fixed), and its app password when one is typed (empty: the stored one stays).
        A server another admin saved meanwhile is not overwritten unseen (its revision)."""
        session, row, refused = await self._server(request)
        if refused is not None:
            return refused
        name = row.config.name
        back = f"{SERVERS_PATH}/{name}"
        form, refused = await self._form(request, session, max_files=0, max_fields=10, back=back, keep_token=True)
        if refused is not None:
            return refused
        started = time.monotonic()
        store = self.state.store
        field = str(form.get("revision") or "")
        revision = int(field) if ID_RE.match(field) else -1  # anything else: a conflict, not a crash
        values = _server_values(form, name)
        password = _typed_password(form)
        others = [r.config for r in await asyncio.to_thread(store.stalwart_servers) if r.config.name != name]
        cfg, errors = self._server_checks(values, password, others, new=False)
        if cfg is None:
            return await self._server_view(session, 400, row=row, values=values, errors=errors, revision=revision,
                                           typed=bool(password))
        old = row.config
        if cfg.url != old.url and not password:
            # A stored app password only ever goes to the address it was typed for: sent to a new
            # (perhaps mistyped) host, it would be given away.
            errors = {"password": "For a new address, type the app password again: Cisco PDM never sends the saved "
                                  "password to another address."}
            return await self._server_view(session, 400, row=row, values=values, errors=errors, revision=revision,
                                           typed=False)
        moved = (cfg.url, cfg.user) != (old.url, old.user)  # another server or account: tested again
        changes = [what for what, changed in (
            (f"address {old.url} -> {cfg.url}", cfg.url != old.url),
            (f"account {old.user} -> {cfg.user}", cfg.user != old.user),
            (f"read every {_minutes(cfg.refresh_seconds)} min", cfg.refresh_seconds != old.refresh_seconds),
            ("new app password", bool(password)),
        ) if changed]
        token = str(form.get("form") or "")
        if not changes:
            session.use_form(token)
            succeeded(session.flash, UPDATE, NOTHING_CHANGED, kind="info")
            return self._redirect(back)
        if not session.use_form(token):  # sent twice (double click): saved once
            return self._redirect(back)
        try:
            await asyncio.to_thread(store.update_stalwart_server, cfg, revision=revision, password=password or None,
                                    by=session.userid)
        except ServerChanged as exc:
            fresh = await asyncio.to_thread(store.stalwart_server, name)
            if fresh is None:
                session.flash.append(("error", SERVER_GONE))
                return self._redirect(SERVERS_PATH)
            text = ("This Stalwart server was changed meanwhile by {who}: nothing was saved. The page shows its "
                    "current settings: make your changes again, then “Save”."
                    ).format(who=exc.by or ANOTHER_ADMIN)
            return await self._server_view(session, 409, row=fresh, typed=bool(password), error=text)
        except StoreError as exc:  # deleted meanwhile, or its account now another server's
            log.warning("%s could not change Stalwart server %s: %s", session.userid, name, exc)
            fresh = await asyncio.to_thread(store.stalwart_server, name)
            if fresh is None:
                session.flash.append(("error", SERVER_GONE))
                return self._redirect(SERVERS_PATH)
            return await self._server_view(
                session, 409, row=fresh, values=values, revision=revision, typed=bool(password),
                error="Another Stalwart server now connects with this account: nothing was saved.",
            )
        new_password = bool(password)
        del password
        log.info("%s changed Stalwart server %s (%s, account %s): %s", session.userid, name, cfg.url, cfg.user,
                 ", ".join(changes))
        succeeded(session.flash, UPDATE, "Stalwart server “{name}” saved.".format(name=name))
        await self._server_applied(session, name, started, test=moved or new_password, new_password=new_password,
                                   wake=moved or new_password)
        return self._redirect(back)

    async def stalwart_server_test(self, request: Request) -> Response:
        """“Test Connection” on a server's page: Cisco PDM logs in and lists the books
        shared with it (read-only), now."""
        session, row, refused = await self._server(request)
        if refused is not None:
            return refused
        back = f"{SERVERS_PATH}/{row.config.name}"
        form, refused = await self._form(request, session, max_files=0, max_fields=4, back=back)
        if refused is not None:
            return refused
        await self._test_server(session, row.config.name)
        return self._redirect(back)

    async def stalwart_server_delete(self, request: Request) -> Response:
        """“Delete” on a server's page, after a question that lists its “Stalwart Address Book”
        sources: they go with it, with their entries (someone's own contacts must not stay with
        nothing reading them), as does its app password. The books stay in Stalwart."""
        session, row, refused = await self._server(request)
        if refused is not None:
            return refused
        cfg = row.config
        back = f"{SERVERS_PATH}/{cfg.name}"
        form, refused = await self._form(request, session, max_files=0, max_fields=6, back=back)
        if refused is not None:
            return refused
        sources = await self._server_sources(cfg.name)
        field = str(form.get("count") or "")
        confirmed = int(field) if ID_RE.match(field) else -1
        if form.get("confirm") != "1" or len(sources) > confirmed:
            status = 200
            if form.get("confirm") == "1":  # a source added since the question would go unseen
                status = 409
                session.flash.append(("error", plural(
                    "This server now has {n} “Stalwart Address Book” source, not {confirmed}: nothing was deleted. "
                    "Check below, then try again.",
                    "This server now has {n} “Stalwart Address Book” sources, not {confirmed}: nothing was deleted. "
                    "Check below, then try again.", len(sources),
                ).format(n=len(sources), confirmed=max(confirmed, 0))))
            return self._render(
                "confirm_server.html",
                session,
                status,
                title="Stalwart Server Configuration",
                row=row,
                path=back,
                sources=sources,
                contacts=sum(s["contacts"] for s in sources),
            )
        removed = await asyncio.to_thread(self.state.store.remove_stalwart_server, cfg.name)
        if removed is None:  # another admin, a moment before
            session.flash.append(("error", "This Stalwart server was deleted meanwhile."))
            return self._redirect(SERVERS_PATH)
        log.info("%s deleted Stalwart server %s (%s, account %s), its app password and %d “Stalwart Address Book” "
                 "source(s) with their entries", session.userid, cfg.name, cfg.url, cfg.user, removed)
        if removed:
            text = plural(
                "Stalwart server “{name}” deleted, with its {n} “Stalwart Address Book” source and its entries.",
                "Stalwart server “{name}” deleted, with its {n} “Stalwart Address Book” sources and their entries.",
                removed)
        else:
            text = "Stalwart server “{name}” deleted."
        succeeded(session.flash, DELETE, text.format(name=cfg.name, n=removed))
        if self.state.stalwart is not None:
            await self._apply_servers(session)
        return self._redirect(SERVERS_PATH)

    async def _server_applied(
        self, session: Session, name: str, started: float, *, test: bool, new_password: bool = False,
        wake: bool = False,
    ) -> None:
        """After a server was saved: the service follows it at once, without waiting for its
        "stalwart servers" job, and the connection is tested when its address, account or app
        password is new (all within the proxy's time, from `started`). `wake`: then its job
        runs now, so that its sources follow (a job paused after refused logins would wait
        up to an hour)."""
        if self.state.stalwart is None:  # saved: Cisco PDM follows it once it reads Stalwart
            if test:
                session.flash.append(("warning", NO_CONNECTION))
            return
        if not await self._apply_servers(session, self._left(started)):
            return
        if new_password:
            session.flash.append(("ok", "The new app password is used from now on, and the pause after refused "
                                        "connections is lifted."))
        if test:
            await self._test_server(session, name, self._left(started), fresh=True)
        server = self.state.stalwart.servers.get(name)
        if wake and server is not None and not server.paused:  # after the test: it would wait for the job's read
            server.wake.set()

    async def _apply_servers(self, session: Session, wait: float = REFRESH_WAIT_SECONDS) -> bool:
        """The service follows the servers as saved now (State.reload_stalwart: their jobs
        start, restart or stop), within `wait` seconds: a read of Stalwart still running holds
        its server, and the reload then goes on. False, said in the Status box, if not done."""
        async def reload() -> bool:
            try:
                await self.state.reload_stalwart()
            except Exception as exc:  # the "stalwart servers" job tries again within seconds
                log.warning("%s: applying the Stalwart servers failed: %s", session.userid, exc)
                session.flash.append(("warning", ("The service could not take this change into account now ({error}): "
                                                  "it tries again within a few seconds.").format(
                                                       error=str(exc) or type(exc).__name__)))
                return False
            return True

        return bool(await self._bounded(session, reload(), busy=NOT_APPLIED, wait=wait))

    async def _test_server(self, session: Session, name: str, wait: float = REFRESH_WAIT_SECONDS, *,
                           fresh: bool = False) -> None:
        """“Test Connection”: Cisco PDM logs in to the server and lists the books shared
        with it, now (within `wait` seconds), and the Status box says what Stalwart answered.
        `fresh`: just saved with another account or app password: read now, even if the last
        read was a moment ago (with the old ones)."""
        sync = self.state.stalwart
        if sync is None:
            session.flash.append(("warning", NO_CONNECTION))
            return
        if name not in sync.servers and not await self._apply_servers(session, wait):  # saved a moment ago
            return
        server = sync.servers.get(name)
        if server is None:  # deleted meanwhile
            session.flash.append(("error", "This Stalwart server was deleted meanwhile."))
            return
        if fresh:  # discover() reads at most every few seconds: not for a new account or app password
            server.tried_at = -float("inf")
        was_paused = server.paused

        async def test() -> bool:
            try:
                await sync.discover(name)  # its errors stay in ServerState.error: it never raises them
            except KeyError:  # removed by the "stalwart servers" job meanwhile
                return False
            return True

        if not await self._bounded(session, test(), busy=TEST_BUSY, wait=wait):
            return
        server = sync.servers.get(name)
        if server is None:
            return
        if was_paused and not server.paused:  # the pause is over: its sources are read now
            server.wake.set()
        session.flash.append(self._test_result(server))

    def _test_result(self, server: ServerState) -> tuple[str, str]:
        """What “Test Connection” says of the server's last read."""
        name = server.cfg.name
        if server.paused:
            return "warning", self._paused_text(server)
        if server.error:
            return "error", "The connection to Stalwart “{name}” failed: {error}".format(name=name,
                                                                                               error=server.error)
        discovery = server.discovery
        if discovery is None:
            return "info", "Stalwart “{name}” has not been read yet: test again in a few seconds.".format(
                name=name)
        count = len(discovery.books)
        return "ok", plural(
            "Connection to Stalwart “{name}” successful: Cisco PDM connects to it as {account}, and {n} address book "
            "is shared with it read-only.",
            "Connection to Stalwart “{name}” successful: Cisco PDM connects to it as {account}, and {n} address books "
            "are shared with it read-only.", count,
        ).format(name=name, account=discovery.own_name, n=count)
