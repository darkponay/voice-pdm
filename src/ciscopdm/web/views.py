"""The config page (HTTPS, behind Apache), for Cisco PDM's admins only.

    GET  /ui/, /ui, /ui/login     Cisco PDM's own address (web.admin_base_url): About
    POST /ui/logout
    GET  /ui/n/                   every line's directory (Find and List)
    POST /ui/n/delete             “Delete Selected”: a question, then the directories that no line carries any more
    GET  /ui/n/<digits>           one line directory: its sources in "Association", its settings, contacts
    POST /ui/n/<digits>/save      the page's "Save": the directory's name
    GET  /ui/n/<digits>/delete, POST   delete a directory no line carries any more: the question, then the deletion
    GET  /ui/n/<digits>/src/new, POST  “Add a New Source” (a CSV file)
    GET  /ui/s/                   the additional directories
    POST /ui/s/delete             “Delete Selected”: a question, then the directories and their CUCM services
    GET  /ui/s/new, POST          add an additional directory
    GET  /ui/s/<key>, POST .../save, GET/POST .../delete, GET/POST .../src/new   as /ui/n/, for an additional directory
    POST /ui/s/<key>/cucm/publish, .../update, .../remove, .../refresh   its CUCM service (the first three ask first)
    GET  /ui/src/<id>             a source's page (as CUCM's Directory Number Configuration)
    POST /ui/src/<id>/save        its name, and the file that replaces its contacts
    POST /ui/src/<id>/move        its place in the directory's order
    GET  /ui/src/<id>/delete, POST   delete it: the question, then the deletion
    POST /ui/src/<id>/refresh     “Read CUCM Again” / “Read Stalwart Again”: its job runs now (once a minute at most)
    GET  /ui/stalwart             “Stalwart Address Books”: the address books shared with Cisco PDM on each server,
                                  the sources that use them, those Cisco PDM does not read (read-only)
    POST /ui/stalwart/refresh     read them again now
    GET  /ui/stalwart/servers     “Stalwart Servers” (System): the servers Cisco PDM reads (Find and List)
    POST /ui/stalwart/servers/delete   “Delete Selected”: a question, then the servers with their sources
    GET  /ui/stalwart/servers/new, POST   add one, with Cisco PDM's account and its app password
    GET  /ui/stalwart/servers/<name>, POST .../save   its page: address, account, app password, interval
    POST /ui/stalwart/servers/<name>/test     “Test Connection”
    GET  /ui/stalwart/servers/<name>/delete, POST   delete it with its “Stalwart Address Book” sources, after a question
    GET  /ui/settings/cucm, /phones, POST .../save   “CUCM Refresh Settings”, “Phone Settings” (web/settings.py)
    POST /ui/settings/restart     “Restart Cisco PDM to Apply”
    GET  /ui/line-services, POST  “Directory Sync Jobs” (System): Find and List Jobs, as CUCM's Job Scheduler:
                                  Start Processing, Stop Processing, Activate Selected (web/linejob.py)
    GET  /ui/line-services/job?id=N   a job's own page (a run), “Directory Sync Jobs”: its details and Job Results
    GET  /ui/about                “About” (Help menu, header): the page after login, as CUCM's home
    GET  /ui/help/, /ui/help/<topic>   the online help: Contents, and one topic (“This Page”): templates/help/
    GET  /ui/go?to=...            the "Related Links" menus (fixed targets)
    GET  /ui/session              the inactivity box: seconds left before the session ends (not a use of it)
    POST /ui/session/keepalive    the box's “Continue”: the session counts as used now
    GET  /ui/static/...           the sheets and the scripts of the pages

The pages are built with the kit of cisco-apps' library (ciscoapps_client.pages: the frame, the lists, the groups of
fields, the questions, the online help), as CUCM's administration pages; Cisco PDM's own templates are only for what no
other application has: a directory's page ("Association" on its left, as CUCM's Phone Configuration) and a source's (a
file, a long text). CUCM's images, <web.admin_base_url>/static/cucm/<file>, are not served here: Apache serves them from
cisco-apps' folder (deploy/apache/cisco-pdm-ssl.conf).

Apache maps web.admin_base_url (e.g. https://host/pdm/) to /ui/ and adds
"X-Cisco-Pdm-Https: 1"; requests without it are refused, so these pages are
never served over plain HTTP.

The login page is the host's (cisco-apps), one login for every application: what
is the same in all of them (the header and its "Navigation" menu, who may see a
page, Logout, the inactivity box) is in ciscoapps_client.web.CommonPages, and
cisco-apps answers for the session at every request. Every administrator manages
every directory.

Every form posts a per-session CSRF token, and the browser's Origin must be
this site (Sec-Fetch-Site, when sent, must say same-origin). A Stalwart server's
app password is kept in the database (“Stalwart Servers”), and never shown back on
a page (not even in a form refused for another field), logged or put in a URL.

“Stalwart Address Book” sources hold someone's own contacts: their names and
numbers are never logged (counts only).
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import logging
import math
import platform
import re
import socket
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib import resources
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import jinja2
from ciscoapps_client import forms, lists, pages, texts
from ciscoapps_client.forms import Cell, Fact, Field, Grid, Group, Row
from ciscoapps_client.lists import Column, ListRow
from ciscoapps_client.onlinehelp import Help, Section, Topic
from ciscoapps_client.pages import SAVE, Button, Entry, Menu, PageKit, add_new, delete, list_buttons
from ciscoapps_client.web import CommonPages
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

import ciscopdm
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
from ciscopdm.net import parse_ip
from ciscopdm.numbers import premium_rate
from ciscopdm.phone.index import PageRow, page_rows
from ciscopdm.phone.texts import TEXTS, kind_names
from ciscopdm.plural import plural
from ciscopdm.secrets import SecretError
from ciscopdm.shared import zone
from ciscopdm.sources import generated, manual, naming
from ciscopdm.sources.csvfile import MAX_BYTES, CsvError, CsvResult, parse_csv, skipped_note
from ciscopdm.stalwart.client import check_app_password
from ciscopdm.stalwart.sync import book_ref, book_settings
from ciscopdm.store import (
    MAX_SHARED,
    SHARED_LABEL_MAX,
    SORTS,
    STALWART_KIND,
    DirectoryRow,
    ServerChanged,
    SourceChanged,
    SourceRow,
    StalwartServerRow,
    StoreError,
    is_shared,
    shared_label_problem,
)
from ciscopdm.web import linelist
from ciscopdm.web.linejob import JOB_PATH as LINE_JOB_PATH
from ciscopdm.web.linejob import PATH as LINE_SERVICES_PATH
from ciscopdm.web.linejob import LineServicesPages
from ciscopdm.web.linelist import SEARCH_FIELDS, LineRow, line_rows
from ciscopdm.web.settings import PAGES as SETTINGS_PAGES
from ciscopdm.web.settings import SettingsPages

if TYPE_CHECKING:
    from ciscoapps_client import Session

    from ciscopdm.server import State
    from ciscopdm.stalwart.books import SharedBook
    from ciscopdm.stalwart.sync import ServerState

log = logging.getLogger(__name__)

NAME = "Cisco Phone Directories Manager"
SHORT_NAME = "Cisco PDM"
ABOUT = "Cisco PDM gives Cisco IP phones their line directories and additional directories."  # as cisco-apps' login page
SHEET = "/static/cisco-pdm.css"  # only what no other application has: "Association"
HTTPS_HEADER = "x-cisco-pdm-https"
DIGITS_RE = re.compile(r"^[0-9]{6,15}$")
LABEL_MAX = 32  # the phone shows the label as a title (32 characters at most)
SOURCE_NAME_MAX = 60
MAX_UPLOAD = MAX_BYTES + 64 * 1024  # the CSV file plus the other form fields
MAX_ANSWERED = 4 * MAX_UPLOAD  # of a body that read_form refuses with a page, unread; a larger one gets a line of text
MAX_SMALL = 4 * pages.FORM_SIZE  # the same, of a form without a file that is read before read_form when its record is gone
PREVIEW = 500
# The pages' texts below: their {placeholders} are filled where they are shown.
SOURCE_KINDS = {  # a source's type, as the pages name it
    "csv": "CSV File", "manual": "Manual Entries", "cucm_lines": "CUCM Lines",
    "cucm_users": "CUCM Users",
    STALWART_KIND: "Stalwart Address Book",  # offered only with a Stalwart server (AdminViews._source_kinds)
}
# Of a source's form. A “CUCM Lines” one has a field per partition ticked, beside its name, its two texts, its choice,
# the hidden ones (tokens, directory, type, revision, one beside each box or group of boxes) and the button.
MAX_FORM_FIELDS = 415
PREVIEW_ROWS = 100  # entries a “Preview” lists
SORT_NAMES = {"name": "By name", "number": "By number"}  # a directory's “Entry Sorting”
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
SHOWN = 3  # phones and users listed per row of the line directories' list, then "…"
BACK_TO_LIST = "Back To Find/List"

# ----- the menus' lists and the online help ---------------------------------------------------------------------------

# The table of contents, as CUCM's help orders it: the guide, the overview, then one part per
# menu with a topic per page; last, what to do when something is wrong. A topic: templates/help/<id>.html.
HELP = Help("Cisco PDM Administration Online Help", (
    Section("About this Guide", (Topic("about-guide", "About this Guide"),)),
    Section("Cisco PDM Administration Overview", (
        Topic("overview", "Cisco PDM Administration Overview"),
        Topic("login", "Login and Sessions"),
        Topic("about", "About Page"),
    )),
    Section("System Menu", (
        Topic("settings-pages", "How the Settings Pages Work"),
        Topic("stalwart-servers", "Stalwart Servers"),
        Topic("cucm-refresh", "CUCM Refresh Settings"),
        Topic("phone-settings", "Phone Settings"),
        Topic("line-services", "Directory Sync Jobs"),
    )),
    Section("Directory Menu", (
        Topic("line-directories", "Line Directory"),
        Topic("shared-directories", "Additional Directory"),
        Topic("stalwart-books", "Stalwart Address Book"),
        Topic("sources", "Sources"),
    )),
    Section("Troubleshooting", (Topic("troubleshooting", "Troubleshooting"),)),
))
LINE_TOPIC, SHARED_TOPIC, BOOKS_TOPIC = "line-directories", "shared-directories", "stalwart-books"
SOURCE_TOPIC, SERVER_TOPIC = "sources", "stalwart-servers"

LINE_TITLE, SHARED_TITLE = "Directory Configuration", "Additional Directory Configuration"
LINES_TITLE, SHARED_LIST_TITLE = "Find and List Directories", "Find and List Additional Directories"
SOURCE_TITLE = "Source Configuration"
SERVER_TITLE, SERVERS_TITLE = "Stalwart Server Configuration", "Find and List Stalwart Servers"
BOOKS_TITLE = "Stalwart Address Books"

LINE_COLUMNS = (Column("number", "Number"), Column("label", "Display Name"), Column("lines", "Lines (DN / Partition)"),
                Column("phones", "Phones"), Column("users", "Users"), Column("sources", "Sources"),
                Column("contacts", "Contacts"), Column("state", "State"))
SHARED_COLUMNS = (Column("label", "Display Name"), Column("key", "ID"), Column("sources", "Sources"),
                  Column("contacts", "Contacts"), Column("cucm", "CUCM Service"))
SERVER_COLUMNS = (Column("name", "Name"), Column("url", "Address"), Column("user", "Cisco PDM Account"),
                  Column("every", "Read Interval"), Column("state", "State"), Column("books", "Address Books"),
                  Column("sources", "Sources"))


def _line_state(row: LineRow) -> str:
    """A line directory's “State”, as its list shows it (and sorts it)."""
    return "In Service" if row.lines else "No Line" if row.orphan else "To Check"


# ----- the fields of the pages (the settings' own: web/fields.py) -----------------------------------------------------

LINE_LABEL = Field("label", "Display Name on Phone", longest=LABEL_MAX, after="(empty: the phone shows the number)")
SHARED_LABEL = Field("label", "Display Name on Phone", required=True, longest=SHARED_LABEL_MAX)
SORT = Field("sort", "Entry Sorting", "choice", tuple(SORT_NAMES.items()))
SERVICE_NAME = Field("name", "Service Name", required=True, size=40, longest=SERVICE_NAME_MAX)
SERVICE_ENABLED = Field("enabled", "Enabled", "bool")
EVERYWHERE = Field("everywhere", "On All Phones (Enterprise Subscription)", "bool",
                   note="It can be chosen only when publishing. Without it, you then subscribe the phones in CUCM.")
SOURCE_NAME = Field("name", "Source Name", required=True, longest=SOURCE_NAME_MAX)
KIND = Field("kind", "Source Type", "choice", required=True)
MANY_PHONES = "An additional directory can show on many phones: check the numbers."
CSV_FORM = "An Outlook, Google or phone export, or Name;Number lines. 5 MB at most."
CSV_FILE = Field("file", "CSV File", required=True, note=CSV_FORM)
NEW_CSV_FILE = Field("file", "Replace with the File")
ENTRIES = Field("text", "Entries", required=True, note="One per line: Name;Number, or Name;Number;type (mobile, home or work).")
BOOK = Field("book", "Address Book", "choice", required=True)
ONE_PERSON = ("An additional directory shows on every phone CUCM subscribes to its service: for one person's address book, "
              "subscribe only that person's phones.")
DIAL = (("dn", "The DN (internal number)"), ("e164", "The external number (External Phone Number Mask)"))
UNASSIGNED = Field("unassigned", "Include the numbers that are on no device", "bool")
ALL_LDAP = Field("all_ldap", "All LDAP directories (also those added later in CUCM)", "bool")
PERSONAL = "Personal numbers are readable on every phone that can open this directory."
NAMES = Field("names", "Name Template", required=True, note="The first line whose fields all have a value names the entry.")
FIXES_SHOWN = 20  # lines to correct, under their text
FIXES = Field("fixes", "Corrections", note="One per line: Number;Name renames, Number;- hides.")


ALSO_SERVICES = Field("cucm", "Also delete these services from CUCM, with their subscriptions", "bool")
BOOKS_REFRESH = Button("Refresh", "refresh", post="/stalwart/refresh")
PREVIEW_BUTTON = Button("Preview", "test", action="preview")  # after Save: Enter, in a field, saves


@dataclass(frozen=True)
class Area(Row):
    """A text of several lines, kept as it is typed (templates/source.html). `error`: a line for each thing to correct."""

    lines: int = 5
    cols: int = 60


@dataclass(frozen=True)
class File(Row):
    """A file to choose."""

    accept: str = ".csv,.txt,text/csv,text/plain"


@dataclass(frozen=True)
class Buttons(Fact):
    """A value with several buttons, each with its own form."""

    buttons: Sequence[Button] = ()


@dataclass(frozen=True)
class OwnForm:
    """A form of a directory's page beside the page's own: the fields of the group named `id` belong to it."""

    id: str
    path: str
    hidden: Mapping[str, str]


# ----- what the pages say ---------------------------------------------------------------------------------------------

# After an action, the Status box has CUCM's own line, "Add successful", "Update successful"... (ciscoapps_client.texts):
# these texts are the lines beside it.
CUCM_BUSY = "CUCM is not answering yet: the operation goes on; refresh the page in a moment to see its result."
ON_ALL_PHONES = ("It is on all phones (Enterprise Subscription): they no longer list it after Apply Config or a restart. The "
                 "directory stays in Cisco PDM.")
CUCM_CHANGED = ("This service changed in CUCM since the page was shown (name or state): nothing was written. "
                "Check below, then try again.")
SERVICE_GONE = "This CUCM service no longer opens this directory (or no longer exists): nothing was written."
DIRECTORY_GONE = "This additional directory was deleted meanwhile: nothing was written to CUCM."
# What CUCM does when it deletes a service: it deletes the subscriptions with it and restarts the
# phones subscribed to it at once (seen on SCCP phones; no Apply Config needed).
GONE_ON_PHONES = TEXTS["en"]["gone_title"]  # what a phone shows for a directory that was deleted (in English)
SERVICES_UNKNOWN = ("If CUCM has a service for what was deleted, delete it there too: the phones that still show it get "
                    f"“{GONE_ON_PHONES}”.")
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

NOTHING_SAVED = texts.NOTHING_SAVED
INCOMPLETE = "The form is not complete."
LABEL_PROBLEMS = {  # store.shared_label_problem's
    "empty": texts.required(SHARED_LABEL.label),
    "long": texts.too_long(SHARED_LABEL.label, SHARED_LABEL_MAX),
    "taken": texts.not_unique(SHARED_LABEL.label),
}
SERVICE_NAME_PROBLEMS = {  # services.service_name_problem's
    "empty": texts.required(SERVICE_NAME.label),
    "long": texts.too_long(SERVICE_NAME.label, SERVICE_NAME_MAX),
    "quote": texts.not_valid(SERVICE_NAME.label, 'It cannot contain a straight double quote (").'),
}
SAVED_IN_ERROR = "The source is saved, but it is in error. {message}"
FILLED_LATER = "The source has no entries yet: it is filled at the next reading of CUCM."
SOURCE_LOST = {  # what the deletion of a source takes, and how its entries come back
    "csv": "Its contacts are deleted too: to get them back, the file must be imported again.",
    "manual": "Its contacts are deleted too: to get them back, they must be typed again.",
    "cucm_lines": "Its contacts are deleted too: to get them back, the source must be defined again.",
    "cucm_users": "Its contacts are deleted too: to get them back, the source must be defined again.",
    STALWART_KIND: "Its contacts are deleted too. The address book stays in Stalwart: added again as a source, it gives them "
                   "back.",
}
SOURCE_GONE = "This source was deleted meanwhile: nothing was saved."
ANOTHER_ADMIN = "another admin"  # who saved something meanwhile, when the store does not say
CHANGED_SINCE = "{record} was changed since the question was shown: it was not deleted. Try again."
STILL_CARRIED = "A CUCM line still carries {number}: its directory was not deleted. Delete its sources instead."
CARRIED_UNKNOWN = ("Cisco PDM cannot check for now that no CUCM line carries {number}: its directory was not deleted.")
CHANGES_LOGGED = 20  # numbers listed in the log when an import changes an additional directory

# “Stalwart Address Book”: an address book its owner shares with Cisco PDM, read-only, in Stalwart.
BOOK_GONE = "This address book is no longer shared with Cisco PDM (or no longer read-only)."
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
NO_BOOK = "No address book is shared with Cisco PDM yet: see Stalwart Address Books."

# “Stalwart Servers” (System): the Stalwart servers Cisco PDM reads, each with Cisco PDM's own
# account there and its app password. The password is kept in the database as it is (made 0600):
# never shown back on a page, not even in a form refused for another field, never logged.
SERVERS_PATH = "/stalwart/servers"
SERVER_RESERVED = frozenset({"new"})  # /ui/stalwart/servers/new is “Add New”
SERVER_NAME_MAX = 32
SERVER_NAME = Field(
    "name", "Name", required=True, size=32, longest=SERVER_NAME_MAX, after="(a-z, 0-9 and “-”)",
    error="1 to 32 characters among a-z, 0-9 and “-”, starting with a letter or a digit (for example “mail” or "
          "“stalwart-2”).",
    help="A short name for this server in Cisco PDM: 1 to 32 characters among a-z, 0-9 and “-”, starting with a letter "
         "or a digit (for example <code>mail</code>). It cannot be changed once saved: for another name, add a new "
         "server.")
SERVER_URL = Field(
    "url", "Address", required=True, after="(https://server)",
    error="It must be https://server or https://server:port, without a path or a user name: Cisco PDM sends its app "
          "password there.",
    help="The server's https address, without a path, for example <code>https://mail.example.net</code>; Cisco PDM "
         "reads <code>/jmap/session</code> from there.")
SERVER_MINUTES = Field(
    "minutes", "Refresh Interval (minutes)", "int", required=True, size=6, longest=6, low=STALWART_REFRESH_MIN // 60,
    high=STALWART_REFRESH_MAX // 60, default=STALWART_REFRESH_DEFAULT // 60,
    help="The interval between two reads of the server's shared address books and their sources.")
SERVER_USER = Field(
    "user", "Cisco PDM Account", required=True, longest=320,
    error="It must be Cisco PDM's own account on this server (for example cisco-pdm@example.net), without a space, “:” "
          "or “%”.",
    help="Cisco PDM's own account on this server, the one the owners share their address books with, read-only (for "
         "example cisco-pdm@example.net). An account serves one server only: Stalwart counts refused connections per "
         "account.")
SERVER_PASSWORD = Field(
    "password", "App Password", "password", required=True, longest=200, confirm=False,
    error="An app password is “app_” followed by 36 characters (lower-case letters and digits). Create one in Stalwart "
          "with Cisco PDM's account: Account > Credentials > App Passwords.",
    help="An app password of that account (“app_” followed by 36 characters), created in Stalwart with Cisco PDM's "
         "account (Account &gt; Credentials &gt; App Passwords). Cisco PDM keeps it in its database and never shows it "
         "again. Leave the field empty to keep the saved one; type a new one to replace it, which also lifts the pause "
         "after refused connections.")
SERVER_FIELDS = (SERVER_NAME, SERVER_URL, SERVER_MINUTES, SERVER_USER, SERVER_PASSWORD)
SERVER_ERRORS = {  # config.StalwartProblem's, beside those of the fields
    "name_reserved": "“{name}” is reserved: choose another one.",
    "user_taken": "The Stalwart server “{other}” already connects with this account: an account serves only one server.",
}
NEW_ADDRESS = ("App Password: for a new address, type the app password again. Cisco PDM never sends the saved password to "
               "another address.")
SERVER_GONE = "This Stalwart server was deleted meanwhile: nothing was saved."
SERVER_TAKEN = ("Another Stalwart server has this name or connects with this account (saved meanwhile): nothing "
                "was saved.")
NO_CONNECTION = "Cisco PDM cannot connect to Stalwart from here: the connection was not tested."
TEST_BUSY = ("Stalwart is not answering yet: the connection test goes on; refresh the page in a moment to see its "
             "result.")
NOT_APPLIED = ("The service has not taken this change into account yet (a reading of Stalwart is in progress): it "
               "does so within a few seconds.")

ID_RE = re.compile(r"^[0-9]{1,18}$")  # a source id from a form (str.isdigit() also accepts "²")


def _source_id(raw: object) -> int | None:
    text = str(raw or "")
    return int(text) if ID_RE.match(text) else None


def _directory_key(key: str) -> bool:
    """A directory key from a form: "+" and digits (a line's number), or an additional directory's key."""
    if key.startswith("+"):
        return bool(DIGITS_RE.fullmatch(key[1:]))
    return is_shared(key)


def _directory_name(key: str, label: str | None) -> str:
    """A directory as the pages of its sources name it."""
    if is_shared(key):
        return f"{label or ''} ({key})"
    return f"{key} ({label})" if label else key


def _source_name(form: Any) -> str:
    return clean_text(str(form.get("name") or ""))[:SOURCE_NAME_MAX]


def _counted(preview: Mapping[str, Any]) -> str:
    """What a “Preview” kept and left out, in a sentence."""
    counts = preview["counts"]

    def some(key: str, one: str, many: str) -> list[str]:
        n = counts.get(key, 0)
        return [f"{n} {plural(one, many, n)}"] if n else []

    total, shown, kept = preview["total"], len(preview["rows"]), counts.get("entries", 0)
    parts = [f"{total} {plural('entry', 'entries', total)} on the phones" + (f" (the first {shown} below)" if total > shown
                                                                            else "")]
    if preview["kind"] == "cucm_users":
        users = counts.get("users", 0)
        parts += [f"{users} {plural('user', 'users', users)} kept, {kept} {plural('number', 'numbers', kept)}",
                  *some("inactive", "inactive one left out", "inactive ones left out"),
                  *some("no_number", "without a number left out", "without a number left out"),
                  *some("unusable", "unusable number left out", "unusable numbers left out"),
                  *some("same_number", "number already given by a line or another field",
                        "numbers already given by a line or another field")]
    else:
        parts += [f"{kept} {plural('DN', 'DNs', kept)} kept",
                  *some("unassigned", "on no device left out", "on no device left out"),
                  *some("undialable", "undialable pattern left out", "undialable patterns left out")]
    parts += [*some("hidden", "hidden by the corrections", "hidden by the corrections"),
              *some("renamed", "renamed by the corrections", "renamed by the corrections")]
    if preview["named_elsewhere"]:
        parts.append(f"{preview['named_elsewhere']} already named by a source placed before")
    return ", ".join(parts) + "."


def _list_target(key: str) -> str:
    """The name of its list in the “Related Links” (AdminViews.targets)."""
    return "shared" if is_shared(key) else "lines"


def _directory_target(key: str) -> str:
    """The name of its own page there (AdminViews.go)."""
    return "s" + key if is_shared(key) else "n" + key[1:]


def _book_text(book: SharedBook) -> str:
    """A shared book as a list shows it: its owner, its name and its server."""
    owner = f"{book.owner_name} ({book.owner})" if book.owner_name else book.owner
    return "{owner}: “{book}” on {server}".format(owner=owner, book=book.name, server=book.server)


def _quoted(name: str) -> str:
    """A name quoted as the pages quote it: “Clients”."""
    return "“{name}”".format(name=name)


def _epoch_iso(moment: float | None) -> str | None:
    """A time.time() value as the pages' `when` filter takes it (ISO, UTC)."""
    return None if moment is None else datetime.fromtimestamp(moment, UTC).isoformat()


def _minutes(seconds: int) -> int:
    """A Stalwart server's reading interval as the pages give it: in minutes."""
    return max(1, round(seconds / 60))


def _several(cells: Sequence[object]) -> Cell | str:
    """One line each in a cell of a list or a value."""
    if not cells:
        return ""
    first, more = cells[0], tuple(cells[1:])
    return replace(first, more=more) if isinstance(first, Cell) else Cell(first, more=more)


def _some(cells: Sequence[object]) -> list[object]:
    """The first SHOWN ones, then how many more."""
    return [*cells[:SHOWN], *([f"… {len(cells) - SHOWN} more"] if len(cells) > SHOWN else [])]


def _ticked(form: Any, keys: Mapping[str, str], *, again: bool) -> tuple[list[str], list[tuple[str, str]]]:
    """The records ticked on a list, or those that its question named (`again`): the ones that are still there as they
    were, and why not the others. `keys`: {the record: the value of its check box now}."""
    found, lost = [], []
    for key in lists.selected(form):
        record = lists.split_key(key)[0]
        if record not in keys:
            lost.append(("error", texts.gone(record)))
        elif again and keys[record] != key:
            lost.append(("error", CHANGED_SINCE.format(record=record)))
        else:
            found.append(record)
    return found, lost


def _directory_row_key(row: DirectoryRow, services: PhoneServices | None = None) -> str:
    """Its check box: a directory renamed, or with other sources, is not the one that the question named; nor is an
    additional directory that other CUCM services (`services`) open since, or whose services have other subscriptions."""
    opening = None if services is None else sorted((s.uuid, s.name, len(services.subscriptions_of(s.uuid)))
                                                   for s in services.services(row.number))
    return lists.key_of(row.number, row.label, row.source_ids, opening)


def _source_key(source: SourceRow) -> str:
    """The key of a source's question: a source renamed, or that reads something else, is not the one that it named."""
    return lists.key_of(source.id, source.number, source.kind, source.label, source.created_at,
                        source.settings.get("server"), source.settings.get("account"), source.settings.get("book"))


def _server_key(row: StalwartServerRow, sources: Iterable[SourceRow]) -> str:
    """Its check box: a server deleted and added again under the same name, moved, or with other sources, is not the one
    that the question named."""
    return lists.key_of(row.config.name, row.created_at, row.config.url, row.config.user, sorted(s.id for s in sources))


def _server_problem(problem: StalwartProblem, name: str, user: str, others: list[StalwartConfig]) -> tuple[str, str]:
    """What config.stalwart_config refused: (the field's key, what the page says under it)."""
    if problem.field == "name" and any(o.name == name for o in others):
        return "name", texts.not_unique(SERVER_NAME.label)
    if problem.field == "user":
        taken = next((o for o in others if o.user.casefold() == user.casefold()), None)
        if taken is not None:
            return "user", texts.not_valid(SERVER_USER.label, SERVER_ERRORS["user_taken"].format(other=taken.name))
    field = next((f for f in (SERVER_NAME, SERVER_URL, SERVER_USER) if f.key == problem.field), None)
    if field is None:
        return "", f"Setting refused: {problem}."
    return field.key, texts.not_valid(field.label, field.error)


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
    """A generated source's form as posted ("" is the <None> partition, which the form names as CUCM does: beside a
    group of boxes, a hidden field with nothing in it says that the page had them). “CUCM Users” reuses
    “partition” and “dial” for its users' lines."""
    def ticked(name: str) -> list[str]:
        return [str(v) for v in form.getlist(name) if v]

    values = {
        "partitions": ["" if p == generated.NONE_PARTITION else p for p in ticked("partition")],
        "dial": str(form.get("dial") or "dn"),
        "names": str(form.get("names") or "").replace("\r\n", "\n"),
        "fixes": str(form.get("fixes") or "").replace("\r\n", "\n"),
    }
    if kind == "cucm_lines":
        values["unassigned"] = form.get(UNASSIGNED.name) == "1"
    else:
        values.update(ldap=ticked("ldap"), all_ldap=form.get(ALL_LDAP.name) == "1", local=form.get("local") == "1",
                      numbers=ticked("number"))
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


def _gen_complete(kind: str, form) -> bool:
    """Whether the form has every field of its page: a box that is missing is not a box that is not ticked."""
    boxes = [UNASSIGNED.name] if kind == "cucm_lines" else ["ldap", ALL_LDAP.name, "local", "number"]
    return all(name in form for name in ("partition", "dial", "names", "fixes", *boxes))


def version() -> str:
    """Cisco PDM's version, as installed (else the package's own)."""
    try:
        return importlib.metadata.version("cisco-pdm")
    except importlib.metadata.PackageNotFoundError:
        return ciscopdm.__version__


def system() -> str:
    """The operating system Cisco PDM runs on ("Debian GNU/Linux 13 (trixie)"), for the About
    page's “Installation”, where CUCM's says what it is installed on."""
    try:
        name = platform.freedesktop_os_release().get("PRETTY_NAME")
    except OSError:
        name = None
    return name or f"{platform.system()} {platform.release()}".strip()


class AdminViews(PageKit, CommonPages, SettingsPages, LineServicesPages):
    help = HELP

    def __init__(self, state: State) -> None:
        self.state = state
        self.set_up_common(state.apps, state.cfg.web.admin_base_url, name=NAME)
        sheet = resources.files("ciscopdm.web").joinpath("static/cisco-pdm.css").read_bytes()
        self.set_up_pages(jinja2.PackageLoader("ciscopdm.web", "templates"), sheet=(SHEET, sheet))

    def routes(self) -> list[Route]:
        return [
            *self.common_routes(),
            *self.page_routes(),
            Route("/ui/n", self.redirect_lines),
            Route("/ui/n/", self.line_directories),
            Route("/ui/n/delete", self.lines_delete, methods=["POST"]),  # a number has digits only
            Route("/ui/n/{digits}", self.directory),
            Route("/ui/n/{digits}/save", self.save, methods=["POST"]),
            Route("/ui/n/{digits}/delete", self.delete_directory, methods=["GET", "POST"]),
            Route("/ui/n/{digits}/src/new", self.source_new, methods=["GET", "POST"], max_body_size=MAX_ANSWERED),
            Route("/ui/s", self.redirect_shared),
            Route("/ui/s/", self.shared_home),
            Route("/ui/s/new", self.shared_new, methods=["GET", "POST"]),  # and an ID has 12 characters
            Route("/ui/s/delete", self.shared_delete, methods=["POST"]),
            Route("/ui/s/{sid}", self.directory),
            Route("/ui/s/{sid}/save", self.save, methods=["POST"]),
            Route("/ui/s/{sid}/delete", self.delete_directory, methods=["GET", "POST"]),
            Route("/ui/s/{sid}/cucm/refresh", self.cucm_refresh, methods=["POST"]),
            Route("/ui/s/{sid}/cucm/publish", self.cucm_publish, methods=["POST"]),
            Route("/ui/s/{sid}/cucm/update", self.cucm_update, methods=["POST"]),
            Route("/ui/s/{sid}/cucm/remove", self.cucm_remove, methods=["POST"]),
            Route("/ui/s/{sid}/src/new", self.source_new, methods=["GET", "POST"], max_body_size=MAX_ANSWERED),
            Route("/ui/stalwart", self.stalwart_books),
            Route("/ui/stalwart/refresh", self.stalwart_refresh, methods=["POST"]),
            Route("/ui/stalwart/servers", self.stalwart_servers),
            Route("/ui/stalwart/servers/", self.redirect_servers),
            # Before /{name}: "new" is never a server's name (SERVER_RESERVED). A server may be named "delete": its
            # page is a GET, and what its page posts has a longer address.
            Route("/ui/stalwart/servers/new", self.stalwart_server_new, methods=["GET", "POST"]),
            Route("/ui/stalwart/servers/delete", self.stalwart_servers_delete, methods=["POST"]),
            Route("/ui/stalwart/servers/{name}", self.stalwart_server_page),
            Route("/ui/stalwart/servers/{name}/save", self.stalwart_server_save, methods=["POST"], max_body_size=MAX_SMALL),
            Route("/ui/stalwart/servers/{name}/test", self.stalwart_server_test, methods=["POST"], max_body_size=MAX_SMALL),
            Route("/ui/stalwart/servers/{name}/delete", self.stalwart_server_delete, methods=["GET", "POST"],
                  max_body_size=MAX_SMALL),
            Route("/ui/src/{source_id}", self.source_page),
            Route("/ui/src/{source_id}/save", self.source_save, methods=["POST"], max_body_size=MAX_ANSWERED),
            Route("/ui/src/{source_id}/delete", self.source_delete, methods=["GET", "POST"], max_body_size=MAX_SMALL),
            Route("/ui/src/{source_id}/move", self.source_move, methods=["POST"], max_body_size=MAX_SMALL),
            Route("/ui/src/{source_id}/refresh", self.source_refresh, methods=["POST"], max_body_size=MAX_SMALL),
            *(route for page in SETTINGS_PAGES.values() for route in (
                Route(f"/ui{page.path}", self.settings_view),
                Route(f"/ui{page.path}/save", self.settings_save, methods=["POST"]),
            )),
            Route("/ui/settings/restart", self.settings_restart, methods=["POST"]),
            Route(f"/ui{LINE_SERVICES_PATH}", self.line_services_page, methods=["GET", "POST"]),
            Route(f"/ui{LINE_JOB_PATH}", self.line_job_page),
            Route("/ui/about", self.about),
        ]

    # ----- the frame: what the kit asks for -------------------------------

    def menus(self, session: Session) -> list[Menu]:
        """As CUCM's: System first; each entry opens its Find and List page, where “Add New” is. CUCM's settings, the
        administrators and the time zone are on Cisco Apps Administration (“Navigation”), for every application."""
        books = [Entry("Stalwart Address Book", "/stalwart")] if self._any_server() else []
        return [
            Menu("System", [
                Entry("Stalwart Servers", SERVERS_PATH),
                *(Entry(page.title, page.path) for page in SETTINGS_PAGES.values()),
                Entry("Directory Sync Jobs", LINE_SERVICES_PATH),
            ]),
            Menu("Directory", [Entry("Line Directory", "/n/"), Entry("Additional Directory", "/s/"), *books]),
        ]

    def targets(self) -> dict[str, str]:
        """The fixed pages of the “Related Links”; a directory's own page: go()."""
        return {"lines": "/n/", "shared": "/s/", "stalwart": "/stalwart", "servers": SERVERS_PATH,
                "jobs": LINE_SERVICES_PATH, **{f"settings_{name}": page.path for name, page in SETTINGS_PAGES.items()}}

    async def go(self, request: Request) -> Response:
        """The "Go" button of the "Related Links" menus. Only fixed targets: never a URL
        taken from the request. ("Navigation" is cisco-apps'.) A directory's page ("Back To Directory" on
        a source's page): checked digits or key only (_directory_target)."""
        target = request.query_params.get("to", "")
        if target not in self.targets() and self._https(request):
            key = "+" + target[1:] if target.startswith("n") else target[1:] if target.startswith("s") else ""
            if _directory_key(key):
                return self._redirect(self._path(key))
        return await super().go(request)

    def notices(self, session: Session) -> list[tuple[str, str]]:
        """What every page says while it lasts. System > Directory Sync Jobs' two pages say the brake themselves."""
        return [("warning", text) for text in (self._cucm_notice(), self._line_notice()) if text]

    def _zone(self) -> ZoneInfo | None:
        """The pages' time zone, cisco-apps' (None: the server's)."""
        return zone(self.state.shared)

    def help_context(self, topic: str) -> dict[str, Any]:
        """What the help topics print of the fields: their descriptions are written with them, once."""
        if topic == SERVER_TOPIC:
            return {"fields": SERVER_FIELDS}
        if topic == SOURCE_TOPIC:
            kinds = kind_names("en")
            return {"manual_lines": manual.MAX_LINES,
                    "kinds": ", ".join(f"“({kinds[kind]})”" for kind in ("mobile", "home", "work"))}
        page = next((page for page in SETTINGS_PAGES.values() if page.topic == topic), None)
        return {} if page is None else {"groups": self._described(page)}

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

    def _clock_of(self, moment: float) -> str:
        return datetime.fromtimestamp(moment, UTC).astimezone(self._zone()).strftime("%H:%M")

    def _cucm_notice(self) -> str | None:
        """While CUCM refuses Cisco PDM's own password: what is happening, and until when."""
        retry_at = self.state.cucm_retry_at()
        if retry_at is None:
            return None
        return (
            "CUCM refuses the password of the account {user} (locked?): Cisco PDM no longer reads CUCM and will "
            "try again at {time}. If it changed in CUCM: save the new one in Cisco Apps Administration, System > CUCM "
            "Settings."
        ).format(user=self.state.shared.api_user, time=self._clock_of(retry_at))

    def _line_notice(self) -> str | None:
        """While the directory sync job's brake holds (3.18): it stopped itself, when and why. The
        reason names devices, numbers and services by their 8-character uuid only. An admin's own
        Stop, or one from the command line, shows nothing."""
        found = self.state.line_brake()
        if found is None:
            return None
        at, reason = found
        when = "" if at is None else " at " + self._clock_of(at)
        return (f"Directory sync stopped by Cisco PDM{when}: {reason.rstrip('.')}. See System > Directory Sync Jobs "
                "(Find and List Jobs), then Start Processing.")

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
        params = request.path_params
        if "source_id" in params:
            return self.missing(session, title=SOURCE_TITLE, key=params["source_id"], topic=SOURCE_TOPIC,
                                related=[("lines", BACK_TO_LIST)])
        if "sid" in params:
            return self.missing(session, title=SHARED_TITLE, key=params["sid"], topic=SHARED_TOPIC,
                                related=[("shared", BACK_TO_LIST)])
        return self.missing(session, title=LINE_TITLE, key=params.get("digits", ""), topic=LINE_TOPIC,
                            related=[("lines", BACK_TO_LIST)])

    # ----- About (CUCM's home page) ----------------------------------------

    async def about(self, request: Request) -> Response:
        """The page after login, as CUCM's showHome.do: the version, what Cisco PDM is installed
        on, its last successful reads (CUCM's: its last backup), and the admin's previous login."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        inventory = self.state.inventory
        if inventory is not None:
            cucm = texts.age(inventory.loaded_at)
        elif (self.state.jobs.get("inventory") or {}).get("error"):  # every read failed so far
            cucm = "none yet (the reads fail: see “cisco-pdm check” and the log)"
        else:
            cucm = "none yet (the service is starting)"
        facts = [f"System version: {version()}",
                 f"Installation: {system()}, Python {platform.python_version()}, server {socket.gethostname()}",
                 f"Last Successful CUCM Read: {cucm}"]
        sync = self.state.stalwart
        servers = list(sync.servers.values()) if sync is not None else []
        if servers:
            reads = [s.read_at for s in servers if s.read_at is not None]
            errors = sum(1 for s in servers if s.error or s.paused)
            in_error = (f" ({errors} {plural('server', 'servers', errors)} in error: see System > Stalwart Servers)"
                        if errors else "")
            facts.append(f"Last Successful Stalwart Read: {texts.age(max(reads)) if reads else 'none yet'}{in_error}")
        return self.page("ciscoapps/about.html", session, topic="about", facts=facts, about=[ABOUT],
                         short_name=SHORT_NAME)

    # ----- the line directories' list -------------------------------------

    async def redirect_lines(self, request: Request) -> Response:
        return self._redirect("/n/")

    async def redirect_shared(self, request: Request) -> Response:
        return self._redirect("/s/")

    async def redirect_servers(self, request: Request) -> Response:
        return self._redirect(SERVERS_PATH)

    async def line_directories(self, request: Request) -> Response:
        """GET /ui/n/, “Find and List Directories”: every line directory (web/linelist.py). Only those that no line
        carries any more can be deleted: the others have no check box."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        state = self.state
        stored = await asyncio.to_thread(state.store.directories)
        loading = state.inventory is None
        every = [] if loading else line_rows(state.inventory, stored, state.cfg.cucm.device_ownership)
        listing = lists.listing(request.query_params, session.lists, "lines", path="/n/", columns=LINE_COLUMNS,
                                search=SEARCH_FIELDS, words=SEARCH_FIELDS)
        shown = linelist.show(listing, every, state.cfg.general.default_region, _line_state)
        keys = {} if loading else {row.number: _directory_row_key(row) for row in stored
                                   if state.inventory.carries(row.number) is False}

        def row(r: LineRow) -> ListRow:
            phones = [f"{d.name} ({d.model})" if d.model else d.name for d in r.phones]
            return ListRow([
                Cell(r.number, to=f"/n/{r.digits}"), r.label,
                _several([f"{dn} / {partition}" if partition else dn for dn, partition in r.lines]),
                _several([*_some(phones), *_some(r.elsewhere)]), _several(_some(r.users)), r.sources, r.contacts,
                _line_state(r),
            ], key=keys.get(r.number, ""))

        rows = [row(r) for r in shown]
        deletable = any(r.key for r in rows)
        return self.page(
            "ciscoapps/findlist.html", session, title=LINES_TITLE, topic=LINE_TOPIC, listing=listing, rows=rows,
            name="Directories", object="Directory", selected="/n/delete" if deletable else "",
            buttons=list_buttons(listing, select=deletable),
            messages=[("warning", "The service is starting: reload the page in a minute.")] if loading
            else listing.result,
            empty="The directories show as soon as the service has read CUCM." if loading
            else "No directory: no CUCM line has a complete number (+E.164). A directory exists for each number a line's "
                 "External Phone Number Mask gives.")

    async def lines_delete(self, request: Request) -> Response:
        """“Delete Selected” on the line directories' list: only those that no line of CUCM carries, for sure, asked again
        when the question is answered."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        form, refused = await self.read_form(request, session, back="/n/")
        if refused is not None:
            return refused
        store = self.state.store
        rows = {r.number: r for r in await asyncio.to_thread(store.directories) if not is_shared(r.number)}
        again = form.get("action") == "yes"
        found, lost = _ticked(form, {number: _directory_row_key(r) for number, r in rows.items()}, again=again)
        for number in list(found):
            problem = self._still_carried(number)
            if problem:
                found.remove(number)
                lost.append(("error", problem))
        if again:
            done = 0
            for number in found:  # CUCM may be read again meanwhile, and another administrator delete one
                problem = self._still_carried(number)
                if problem:
                    lost.append(("error", problem))
                elif await asyncio.to_thread(store.remove_directory, number):
                    done += 1
                    self._log_line_deleted(session, rows[number])
                else:
                    lost.append(("error", texts.gone(number)))
            session.flash += [("info", texts.records_deleted(done)), *lost]
            return self._redirect("/n/")
        if not found:
            session.flash += lost or [("error", texts.none_selected("Directories"))]
            return self._redirect("/n/")
        chosen = [rows[number] for number in found]
        return self.question(
            session, title=LINES_TITLE, topic=LINE_TOPIC, question=texts.delete_several("Directories"),
            button=Button("Delete", "delete"), path="/n/delete", back="/n/", related=[("lines", BACK_TO_LIST)],
            messages=[("warning", self._line_lost(chosen)), *lost],
            hidden={"selected": [_directory_row_key(r) for r in chosen]},
            groups=[Group("Directories to Delete", grid=Grid(
                ("Number", "Display Name", "Sources", "Contacts"),
                [(r.number, r.label or "", r.sources, r.contacts) for r in chosen]))])

    def _still_carried(self, number: str) -> str:
        """Why the directory of this number cannot be deleted ("": it can): a line that still carries it would only bring
        it back."""
        carried = None if self.state.inventory is None else self.state.inventory.carries(number)
        if carried is False:
            return ""
        return (STILL_CARRIED if carried else CARRIED_UNKNOWN).format(number=number)

    @staticmethod
    def _line_lost(rows: Sequence[DirectoryRow]) -> str:
        """What the deletion of line directories takes with them."""
        contacts = sum(r.contacts for r in rows)
        what = plural("The sources and the {n} contact are deleted too.", "The sources and the {n} contacts are deleted "
                      "too.", contacts).format(n=contacts)
        return what + " " + plural(
            "No CUCM line has this number any more; if it comes back on a line, its directory will start empty.",
            "No CUCM line has these numbers any more; if one comes back on a line, its directory will start empty.",
            len(rows))

    @staticmethod
    def _log_line_deleted(session: Session, row: DirectoryRow) -> None:
        log.info("%s deleted the directory of %s, a number no line carries (%d contacts)", session.userid, row.number,
                 row.contacts)

    # ----- a directory's page ---------------------------------------------

    async def directory(self, request: Request) -> Response:
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        number = await self._key(session, request)
        if number is None:
            return await self._not_found(session, request)
        return await self._directory_page(session, number)

    async def _directory_page(
        self, session: Session, number: str, status: int = 200, *, where: str = "", typed: Mapping[str, str] | None = None,
        errors: Mapping[str, str] | None = None, hidden: Mapping[str, str] | None = None,
    ) -> Response:
        """A directory's page (a number's or an additional directory's), laid out as CUCM's Phone Configuration:
        “Association” lists the directory's own parts, its sources, as a phone's lines, each with its own page, and ends
        with “Add a New Source” (CUCM's "Add a new DN"); the right side holds the directory's own settings.

        After a refusal, with what was typed: `where`, the form: "directory" (with its `hidden` fields as they were),
        "publish", or the uuid of a CUCM service."""
        shared = is_shared(number)
        store = self.state.store
        labels = await asyncio.to_thread(store.labels)
        label = labels.get(number) or ""
        path = self._path(number)
        sources = await asyncio.to_thread(store.sources, number)
        entries = await asyncio.to_thread(self._page_rows, number)  # as its phones list them
        sort = await asyncio.to_thread(store.directory_sort, number)
        updates = [s.synced_at or s.created_at for s in sources]

        def row(form: str, field: Field, value: object) -> Row:
            if form != where:
                return Row(field, value)
            key = field.key.partition(".")[0]
            return Row(field, (typed or {}).get(key, value), (errors or {}).get(key, ""))

        status_facts = [
            Fact("Contacts", len(entries)), Fact("Sources", len(sources)),
            Fact("Last Update", self.when(max(updates)) if updates else "Never"),
        ]
        information = [row("directory", SHARED_LABEL if shared else LINE_LABEL, label), row("directory", SORT, sort)]
        contacts = Group(
            "Contacts", text=[f"The first {PREVIEW} of {len(entries)}."] if len(entries) > PREVIEW else [],
            grid=Grid(("Name on Phone", "Dialed Number", "Source"),
                      [(r.name, r.telephone, ", ".join(name for _id, name in r.sources)) for r in entries[:PREVIEW]],
                      empty="No contacts."))
        forms_: list[OwnForm] = []
        if shared:
            cucm = self._cucm_context(number)
            status_facts += self._visible_facts(number, cucm)
            information.insert(0, Fact("ID", number))
            services, forms_ = self._service_groups(number, label, cucm, row)
            # A refused form is still about the service as it was when the page was first shown.
            forms_ = [replace(own, hidden={k: (typed or {}).get(k, v) for k, v in own.hidden.items()})
                      if own.hidden.get("uuid") == where else own for own in forms_]
            groups = [*services, *self._subscription_groups(cucm), contacts]
        else:
            status_facts.append(self._lines_fact(number, stored=number in labels))
            information.insert(0, Fact("Number", number))
            groups = [contacts]
        deletable = shared or (number in labels and not self._still_carried(number))
        return self.page(
            "directory.html", session, status, title=SHARED_TITLE if shared else LINE_TITLE,
            topic=SHARED_TOPIC if shared else LINE_TOPIC,
            buttons=[SAVE, *([delete(f"{path}/delete")] if deletable else []), *([add_new("/s/new")] if shared else [])],
            related=[(_list_target(number), BACK_TO_LIST)],
            messages=[("error", forms.refused(errors, [LINE_LABEL, SORT, SERVICE_NAME], new=where == "publish"))] if errors
            else [],
            groups=[Group("Real-time Status", status_facts), Group("Directory Information", information), *groups],
            save=f"{path}/save",
            # What the page shows: only what the admin changes is written (another admin may change the rest).
            hidden=hidden or {"label_was": label, "sort_was": sort},
            forms=forms_, association=[
                (s.label, f"/src/{s.id}", f"{SOURCE_KINDS.get(s.kind, s.kind)}, {s.contacts} "
                                          f"{plural('contact', 'contacts', s.contacts)}") for s in sources],
            add=f"{path}/src/new")

    def _lines_fact(self, number: str, *, stored: bool) -> Fact:
        """Where CUCM carries this number: every phone with a line that has it; then the lines not in use now (Extension
        Mobility, device profiles)."""
        inventory = self.state.inventory
        cells = []
        for holder, line, kind in [
            *((device.name + (f", {device.model}" if device.model else ""), line, "")
              for device, line in (inventory.appearances(number) if inventory is not None else ())),
            *(inventory.other_lines.get(number, ()) if inventory is not None else ()),
        ]:
            where = f" in {line.partition}" if line.partition else ""
            note = {"": "", "phone": ", waiting: an Extension Mobility login hides it"}.get(kind, ", mobility profile")
            cells.append(Cell(f"Line [{line.index}] - {line.dn}{where} ({holder}{note})", icon="line"))
        if cells:
            return Fact("Lines", cells[0].text, icon="line", more=tuple(cells[1:]))
        orphan = stored and inventory is not None and inventory.carries(number) is False
        return Fact("Lines", f"No CUCM line has this number {'any more' if orphan else 'yet'}.")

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

    @staticmethod
    def _visible_facts(key: str, cucm: Mapping[str, Any]) -> list[Fact]:
        """Which phones show an additional directory, and which may open it."""
        published, visible = cucm["published"], cucm["visible"]
        if not cucm["cucm_read"]:
            where = "the phones that CUCM subscribes to its service"
        elif cucm["everywhere"]:
            where = "all phones (Enterprise Subscription)"
        elif visible:
            where = f"{len(visible)} {plural('device', 'devices', len(visible))} subscribed in CUCM"
        elif published and not any(s.enabled for s in published):
            where = "no phone: its service is disabled in CUCM"
        elif published:
            where = "no phone: no device is subscribed to its service"
        else:
            where = "no phone: no CUCM service opens it"
        opened = ("these phones only: Cisco PDM refuses the others" if cucm["checked"] else
                  "any registered phone that knows its address: Check Subscriptions is off (System > Phone Settings)")
        return [Fact("Visible On", where), Fact("Opened By", opened, icon="" if cucm["checked"] else "warning")]

    def _service_groups(self, key: str, label: str, cucm: Mapping[str, Any], row: Any) -> tuple[list[Group], list[OwnForm]]:
        """“CUCM Service”: an additional directory is a CUCM IP Phone Service of its own. Cisco PDM publishes it (one
        write to CUCM per click, after a question); CUCM's admins subscribe the phones. One group per service that opens
        it, each with a form of its own, then the one that publishes it."""
        path, url = self._path(key), self._service_url(key)
        published = cucm["published"]
        about = [] if published else [Fact("Service", "none: no CUCM phone service opens this directory, it is on no phone"
                                           if cucm["cucm_read"] else "Cisco PDM has not read CUCM's services yet")]
        if self.state.axl is None:  # then no button writes to it
            about.append(Fact("CUCM", "not set up yet in Cisco Apps Administration: Cisco PDM neither reads it nor writes to it",
                              icon="warning"))
        about += [
            Fact("Service URL", url) if url else
            Fact("Service URL", "web.phone_base_url is not set: the phones do not reach Cisco PDM", icon="warning"),
            Fact("Read from CUCM", self.when(cucm["cucm_read_at"]) if cucm["cucm_read_at"] else "not yet",
                 button=Button("Refresh", "refresh", post=f"{path}/cucm/refresh")),
        ]
        groups, own = [Group("CUCM Service", about)], []
        for i, service in enumerate(published):
            mine = service.key == key
            writable = cucm["can_write"] and mine
            if not service.enabled:
                phones = "none (service disabled)"
            elif service.enterprise and mine:
                phones = "all (Enterprise Subscription)"
            else:
                phones = f"those subscribed to it ({cucm['per_service'][service.uuid]})"
            # Of its own form: a name that is not finished does not keep one from deleting the service.
            remove = Button("Delete from CUCM", "delete", post=f"{path}/cucm/remove", hidden={"uuid": service.uuid})
            rows: list[Row | Fact] = [
                Fact("Service", service.name + ("" if service.enabled else " (disabled: on no phone)"),
                     button=remove if writable else None),
                Fact("Phones", phones),
                *(Fact("", text, icon="warning") for text in self._service_problems(service, key, url)),
            ]
            if writable:
                n = f".{i}" if i else ""  # two services of one directory: each field has a name of its own
                rows += [
                    row(service.uuid, replace(SERVICE_NAME, key=f"name{n}"), service.name),
                    row(service.uuid, replace(SERVICE_ENABLED, key=f"enabled{n}"), "1" if service.enabled else "0"),
                    Fact("", button=Button("Update in CUCM", "submit", action="update", form=f"service-{i}-form")),
                ]
                # What the form was built from: CUCM may change meanwhile, and nothing unseen is written.
                own.append(OwnForm(f"service-{i}", f"{path}/cucm/update", {
                    "uuid": service.uuid, "n": n, "was_name": service.name, "was_enabled": "1" if service.enabled else ""}))
            groups.append(Group(f"Phone Service {_quoted(service.name)}", rows, id=f"service-{i}"))
        if cucm["can_publish"]:
            own.append(OwnForm("publish", f"{path}/cucm/publish", {}))
            groups.append(Group("Publish to CUCM", [
                row("publish", SERVICE_NAME, label), row("publish", EVERYWHERE, "0"),
                Fact("", button=Button("Publish to CUCM", "submit", action="publish", form="publish-form"))], id="publish"))
        return groups, own

    @staticmethod
    def _service_problems(service: PhoneService, key: str, url: str) -> list[str]:
        """What is wrong with a CUCM service that opens (or opened) an additional directory."""
        out = []
        if service.key != key:
            out.append(f"Its URL no longer opens this directory ({service.url or 'empty'}): subscriptions keep the old URL "
                       "and show it until “Update Subscriptions” in CUCM.")
        if not service.directories:
            out.append("Its Service Type is not “Directories”: the phones do not list it under their Directories button.")
        if not service.xml:
            out.append("Its Service Category is not “XML Service”.")
        if url and service.key == key and not service.url_ok(url):
            secure = service.secure_url
            out.append(f"Its URL is not Cisco PDM's: {service.url or ''}"
                       + (f" (secure: {secure})" if secure and secure != service.url else ""))
        return out

    @staticmethod
    def _subscription_groups(cucm: Mapping[str, Any]) -> list[Group]:
        """Who lists it: CUCM's subscriptions (none for Enterprise Subscription), one row per
        subscription: a device may have two (its list and a Service URL button)."""
        if not cucm["published"]:
            return []
        several = len(cucm["published"]) > 1
        rows = [
            (sub.device, sub.description, sub.model or "", sub.pool or "",
             "Extension Mobility Profile" if sub.profile else "Phone", *([service.name] if several else []), "; ".join(notes))
            for sub, service, notes in cucm["subscriptions"]
        ]
        return [Group("Subscriptions in CUCM", grid=Grid(
            ("Device", "Description", "Model", "Device Pool", "Type", *(["Service"] if several else []), "Note"), rows,
            empty="All phones show it (Enterprise Subscription): CUCM has no subscriptions to list." if cucm["everywhere"]
            else "No device is subscribed to its service."))]

    # ----- actions ------------------------------------------------------

    async def _action(self, request: Request, *, max_files: int = 0, max_fields: int = 20, max_part_size: int = 4096,
                      max_size: int = pages.FORM_SIZE, keep_token: bool = False):
        """Checks for a form post on a directory (/ui/n/<digits>/... or /ui/s/<key>/...)."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return None, None, None, refused
        number = await self._key(session, request)
        if number is None:
            return None, None, None, await self._not_found(session, request)
        form, refused = await self.read_form(
            request, session, max_files=max_files, max_fields=max_fields, back=self._path(number),
            max_part_size=max_part_size, max_size=max_size, keep_token=keep_token)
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
        labels = await asyncio.to_thread(store.labels)
        stored_label = labels.get(number) or ""
        stored_sort = await asyncio.to_thread(store.directory_sort, number)
        # Only what the admin changed on the page is written: another admin may have changed
        # the other setting since the page was shown, and that must not be undone.
        label_was = form.get("label_was")
        shown_label = stored_label if label_was is None else clean_text(str(label_was))
        sort_was = str(form.get("sort_was") or "")
        shown_sort = sort_was if sort_was in SORTS else stored_sort
        # A field that the form does not have keeps its value.
        typed = forms.read([SHARED_LABEL if shared else LINE_LABEL, SORT], form)
        errors = dict(typed.errors)
        label = clean_text(typed.values.get("label", shown_label))
        sort = typed.values.get("sort", shown_sort)
        new_label = label if label != shown_label and label != stored_label else None
        new_sort = sort if sort != shown_sort and sort != stored_sort else None
        if shared and new_label is not None and not errors:
            problem = shared_label_problem(new_label, [v for k, v in labels.items() if is_shared(k) and k != number])
            if problem:
                errors["label"] = LABEL_PROBLEMS[problem]
        if errors:
            return await self._directory_page(session, number, 400, where="directory", typed=typed.texts, errors=errors,
                                              hidden={"label_was": shown_label, "sort_was": shown_sort})
        if new_label is None and new_sort is None:
            session.flash.append(("info", texts.NO_CHANGE))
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
        if new_sort is not None:
            log.info("%s sorted the directory %s by %s", session.userid, number, new_sort)
        session.flash.append(("info", texts.UPDATED))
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

    async def _read_csv(self, upload: UploadFile) -> tuple[str, CsvResult | None, str]:
        """An uploaded CSV file: (its name, what it holds, ""), or (its name, None, why it is refused)."""
        data = await upload.read(MAX_BYTES + 1)
        await upload.close()
        filename = clean_text(upload.filename.replace("\\", "/").rsplit("/", 1)[-1])[:SOURCE_NAME_MAX] or "contacts.csv"
        cfg = self.state.cfg
        try:
            return filename, await asyncio.to_thread(parse_csv, data, cfg.general.default_region,
                                                     cfg.phones.outside_prefix), ""
        except CsvError as exc:
            return filename, None, f"File refused: {exc}."

    def _csv_loaded(self, session: Session, number: str, filename: str, result: CsvResult, before: set[str]) -> None:
        """After a file's contacts were stored: the log, the lines that were skipped, what changed."""
        log.info("%s loaded %d contacts into %s (%s)", session.userid, len(result.contacts), number, filename)
        if result.skipped:
            details = "; ".join(result.warnings[:5])
            skipped = plural("{n} line skipped: {details}", "{n} lines skipped: {details}", result.skipped)
            session.flash.append(("warning", skipped.format(n=result.skipped, details=details)))
        self._report_changes(session, number, before, result.contacts, "file")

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
                request, max_files=1, max_fields=MAX_FORM_FIELDS, max_part_size=MANUAL_PART, max_size=MAX_UPLOAD,
                keep_token=True)
        else:
            session, refused = await self._guard(request, post=False)
            number = form = None
            if refused is None:
                number = await self._key(session, request)
                if number is None:
                    return await self._not_found(session, request)
        if refused is not None:
            return refused
        kinds = self._source_kinds()
        kind = str((form if form is not None else request.query_params).get("kind") or "")
        kind = kind if kind in kinds else ""

        async def page(status: int = 200, name: str = "", errors: Mapping[str, str] | None = None, **more: Any) -> Response:
            return await self._source_new_page(session, number, kind, status, name=name, errors=errors or {}, **more)

        if form is None:
            if kind in GENERATED:
                catalog = await self._gen_catalog(session, kind)
                return await page(gen=self._gen_context(kind, number, GENERATED_DEFAULTS[kind], catalog=catalog))
            return await page()
        token = str(form.get("form") or "")
        if kind not in ("manual", STALWART_KIND, *GENERATED) and not session.use_form(token):  # a file is acted on once
            return self._redirect(self._path(number))
        if not kind:
            return await page(400, errors={"kind": texts.required(KIND.label)})
        if kind in GENERATED:
            if not _gen_complete(kind, form):
                return self.refusal(request, 400, INCOMPLETE)
            return await self._gen_new(kind, session, number, form, page)
        if kind == STALWART_KIND:
            return await self._book_new(session, number, form, page)
        store = self.state.store
        name = _source_name(form)
        if kind == "manual":
            text = manual.normalize(str(form.get("text") or ""))
            result, error, problems = self._parse_manual(text)
            if result is None:
                return await page(400, name, {"text": error}, text=text, problems=problems)
            name = name or SOURCE_KINDS["manual"]
            if not session.use_form(token):  # the same text sent twice (double click): saved once
                return self._redirect(self._path(number))
            try:
                source_id = await asyncio.to_thread(
                    store.add_source, number, "manual", name, owner=session.userid,
                    settings=manual.settings_for(text), contacts=result.contacts,
                )
            except StoreError as exc:  # an additional directory deleted meanwhile
                return self._gone(session, number, exc)
            log.info("%s added manual source %d %r to %s: %d entries", session.userid, source_id, name, number,
                     len(result.contacts))
            session.flash.append(("info", texts.ADDED))
            self._report_changes(session, number, set(), result.contacts, "text")
            return self._redirect(f"/src/{source_id}")
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            return await page(400, name, {"file": texts.required(CSV_FILE.label)})
        filename, result, error = await self._read_csv(upload)
        if result is None:
            return await page(400, name, {"file": error})
        try:
            source_id = await asyncio.to_thread(
                store.add_source, number, "csv", name or filename, owner=session.userid, settings={"file": filename},
                contacts=result.contacts, message=skipped_note(result.skipped),
            )
        except StoreError as exc:  # an additional directory deleted meanwhile
            return self._gone(session, number, exc)
        session.flash.append(("info", texts.ADDED))
        self._csv_loaded(session, number, filename, result, set())
        return self._redirect(f"/src/{source_id}")

    async def _source_new_page(
        self, session: Session, number: str, kind: str, status: int = 200, *, name: str = "",
        errors: Mapping[str, str], text: str = "", problems: Sequence[str] = (), gen: Mapping[str, Any] | None = None,
        chosen: str = "",
    ) -> Response:
        """“Add a New Source”: the type first, sent with GET as CUCM's “Next”; then the form of this type."""
        label = (await asyncio.to_thread(self.state.store.labels)).get(number)
        path = self._path(number)
        kinds = self._source_kinds()
        directory = Fact("Directory", _directory_name(number, label), to=path)
        common = {"title": SOURCE_TITLE, "topic": SOURCE_TOPIC, "new": True,
                  "related": [(_directory_target(number), "Back To Directory")]}
        if not kind:
            return self.page(
                "ciscoapps/form.html", session, status, **common, buttons=[Button("Next", "next", action="next")],
                messages=[("error", next(iter(errors.values())))] if errors else [],
                groups=[Group("Source Information", [directory, Row(replace(KIND, choices=tuple(kinds.items())),
                                                                    next(iter(kinds)), errors.get("kind", ""))])],
                save=f"{path}/src/new", method="get")
        empty = {"csv": "the file's name", STALWART_KIND: "the address book's name"}.get(kind, _quoted(SOURCE_KINDS[kind]))
        rows: list[Row | Fact] = [Row(replace(SOURCE_NAME, required=False, after=f"(empty: {empty})"), name,
                                      errors.get("name", ""))]
        groups: list[Group] = []
        messages: list[tuple[str, str]] = []
        buttons, related = [SAVE], common.pop("related")
        shared = is_shared(number)
        if kind == "csv":
            rows.append(File(CSV_FILE, error=errors.get("file", ""), note=f"{CSV_FORM} {MANY_PHONES}" if shared else ""))
        elif kind == "manual":
            rows.append(self._entries_row(number, text, errors.get("text", ""), problems))
        elif kind == STALWART_KIND:
            options, messages = await self._book_choices(session)
            offered = {value for value, _text in options}
            rows.append(Row(replace(BOOK, choices=(("", "-- Not Selected --"), *options)),
                            chosen if chosen in offered else "", errors.get("book", ""), note=ONE_PERSON if shared else ""))
            related = [*related, ("stalwart", BOOKS_TITLE)]
            if not options:
                rows[-1] = Fact(BOOK.label, NO_BOOK, to="/stalwart")
                buttons = []
        else:
            rows += self._gen_rows(gen, errors)
            groups = self._gen_groups(gen)
            messages = [("warning", note) for note in gen["notes"]]
            buttons.append(PREVIEW_BUTTON)
        if errors:
            fields = [SOURCE_NAME, *(row.field for row in rows if isinstance(row, Row))]
            messages = [("error", forms.refused(errors, fields, new=True)), *messages]
        return self.page(
            "source.html", session, status, **common, buttons=buttons, related=related, messages=messages,
            groups=[Group("Source Information", [directory, Fact("Source Type", kinds[kind],
                                                                 more=Cell("Change the Source Type", to=f"{path}/src/new"))]),
                    Group("Source Configuration", rows), *groups],
            save=f"{path}/src/new", hidden={"kind": kind}, upload=True)

    @staticmethod
    def _entries_row(number: str, text: str, error: str, problems: Sequence[str]) -> Area:
        """“Entries”: the text of a “Manual Entries” source."""
        note = f"{ENTRIES.note} {MANY_PHONES}" if is_shared(number) else ""
        return Area(ENTRIES, text, "\n".join(problems) or error, note=note, lines=16, cols=72)

    async def source_page(self, request: Request) -> Response:
        """A source's configuration page, as CUCM's Directory Number Configuration."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        return await self._source_view(session, source)

    async def _source_view(
        self, session: Session, source: SourceRow, status: int = 200, *, name: str | None = None,
        text: str | None = None, revision: int | None = None, errors: Mapping[str, str] | None = None,
        problems: Sequence[str] = (), theirs: str | None = None, gen: Mapping[str, Any] | None = None,
        messages: Iterable[tuple[str, str]] = (),
    ) -> Response:
        """A source's page; after a refusal, with what the admin typed. `theirs`: the text another admin saved
        meanwhile, to compare."""
        store = self.state.store
        errors = errors or {}
        kind, number = source.kind, source.number
        label = (await asyncio.to_thread(store.labels)).get(number)
        path, here = self._path(number), f"/src/{source.id}"
        order = [s.id for s in await asyncio.to_thread(store.sources, number)]
        book = self._book_context(source) if kind == STALWART_KIND else None
        stored_text = manual.text_of(source.settings) if kind == "manual" else None
        fixed = kind == "manual" and stored_text is None  # saved by another version of Cisco PDM
        if gen is None and kind in GENERATED:
            gen = self._gen_context(kind, number, _gen_values_of(kind, source.settings), source_id=source.id)
        hidden: dict[str, str] = {"dir": number}
        if (kind == "manual" and not fixed) or gen is not None:
            # The revision the source was read at: a save over another admin's newer one is refused.
            rev = source.settings.get("rev", 0)
            hidden["revision"] = str((rev if isinstance(rev, int) else 0) if revision is None else revision)

        configuration: list[Row | Fact] = [
            Fact("Source Name", source.label) if fixed else
            Row(SOURCE_NAME, source.label if name is None else name, errors.get("name", ""))]
        groups: list[Group] = []
        lines = [*messages]
        if kind == "csv":
            configuration.append(File(NEW_CSV_FILE, error=errors.get("file", ""), note=(
                f"{CSV_FORM} Save then replaces all the contacts of this source." + (f" {MANY_PHONES}" if is_shared(number) else ""))))
        elif fixed:
            configuration.append(Fact("", "This source was saved by another version of Cisco PDM: it cannot be changed here.",
                                      icon="warning"))
        elif kind == "manual":
            configuration.append(self._entries_row(number, stored_text if text is None else text, errors.get("text", ""),
                                                   problems))
            if theirs is not None:
                groups.append(Group(f"Version Saved by {source.owner or 'the Other Administrator'}", log=theirs))
        elif gen is not None:
            configuration += self._gen_rows(gen, errors)
            groups += self._gen_groups(gen)
            lines += [("warning", note) for note in gen["notes"]]
        if errors:
            fields = [row.field for row in configuration if isinstance(row, Row)]
            lines.insert(0, ("error", forms.refused(errors, fields)))
        return self.page(
            "source.html", session, status, title=SOURCE_TITLE, topic=SOURCE_TOPIC,
            buttons=[*([] if fixed else [SAVE]), delete(f"{here}/delete"), *([PREVIEW_BUTTON] if gen is not None else []),
                     add_new(f"{path}/src/new")],
            related=[(_directory_target(number), "Back To Directory"), (_list_target(number), BACK_TO_LIST),
                     *([("stalwart", BOOKS_TITLE)] if book is not None and self._any_server() else [])],
            messages=lines,
            groups=[
                Group("Source Information", self._source_facts(source, label, book, gen)),
                Group("Order in the Directory", [self._order_fact(source, order)]),
                Group("Source Configuration", configuration), *groups,
                await asyncio.to_thread(self._contacts_group, source)],
            save=f"{here}/save", hidden=hidden, upload=True)

    def _source_facts(self, source: SourceRow, label: str | None, book: Mapping[str, Any] | None,
                      gen: Mapping[str, Any] | None) -> list[Fact]:
        """“Source Information”: where a source is, what it is, and what its last reading gave."""
        facts = [Fact("Directory", _directory_name(source.number, label), to=self._path(source.number)),
                 Fact("Source Type", SOURCE_KINDS.get(source.kind, source.kind))]
        again, state = "", ""
        in_error = Fact("State", "in error (see the note)", icon="warning")
        if book is not None:
            # A book its owner shares with Cisco PDM in Stalwart, read-only: Cisco PDM reads it, never writes.
            facts += [
                Fact("Server", f"{book['server']} ({book['url']})") if book["url"] else
                Fact("Server", f"{book['server']}: no longer exists in Cisco PDM (System > Stalwart Servers)", icon="warning"),
                Fact("Owner", f"{book['owner_name']} ({book['owner']})" if book["owner_name"] else book["owner"] or "?"),
                Fact("Address Book", "?" if book["name"] is None else book["name"]),
                Fact("Read from Stalwart", self.when(book["read_at"]) if book["read_at"] else "not yet"),
                *([Fact("Connection", book["paused"], icon="warning")] if book["paused"] else []),
            ]
            again = "Read Stalwart Again"
            state = ("not read yet" if source.status == "new" else
                     f"up to date: read from Stalwart every {book['every']} minutes" if book["every"] else "read from Stalwart")
        elif gen is not None:
            again = "Read CUCM Again"
            state = ("not computed yet" if source.status == "new" else
                     f"up to date: computed from CUCM every {gen['every']} minutes")
        if source.settings.get("file"):
            facts.append(Fact("Last Imported File", source.settings["file"]))
        facts += [
            Fact("Contacts", source.contacts), Fact("Modified By", source.owner or ""),
            Fact("Updated", self.when(source.synced_at or source.created_at), button=Button(
                again, "refresh", post=f"/src/{source.id}/refresh", hidden={"dir": source.number}) if again else None),
        ]
        if state:
            facts.append(in_error if source.status == "error" else Fact("State", state))
        if source.message:
            facts.append(Fact("Note", source.message))
        return facts

    @staticmethod
    def _order_fact(source: SourceRow, order: Sequence[int]) -> Buttons:
        """“Move Up” and “Move Down”: only where the source can go."""
        position = order.index(source.id) + 1 if source.id in order else 1

        def move(word: str, to: str) -> Button:
            return Button(word, post=f"/src/{source.id}/move", hidden={"to": to, "dir": source.number})

        return Buttons("Position", f"Source [{position}] of {len(order)}", buttons=[
            *([move("Move Up", "up")] if position > 1 else []),
            *([move("Move Down", "down")] if position < len(order) else [])])

    def _contacts_group(self, source: SourceRow) -> Group:
        """This source's entries as the directory's phones list them: an entry another source also has is shown once on
        the phones (with the first source's name). Reads the whole directory: run it in a worker thread."""
        entries = [r for r in self._page_rows(source.number) if any(sid == source.id for sid, _label in r.sources)]

        def note(row: PageRow) -> str:
            first, first_label = row.sources[0]
            if first != source.id:
                return f"name given by the source {_quoted(first_label)}, placed before"
            others = ", ".join(_quoted(label) for sid, label in row.sources if sid != source.id)
            return f"also in {others}" if others else ""

        return Group(
            "Source Contacts", text=[f"The first {PREVIEW} of {len(entries)}."] if len(entries) > PREVIEW else [],
            grid=Grid(("Name on Phone", "Dialed Number", "Note"),
                      [(r.name, r.telephone, note(r)) for r in entries[:PREVIEW]],
                      empty="This source has not been read yet." if source.status == "new" else "No contacts."))

    async def source_save(self, request: Request) -> Response:
        """The source page's "Save": its name and, when a file was chosen, the
        file that replaces its contacts."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        back = f"/src/{source.id}"
        form, refused = await self.read_form(
            request, session, back=back, max_files=1, max_fields=MAX_FORM_FIELDS, max_part_size=MANUAL_PART,
            max_size=MAX_UPLOAD, keep_token=source.kind == "manual" or source.kind in GENERATED)
        if refused is not None:
            return refused
        if source.kind == "manual":
            return await self._manual_save(session, source, form)
        if source.kind in GENERATED:
            if not _gen_complete(source.kind, form):
                return self.refusal(request, 400, INCOMPLETE)
            return await self._gen_save(session, source, form)
        name = _source_name(form)
        upload = form.get("file")
        upload = upload if isinstance(upload, UploadFile) and upload.filename else None
        errors: dict[str, str] = {}
        filename, result = "", None
        if not name:
            errors["name"] = texts.required(SOURCE_NAME.label)
        if upload is not None and source.kind != "csv":
            # Only a CSV source takes a file; other kinds will be filled from their own settings.
            errors["file"] = "This source is not a CSV file: no file was imported."
        elif upload is not None:
            filename, result, error = await self._read_csv(upload)
            if error:
                errors["file"] = error
        if errors:  # nothing is saved, not even the name
            return await self._source_view(session, source, 400, name=name, errors=errors)
        store = self.state.store
        try:
            if name != source.label:
                await asyncio.to_thread(store.rename_source, source.id, name, session.userid)
                log.info("%s renamed source %d of %s to %r", session.userid, source.id, source.number, name)
            if result is not None:
                before = await asyncio.to_thread(store.source_numbers, source.id)
                await asyncio.to_thread(
                    store.replace_contacts, source.id, result.contacts, message=skipped_note(result.skipped),
                    by=session.userid, settings={**source.settings, "file": filename},
                )
        except StoreError as exc:  # the source (or its additional directory) went meanwhile
            log.warning("%s could not change source %d: %s", session.userid, source.id, exc)
            session.flash.append(("error", SOURCE_GONE))
            return self._redirect(self._back(source.number))
        session.flash.append(("info", texts.NO_CHANGE if name == source.label and result is None else texts.UPDATED))
        if result is not None:
            self._csv_loaded(session, source.number, filename, result, before)
        return self._redirect(back)

    async def _manual_save(self, session: Session, source: SourceRow, form) -> Response:
        """“Save” on a “Manual Entries” source: its name and its text. A text
        with a line to correct, or one another admin changed meanwhile, is shown again
        as typed, and nothing is saved."""
        back = f"/src/{source.id}"
        store = self.state.store
        name = _source_name(form)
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
            return await self._source_view(session, source, 400, name=name, text=text, revision=revision,
                                           errors={"name": texts.required(SOURCE_NAME.label)})
        try:
            if text == stored:  # the name only (or nothing)
                if name == source.label:
                    session.use_form(token)
                    session.flash.append(("info", texts.NO_CHANGE))
                elif not session.use_form(token):  # sent twice: done once
                    return self._redirect(back)
                else:  # checked as a text save: a newer save by another admin is not undone
                    await asyncio.to_thread(store.rename_source, source.id, name, session.userid, revision)
                    log.info("%s renamed source %d of %s to %r", session.userid, source.id, source.number, name)
                    session.flash.append(("info", texts.UPDATED))
                return self._redirect(back)
            result, error, problems = self._parse_manual(text)
            if result is None:
                return await self._source_view(session, source, 400, name=name, text=text, revision=revision,
                                               errors={"text": error}, problems=problems)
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
            return await self._source_view(
                session, fresh, 409, name=name, text=text, revision=rev if isinstance(rev, int) else 0,
                theirs=manual.text_of(fresh.settings), messages=[("error", (
                    "Update failed. This source was changed meanwhile by {who}: your text was not saved. It is kept below, "
                    "with their version under it to compare. Save will replace their version with yours."
                ).format(who=exc.by or ANOTHER_ADMIN))])
        except StoreError as exc:  # the source (or its additional directory) went meanwhile
            log.warning("%s could not change source %d: %s", session.userid, source.id, exc)
            session.flash.append(("error", SOURCE_GONE))
            return self._redirect(self._back(source.number))
        log.info("%s changed manual source %d %r of %s: %d entries", session.userid, source.id, name,
                 source.number, len(result.contacts))
        session.flash.append(("info", texts.UPDATED))
        self._report_changes(session, source.number, before, result.contacts, "text")
        return self._redirect(back)

    async def source_move(self, request: Request) -> Response:
        """“Move Up” / “Move Down” on a source's page: its place in the directory's order
        (the first source that has a number names it on the phones)."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        back = f"/src/{source.id}"
        form, refused = await self.read_form(request, session, back=back)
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
        session.flash.append(("info", texts.UPDATED if moved else texts.NO_CHANGE))
        return self._redirect(back)

    # ----- “CUCM Lines”, “CUCM Users”: sources computed from CUCM ----------

    async def _gen_catalog(self, session: Session, kind: str):
        """The catalog with what `kind` is built from (read now, within
        pages.WAIT_SECONDS, when no such source made the job read it yet). None, with
        the reason in a message, if it cannot be read."""
        users = kind == "cucm_users"
        catalog = self.state.catalog
        if catalog is not None and catalog.lines_read and (catalog.users_read or not users):
            return catalog
        if self.state.axl is None:
            return None
        try:
            return await self.bounded(session, self.state.load_catalog(lines=True, users=users), CUCM_BUSY)
        except Exception as exc:
            text = ("Cisco PDM cannot read CUCM's users ({error})." if users
                    else "Cisco PDM cannot read CUCM's lines ({error}).")
            session.flash.append(("error", text.format(error=str(exc) or type(exc).__name__)))
            return None

    def _gen_context(self, kind: str, number: str, values: dict, *, catalog=None, source_id: int | None = None,
                     preview: dict | None = None, problems: Sequence[str] = ()) -> dict:
        """What a generated source's form shows: its choices (partitions with their DNs,
        LDAP directories with their users...), “Available Fields” with an example
        from CUCM, and a preview. `catalog`: the one the request read (its preview's),
        else the service's latest. `problems`: the corrections that cannot be read, a line each."""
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
        notes = []
        if not ready:
            notes.append(f"Cisco PDM has not been able to read CUCM's {'users' if users else 'lines'} yet: the numbers and the "
                         "preview come with the next read.")
        if catalog is not None and "partitions" in catalog.refused:
            notes.append("CUCM refused the list of partitions: only the partitions already chosen are offered.")
        context = {
            "kind": kind, "ready": ready, "options": options, "dial": values["dial"], "names": values["names"],
            "fixes": values["fixes"], "problems": problems, "preview": preview, "source_id": source_id, "notes": notes,
            "every": max(1, round(self.state.cfg.cucm.inventory_refresh_seconds / 60)),
        }
        samples: list[dict] = []
        if users:
            user_counts = catalog.user_counts() if ready else {}
            ldap_names = list(catalog.ldap_names if catalog else ())
            ldap_names += [n for n in values["ldap"] if n not in ldap_names]
            ldap_known = catalog is not None and "ldap" not in catalog.refused
            if catalog is not None and "ldap" in catalog.refused:
                notes.append("CUCM refused the list of LDAP directories: only those already chosen are offered.")
            context.update(
                ldap=[(n, user_counts.get(n, 0), n in values["ldap"], ldap_known and n not in catalog.ldap_names)
                      for n in ldap_names],
                all_ldap=values["all_ldap"], local=values["local"], local_count=user_counts.get(None, 0),
                numbers=[(n, label, n in values["numbers"], n in generated.PERSONAL)
                         for n, (_kind, label) in generated.USER_NUMBERS.items()],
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

    @staticmethod
    def _gen_rows(gen: Mapping[str, Any], errors: Mapping[str, str]) -> list[Row]:
        """The fields of a generated source (_gen_context). What was chosen and is gone from CUCM stays offered, and
        ticked."""
        def checks(key: str, label: str, choices: Iterable[tuple[str, str, bool]], **more: Any) -> Row:
            choices = list(choices)
            return Row(Field(key, label, "checks", tuple((value, word) for value, word, _on in choices), **more),
                       tuple(value for value, _word, on in choices if on), errors.get(key, ""))

        users = gen["kind"] == "cucm_users"
        lost = ": not found in CUCM"
        partitions = checks(
            "partition", "Line Partitions" if users else "Partitions",
            [(value or generated.NONE_PARTITION, f"{title} ({count} DN){lost if gone else ''}", on)
             for value, title, count, on, gone in gen["options"]], required=not users,
            note="" if gen["options"] else "No partition with DNs." if gen["ready"] else "The partitions come with the next read.")
        dial = Row(Field("dial", "Dialed Number for Lines" if users else "Dialed Number", "choice", DIAL), gen["dial"],
                   errors.get("dial", ""))
        if users:
            rows = [
                checks("ldap", "LDAP Directories", [
                    (name, f"{name} ({count} active {plural('user', 'users', count)}){lost if gone else ''}", on)
                    for name, count, on, gone in gen["ldap"]], required=True),
                Row(ALL_LDAP, "1" if gen["all_ldap"] else "0"),
                Row(Field("local", f"Local users, not from LDAP ({gen['local_count']} active)", "bool"),
                    "1" if gen["local"] else "0"),
                checks("number", "Numbers", [(value, f"{label} (personal number)" if personal else label, on)
                                             for value, label, on, personal in gen["numbers"]], required=True, note=PERSONAL),
                partitions, dial]
        else:
            rows = [partitions, Row(UNASSIGNED, "1" if gen["unassigned"] else "0"), dial]
        return [*rows, Area(NAMES, gen["names"], errors.get("names", "")),
                Area(FIXES, gen["fixes"], "\n".join(gen["problems"]) or errors.get("fixes", ""), lines=4)]

    @staticmethod
    def _gen_groups(gen: Mapping[str, Any]) -> list[Group]:
        """After the fields of a generated source: “Preview”, once asked for, and “Available Fields”."""
        fields = Group("Available Fields", grid=Grid(
            ("Field", "Meaning", "Example"),
            [(f"{{{name}}}", meaning, example) for name, meaning, example in gen["fields"]]))
        preview = gen["preview"]
        if preview is None:
            return [fields]
        sentences: list[Any] = [Cell(preview["error"], icon="error")] if preview["error"] else []
        if preview["counts"] or not preview["error"]:
            sentences += [_counted(preview), *preview["notes"]]
        rows = [(row.name, row.telephone, *where) for row, where in preview["rows"]]
        return [Group("Preview", text=sentences, grid=None if preview["error"] else Grid(
            ("Name on Phone", "Dialed Number", *preview["headers"]), rows, empty="No entry.")), fields]

    def _gen_settings(self, kind: str, values: dict):
        """The posted form as a definition: (settings, {}) when it can be saved; else
        (None or the settings, what is wrong by field; for the corrections, how many: _fix_lines() says each one)."""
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
        except naming.NamingError as exc:
            return None, {"names": str(exc)}
        except generated.SettingsError as exc:  # under the first field that can be the reason
            if values["dial"] not in dict(DIAL):
                field = "dial"
            elif kind == "cucm_users" and not (values["all_ldap"] or values["ldap"] or values["local"]):
                field = "ldap"
            elif kind == "cucm_users" and not set(values["numbers"]) & set(generated.USER_NUMBERS):
                field = "number"
            else:
                field = "partition"
            return None, {field: str(exc)}
        if settings.fix_problems:
            n = len(settings.fix_problems)
            return settings, {"fixes": plural("{n} line of Corrections to correct (under the text): nothing was saved.",
                                              "{n} lines of Corrections to correct (under the text): nothing was saved.",
                                              n).format(n=n)}
        return settings, {}

    @staticmethod
    def _fix_lines(settings: Any) -> list[str]:
        """The corrections that cannot be read, one by one, for the lines under their text."""
        found = settings.fix_problems if settings is not None else ()
        more = len(found) - FIXES_SHOWN
        return [*(f"Line {p.line}: {p.text}" for p in found[:FIXES_SHOWN]),
                *([plural("… and {n} other", "… and {n} others", more).format(n=more)] if more > 0 else [])]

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
        name = _source_name(form)
        values = _gen_values(kind, form)
        settings, errors = self._gen_settings(kind, values)
        catalog = await self._gen_catalog(session, kind)
        if form.get("action") == PREVIEW_BUTTON.action or errors:
            preview = None
            if settings is not None and catalog is not None:
                preview = await asyncio.to_thread(self._gen_preview, kind, number, None, settings, catalog)
            return await page(400 if errors else 200, name, errors,
                              gen=self._gen_context(kind, number, values, catalog=catalog, preview=preview,
                                                    problems=self._fix_lines(settings)))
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
        session.flash.append(("info", texts.ADDED))
        await self._gen_fill(session, source_id, catalog)
        return self._redirect(f"/src/{source_id}")

    async def _gen_fill(self, session: Session, source_id: int, catalog) -> None:
        """Compute a generated source now (from the catalog just read); the page says when that did not give its
        entries."""
        if catalog is None:
            self.state.wake_sources()
            session.flash.append(("warning", FILLED_LATER))
            return
        source = await asyncio.to_thread(self.state.store.source, source_id)
        if source is None:
            return
        await asyncio.to_thread(self.state.sync_source, source, catalog)
        source = await asyncio.to_thread(self.state.store.source, source_id)
        if source is not None and source.status == "error":
            session.flash.append(("error", SAVED_IN_ERROR.format(message=source.message)))

    async def _gen_save(self, session: Session, source: SourceRow, form) -> Response:
        """“Save” (or “Preview”) on a generated source's page. A source another
        admin saved meanwhile is not overwritten unseen (its revision)."""
        kind = source.kind
        back = f"/src/{source.id}"
        name = _source_name(form)
        values = _gen_values(kind, form)
        settings, errors = self._gen_settings(kind, values)
        if not name:
            errors = {"name": texts.required(SOURCE_NAME.label), **errors}
        field = str(form.get("revision") or "")
        revision = int(field) if ID_RE.match(field) else -1
        catalog = await self._gen_catalog(session, kind)
        if form.get("action") == PREVIEW_BUTTON.action or errors:
            preview = None
            if settings is not None and catalog is not None:
                preview = await asyncio.to_thread(self._gen_preview, kind, source.number, source.id, settings, catalog)
            context = self._gen_context(kind, source.number, values, catalog=catalog, source_id=source.id, preview=preview,
                                        problems=self._fix_lines(settings))
            return await self._source_view(session, source, 400 if errors else 200, name=name, revision=revision,
                                           errors=errors, gen=context)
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
            rev = fresh.settings.get("rev", 0)
            context = self._gen_context(kind, source.number, values, catalog=catalog, source_id=source.id)
            return await self._source_view(
                session, fresh, 409, name=name, revision=rev if isinstance(rev, int) else 0, gen=context,
                messages=[("error", (
                    "Update failed. This source was changed meanwhile by {who}: nothing was saved. The page keeps your "
                    "choices. Save will replace their version with yours.").format(who=exc.by or ANOTHER_ADMIN))])
        except StoreError as exc:  # gone meanwhile
            log.warning("%s could not change source %d: %s", session.userid, source.id, exc)
            session.flash.append(("error", SOURCE_GONE))
            return self._redirect(self._back(source.number))
        log.info("%s changed “%s” source %d of %s: %r, %s", session.userid, SOURCE_KINDS[kind], source.id,
                 source.number, name, json.dumps(settings.to_json(), ensure_ascii=False))
        self._log_personal(session, source.id, source.number, settings, source.settings)
        session.flash.append(("info", texts.UPDATED))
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
        _form, refused = await self.read_form(request, session, back=back)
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
        """The source page's "Delete": the question (GET), then the deletion, as CUCM's Delete."""
        session, source, refused = await self._source(request)
        if refused is not None:
            return refused
        here = f"/src/{source.id}"
        number = source.number
        status, messages, form = 200, [], None
        if request.method == "POST":
            form, refused = await self.read_form(request, session, back=here)
            if refused is not None:
                return refused
            source = await asyncio.to_thread(self.state.store.source, source.id)  # as it is now: the form took its time
            if source is None:
                session.flash.append(("error", SOURCE_GONE))
                return self._redirect(self._path(number))
            if _source_key(source) not in lists.selected(form):
                status, messages, form = 409, [("error", CHANGED_SINCE.format(record=source.label))], None
        if form is None:
            label = (await asyncio.to_thread(self.state.store.labels)).get(number)
            return self.question(
                session, status=status, title=SOURCE_TITLE, topic=SOURCE_TOPIC, question=texts.delete_one("Source"),
                button=Button("Delete", "delete"), path=f"{here}/delete", back=here,
                hidden={"dir": number, "selected": _source_key(source)},
                related=[(_directory_target(number), "Back To Directory"), (_list_target(number), BACK_TO_LIST)],
                messages=[("warning", SOURCE_LOST.get(source.kind, SOURCE_LOST["csv"])), *messages],
                legend="Source to Delete", facts=[
                    Fact("Source Name", source.label), Fact("Source Type", SOURCE_KINDS.get(source.kind, source.kind)),
                    Fact("Directory", _directory_name(number, label)), Fact("Contacts", source.contacts),
                    Fact("Modified By", source.owner or "")])
        await asyncio.to_thread(self.state.store.remove_source, source.id)
        log.info("%s removed source %d (%s) from %s", session.userid, source.id, source.label, number)
        session.flash.append(("info", texts.DELETED))
        return self._redirect(self._path(number))

    # ----- “Stalwart Address Book”: a book its owner shares with Cisco PDM, read-only --------

    def _any_server(self) -> bool:
        """At least one Stalwart server, as the service follows them (“Stalwart Servers”):
        “Stalwart Address Books” and the “Stalwart Address Book” sources need one."""
        sync = self.state.stalwart
        return sync is not None and bool(sync.servers)

    def _no_server(self, session: Session) -> Response:
        """“Stalwart Address Books” without a server: where to add one."""
        return self.page("ciscoapps/form.html", session, 404, title=BOOKS_TITLE, topic=BOOKS_TOPIC,
                         related=[("servers", "Stalwart Servers")],
                         messages=[("error", Cell(NO_STALWART, to=SERVERS_PATH))])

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
        """Read now (within pages.WAIT_SECONDS) the shared books of each server never read
        yet: a page about books must not stay empty until the job's first run ends."""
        sync = self.state.stalwart
        unread = [name for name, server in sync.servers.items() if server.discovery is None]
        if unread:  # discover() keeps its errors in ServerState.error: it never raises
            await self.bounded(session, asyncio.gather(*(sync.discover(name) for name in unread)), BOOKS_BUSY)

    async def _book_choices(self, session: Session) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """The books “Add a New Source” offers: every book shared read-only with Cisco PDM
        that Stalwart last listed, as "server|account|book" (JMAP ids and server names
        never hold a "|"); and what keeps a server's list from being complete, for the Status box."""
        await self._read_unread(session)
        options: list[tuple[str, str]] = []
        notes: list[str] = []
        for name, server in self.state.stalwart.servers.items():
            if server.paused:
                notes.append(self._paused_text(server))
            elif server.error:
                text = ("The last reading of Stalwart “{name}” failed ({error}): its address books are those of "
                        "the previous reading." if server.discovery
                        else "The last reading of Stalwart “{name}” failed ({error}).")
                notes.append(text.format(name=name, error=server.error))
            if server.discovery is None:
                if not server.error and not server.paused:
                    notes.append(f"Stalwart “{name}” has not been read yet.")
                continue
            options += [(f"{b.server}|{b.account_id}|{b.book_id}", _book_text(b)) for b in server.discovery.books]
        return options, [("warning", note) for note in notes]

    def _shared_book(self, server: str, account: str, book: str) -> SharedBook | None:
        """The book, if Stalwart listed it as shared read-only with Cisco PDM at its last read."""
        sync = self.state.stalwart
        state = sync.servers.get(server) if sync is not None else None
        if state is None or state.discovery is None:
            return None
        return next((b for b in state.discovery.books if (b.account_id, b.book_id) == (account, book)), None)

    async def _book_new(self, session: Session, number: str, form, page) -> Response:
        """“Add a New Source” of the kind “Stalwart Address Book”: the book chosen in the list,
        read at once (within pages.WAIT_SECONDS; it goes on if Stalwart takes longer)."""
        name = _source_name(form)
        choice = str(form.get(BOOK.name) or "")
        parts = choice.split("|")
        book = self._shared_book(*parts) if len(parts) == 3 else None
        if book is None:
            return await page(400, name, {"book": BOOK_GONE if choice else texts.required(BOOK.label)}, chosen=choice)
        if not session.use_form(str(form.get("form") or "")):  # sent twice: added once
            return self._redirect(self._path(number))
        name = name or book.name[:SOURCE_NAME_MAX]
        try:
            source_id = await self._add_book(session, number, book, name)
        except StoreError as exc:  # an additional directory deleted meanwhile
            return self._gone(session, number, exc)
        session.flash.append(("info", texts.ADDED))
        source = await self._fill_book(session, source_id)
        if source is not None and source.status == "error":
            session.flash.append(("error", SAVED_IN_ERROR.format(message=source.message)))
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
        """Read a new “Stalwart Address Book” source now, within pages.WAIT_SECONDS. Returns it as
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

        return await self.bounded(session, fill(), BOOK_BUSY)

    # ----- additional directories ----------------------------------------

    async def shared_home(self, request: Request) -> Response:
        """Find and List of the additional directories."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        listing = lists.listing(request.query_params, session.lists, "shared", path="/s/", columns=SHARED_COLUMNS,
                                search=("label",))
        shown = listing.show(
            await asyncio.to_thread(self.state.store.shared_directories),
            {"label": lambda r: r.label, "key": lambda r: r.number, "cucm": lambda r: self._cucm_summary(r.number)},
            {"sources": lambda r: r.sources, "contacts": lambda r: r.contacts})
        rows = [ListRow([Cell(r.label or r.number, to=self._path(r.number)), r.number, r.sources, r.contacts,
                         self._cucm_summary(r.number)], key=_directory_row_key(r, self.state.services)) for r in shown]
        return self.page(
            "ciscoapps/findlist.html", session, title=SHARED_LIST_TITLE, topic=SHARED_TOPIC, listing=listing, rows=rows,
            name="Additional Directories", object="Additional Directory", selected="/s/delete",
            buttons=list_buttons(listing, add="/s/new", select=True), messages=listing.result,
            empty="No additional directory yet.")

    async def shared_new(self, request: Request) -> Response:
        """"Add New": a page with the name only; "Save" creates the directory."""
        session, refused = await self._guard(request, post=request.method == "POST")
        if refused is not None:
            return refused

        def page(status: int = 200, label: str = "", error: str = "", text: str = "") -> Response:
            """`error`: what is wrong with the name; `text`: why it cannot be added now."""
            return self.page(
                "ciscoapps/form.html", session, status, title=SHARED_TITLE, topic=SHARED_TOPIC, new=True, buttons=[SAVE],
                related=[("shared", BACK_TO_LIST)],
                messages=[("error", f"Add failed. {error or text}")] if error or text else [],
                groups=[Group("Directory Information", [Row(SHARED_LABEL, label, error)])], save="/s/new")

        if request.method == "GET":
            return page()
        form, refused = await self.read_form(request, session, back="/s/")
        if refused is not None:
            return refused
        store = self.state.store
        existing = await asyncio.to_thread(store.shared_directories)
        typed = forms.read([SHARED_LABEL], form)
        if typed.absent:
            return self.refusal(request, 400, INCOMPLETE)
        shown = typed.texts["label"]
        if len(existing) >= MAX_SHARED:
            return page(400, shown, text=(
                f"There are already {MAX_SHARED} additional directories: that is the limit. Delete one to add another."))
        if typed.errors:
            return page(400, shown, typed.errors["label"])
        label = clean_text(typed.values["label"])
        problem = shared_label_problem(label, [r.label or "" for r in existing])
        if problem:
            return page(400, shown, LABEL_PROBLEMS[problem])
        try:
            key = await asyncio.to_thread(store.add_shared, label)
        except StoreError as exc:  # changed meanwhile (another editor)
            log.warning("%s could not add additional directory %r: %s", session.userid, label, exc)
            return page(409, shown, text="The directory could not be created: reload the list and try again.")
        log.info("%s created additional directory %s %r", session.userid, key, label)
        session.flash += [("info", texts.ADDED), ("info", (
            "To show it on phones, publish it to CUCM (“Publish to CUCM” below), then subscribe the phones to its service."))]
        return self._redirect(self._path(key))

    async def shared_delete(self, request: Request) -> Response:
        """“Delete Selected” on the additional directories' list: one question for all of them."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        form, refused = await self.read_form(request, session, back="/s/")
        if refused is not None:
            return refused
        rows = {r.number: r for r in await asyncio.to_thread(self.state.store.shared_directories)}
        again = form.get("action") == "yes"
        services = self.state.services
        found, lost = _ticked(form, {key: _directory_row_key(r, services) for key, r in rows.items()}, again=again)
        chosen = [rows[key] for key in found]
        if not chosen:
            session.flash += lost or [("error", texts.none_selected("Additional Directories"))]
            return self._redirect("/s/")
        if not again:
            return self._shared_question(session, chosen, path="/s/delete", back="/s/", title=SHARED_LIST_TITLE,
                                         several=True, messages=lost)
        session.flash += lost
        await self._shared_remove(session, chosen, services if form.get(ALSO_SERVICES.name) == "1" else None, several=True)
        return self._redirect("/s/")

    def _shared_question(self, session: Session, rows: Sequence[DirectoryRow], *, path: str, back: str, title: str,
                         several: bool, messages: Iterable[tuple[str, str]] = (), status: int = 200,
                         also: bool = True) -> Response:
        """Before additional directories are deleted: each one, the CUCM services that open it, and what is lost with
        them. `also`: the box that deletes these services too is ticked."""
        services = self.state.services
        contacts = sum(r.contacts for r in rows)
        lost = [plural("The sources and the {n} contact are deleted too.", "The sources and the {n} contacts are deleted too.",
                       contacts).format(n=contacts) + f" The phones that still show a deleted directory get “{GONE_ON_PHONES}”."]
        published = moved = False
        cells: dict[str, Cell | str] = {}
        for r in rows:
            if services is None:
                cells[r.number] = "not read from CUCM yet"
                continue
            opening = services.services(r.number)
            older = [s for s in services.related(r.number) if s.key != r.number]  # through an older copy of their URL
            published, moved = published or bool(opening), moved or bool(older)
            counts = [len(services.subscriptions_of(s.uuid)) for s in opening]
            cells[r.number] = _several([
                *(f"{_quoted(s.name)} ({n} {plural('subscription', 'subscriptions', n)})" if not s.enterprise else
                  f"{_quoted(s.name)} ({'all phones' if s.enabled else 'disabled'})"
                  for s, n in zip(opening, counts, strict=True)),
                *(f"{_quoted(s.name)}: now opens another URL, but subscriptions keep the old one" for s in older),
            ]) or "none"
        if services is None:
            lost.append("Cisco PDM has not read CUCM's services yet: if one of them opens a deleted directory, delete it in "
                        "CUCM too.")
        if moved:
            lost.append("Subscriptions keep an old URL that opens a deleted directory: click “Update Subscriptions” in CUCM, "
                        "on their service's page.")
        box: list[Row] = []
        if published and self.state.axl is not None:
            lost.append("CUCM restarts the phones that are subscribed to a service at once when the service is deleted.")
            box = [Row(ALSO_SERVICES, "1" if also else "0")]
        elif published:
            lost.append("The CUCM services stay in CUCM: delete them there too (Device > Device Settings > Phone Services), then "
                        "Apply Config.")
        if several:
            what = {"question": texts.delete_several("Additional Directories"),
                    "groups": [Group("Additional Directories to Delete", box, grid=Grid(
                        ("Display Name", "ID", "CUCM Services", "Sources", "Contacts"),
                        [(r.label or "", r.number, cells[r.number], r.sources, r.contacts) for r in rows]))]}
        else:
            r = rows[0]
            service = cells[r.number]
            what = {"question": texts.delete_one("Additional Directory"), "legend": "Additional Directory to Delete", "facts": [
                Fact("Display Name", r.label or ""), Fact("ID", r.number),
                Fact("CUCM Services", service.text, more=service.more) if isinstance(service, Cell) else
                Fact("CUCM Services", service), Fact("Sources", r.sources), Fact("Contacts", r.contacts), *box]}
        return self.question(
            session, status=status, title=title, topic=SHARED_TOPIC, button=Button("Delete", "delete"), path=path, back=back,
            hidden={"selected": [_directory_row_key(r, services) for r in rows]},
            related=[("shared", BACK_TO_LIST)], messages=[*(("warning", text) for text in lost), *messages], **what)

    async def _shared_remove(self, session: Session, rows: Sequence[DirectoryRow], services: PhoneServices | None, *,
                             several: bool) -> int | None:
        """Delete additional directories, each after its CUCM services when `services` (the ones that the question
        named); stops at the first refusal of CUCM, and says what was done. Returns how many are deleted; None while CUCM
        has not answered."""
        store = self.state.store

        async def finish() -> int:
            done, restarted, left, unread, failed = 0, False, [], False, False
            # Under the write lock: a publish still running ends first, and none can start
            # for these directories meanwhile (publish() checks that its own still exists).
            async with self.state.cucm_write_lock:
                for i, row in enumerate(rows):
                    key, label = row.number, row.label or row.number
                    if services is not None:  # its services first: if CUCM refuses, the directory stays
                        named = {(s.uuid, s.name): len(services.subscriptions_of(s.uuid)) for s in services.services(key)}
                        ended = await self._remove_services(session, row, named)
                        if ended is None:
                            failed = True
                            if rows[i + 1:]:
                                others = ", ".join(_quoted(r.label or r.number) for r in rows[i + 1:])
                                session.flash.append(("error", f"Nothing was done for the next ones: {others}."))
                            break
                        restarted = restarted or ended > 0
                    elif await self._changed_meanwhile(session, row):  # while CUCM answered for the ones before
                        failed = True
                        continue
                    if not await asyncio.to_thread(store.remove_shared, key):  # another admin, a moment before
                        session.flash.append(("error", texts.gone(label)))
                        failed = True
                        continue
                    done += 1
                    log.info("%s deleted additional directory %s %r (%d contacts)", session.userid, key, row.label,
                             row.contacts)
                    if services is None:  # else none is left: _remove_services() deleted them all
                        now = self.state.services  # read again by a publish or removal that just ended
                        unread = unread or now is None
                        left += [] if now is None else now.services(key)
            if several:
                session.flash.append(("info", texts.records_deleted(done)))
            elif not failed:
                session.flash.append(("info", texts.DELETED))
            if restarted:
                session.flash.append(("info", SUBSCRIBED_RESTART))
            if left:
                names = ", ".join(_quoted(s.name) for s in left)
                session.flash.append(("warning", (
                    f"Delete {names} in CUCM too (Device > Device Settings > Phone Services), then Apply Config: the phones "
                    f"that still show {plural('it', 'them', len(left))} get “{GONE_ON_PHONES}”.")))
            elif unread and done:  # CUCM not read yet: there may be some
                session.flash.append(("warning", SERVICES_UNKNOWN))
            return done

        return await self.bounded(session, finish(), (
            "CUCM is not answering yet: the deletion goes on (the CUCM services, then the directory). Refresh the list in a "
            "moment to see its result."))

    async def delete_directory(self, request: Request) -> Response:
        """The toolbar's "Delete": as CUCM's Delete, after a question (here a page).
        An additional directory, or a line directory that no line of CUCM carries
        any more (one a line still carries would only come back: remove its sources instead)."""
        if request.method == "POST":
            session, key, form, refused = await self._action(request)
        else:
            session, refused = await self._guard(request, post=False)
            key = form = None
            if refused is None:
                key = await self._key(session, request)
                if key is None:
                    return await self._not_found(session, request)
        if refused is not None:
            return refused
        shared = is_shared(key)
        store = self.state.store
        path = self._path(key)
        row = next((r for r in await asyncio.to_thread(store.directories) if r.number == key), None)
        if row is None:  # a line's number with nothing stored: nothing to delete
            return await self._not_found(session, request)
        services = self.state.services if shared else None
        # The answer to the question is for the directory that it named, not for what became of it since.
        changed = form is not None and _directory_row_key(row, services) not in lists.selected(form)
        status = 409 if changed else 200
        messages = [("error", CHANGED_SINCE.format(record=row.label or key))] if changed else []
        if shared:
            if form is None or changed:
                return self._shared_question(session, [row], path=f"{path}/delete", back=path, title=SHARED_TITLE,
                                             several=False, status=status, messages=messages,
                                             # Asked again: what was answered stays.
                                             also=form is None or form.get(ALSO_SERVICES.name) != "0")
            done = await self._shared_remove(session, [row], services if form.get(ALSO_SERVICES.name) == "1" else None,
                                             several=False)
            return self._redirect(path if done == 0 and await self._directory_exists(key) else "/s/")
        problem = self._still_carried(key)
        if problem:  # deleted only when no line carries it, for sure
            session.flash.append(("error", problem))
            return self._redirect(path)
        if form is None or changed:
            return self.question(
                session, status=status, title=LINE_TITLE, topic=LINE_TOPIC, question=texts.delete_one("Directory"),
                button=Button("Delete", "delete"), path=f"{path}/delete", back=path, related=[("lines", BACK_TO_LIST)],
                hidden={"selected": _directory_row_key(row)},
                messages=[("warning", self._line_lost([row])), *messages], legend="Directory to Delete",
                facts=[Fact("Number", key), Fact("Display Name", row.label or ""), Fact("Sources", row.sources),
                       Fact("Contacts", row.contacts)])
        if await asyncio.to_thread(store.remove_directory, key):
            self._log_line_deleted(session, row)
            session.flash.append(("info", texts.DELETED))
        else:  # another administrator, a moment before
            session.flash.append(("error", texts.gone(key)))
        return self._redirect("/n/")

    # ----- “Stalwart Address Books”: the books shared with Cisco PDM -----------

    async def stalwart_books(self, request: Request) -> Response:
        """“Stalwart Address Books”, read-only: each Stalwart server, the books shared with
        Cisco PDM (with the sources that read them), those it does not read and why, and the
        owners Stalwart could not list. Nothing of CUCM."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        if not self._any_server():
            return self._no_server(session)
        await self._read_unread(session)
        store = self.state.store
        labels = await asyncio.to_thread(store.labels)
        used: dict[tuple[str, str, str], list[Cell]] = {}
        for source in await asyncio.to_thread(store.stalwart_sources):
            ref = book_ref(source.settings)
            if ref is not None:
                used.setdefault((ref.server, ref.account, ref.book), []).append(self._source_cell(source, labels))
        return self.page(
            "ciscoapps/form.html", session, title=BOOKS_TITLE, topic=BOOKS_TOPIC, buttons=[BOOKS_REFRESH],
            related=[("servers", "Stalwart Servers")],
            groups=[group for server in self.state.stalwart.servers.values() for group in self._server_groups(server, used)])

    @staticmethod
    def _source_cell(source: SourceRow, labels: Mapping[str, str | None]) -> Cell:
        """A “Stalwart Address Book” source, where a page lists those of a server or of a book."""
        entries = f"{source.contacts} {plural('entry', 'entries', source.contacts)}"
        directory = _directory_name(source.number, labels.get(source.number))
        return Cell(f"{source.label} in {directory} ({entries}{', in error' if source.status == 'error' else ''})",
                    to=f"/src/{source.id}")

    def _server_groups(self, server: ServerState, used: Mapping[tuple[str, str, str], Sequence[Cell]]) -> list[Group]:
        """One server on “Stalwart Address Books”: its state, its readable books (each with the
        sources that read it), and what it does not read."""
        discovery = server.discovery
        name, url = server.cfg.name, server.cfg.url
        facts = [
            Fact("Server", url, to=f"{SERVERS_PATH}/{name}"),
            Fact("Cisco PDM's Account", discovery.own_name if discovery is not None else server.cfg.user),
            Fact("Read from Stalwart", self.when(_epoch_iso(server.read_at)) if server.read_at else "not yet"),
        ]
        if server.paused:
            facts.append(Fact("Connection", self._paused_text(server), icon="warning"))
        elif server.error:
            older = " (the list below is the one of the previous read)" if discovery is not None else ""
            facts.append(Fact("Last Error", f"{server.error}{older}", icon="warning"))
        books = Group(f"Stalwart {_quoted(name)}", facts, grid=Grid(
            ("Owner", "Address Book", "Used By"),
            [(f"{b.owner_name} ({b.owner})" if b.owner_name else b.owner, b.name, _several(used.get(b.key, [])) or "no source")
             for b in (discovery.books if discovery is not None else ())],
            empty="No address book is shared with Cisco PDM read-only on this server." if discovery is not None else
            "Cisco PDM has not been able to read this server yet."))
        if discovery is None:
            return [books]
        owners = {b.account_id: b.owner for b in (*discovery.books, *discovery.refused)}
        if discovery.unknown:
            cells = [f"{owners.get(account, account)}: {why}" for account, why in discovery.unknown.items()]
            facts.append(Fact("Owners Not Read", "Stalwart could not list their address books just now: their sources keep "
                                                 "their entries.", icon="warning", more=tuple(cells)))
        if discovery.notes:
            facts.append(Fact("Notes", discovery.notes[0], more=tuple(discovery.notes[1:])))
        if not discovery.refused:
            return [books]
        return [books, Group(f"Address Books Cisco PDM Does Not Read on {_quoted(name)}", grid=Grid(
            ("Owner", "Address Book", "Why"),
            [(r.owner, r.book_name or r.book_id or "(the whole account)", Cell(
                "shared with more rights than reading: ask its owner to share it again, read-only" if r.kind == "rights" else
                "listed as shared, but Cisco PDM cannot read it: ask its owner to share it again, read-only", more=r.reason))
             for r in discovery.refused]))]

    async def stalwart_refresh(self, request: Request) -> Response:
        """“Refresh” on “Stalwart Address Books”: read the books shared with Cisco PDM again now
        (each server at most once every few seconds; read-only)."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        if not self._any_server():
            return self._no_server(session)
        sync = self.state.stalwart
        _form, refused = await self.read_form(request, session, back="/stalwart")
        if refused is not None:
            return refused
        names = list(sync.servers)
        was_paused = {name for name, server in sync.servers.items() if server.paused}
        done = await self.bounded(session, asyncio.gather(*(sync.discover(n) for n in names)), BOOKS_BUSY)
        if done is None:
            return self._redirect("/stalwart")
        for name in names:
            server = sync.servers.get(name)
            if server is None:  # deleted on its page meanwhile
                session.flash.append(("info", f"The Stalwart server “{name}” was deleted meanwhile."))
                continue
            if name in was_paused and not server.paused:  # the pause was lifted: read the sources now
                server.wake.set()
            if server.paused:
                session.flash.append(("warning", self._paused_text(server)))
            elif server.error:
                session.flash.append(("error", f"The reading of Stalwart “{name}” failed: {server.error}"))
            elif server.discovery is not None:
                count = len(server.discovery.books)
                session.flash.append(("info", plural(
                    "Stalwart “{name}” read again: {n} address book shared with Cisco PDM read-only.",
                    "Stalwart “{name}” read again: {n} address books shared with Cisco PDM read-only.", count,
                ).format(name=name, n=count)))
        return self._redirect("/stalwart")

    # ----- an additional directory's CUCM service: the admin site's writes to CUCM (the directory sync
    # job writes too, by itself once started: cucm/linejob.py, System > Directory Sync Jobs) ---

    def _cucm_unwritable(self, session: Session, key: str) -> bool:
        """Say why Cisco PDM cannot write the service now, if it cannot."""
        if self.state.axl is None:
            session.flash.append(("error", "CUCM is not set up yet in Cisco Apps Administration: nothing was written."))
            return True
        if not self._service_url(key):
            session.flash.append(("error", "web.phone_base_url is not set: the phones would not reach Cisco PDM. "
                                           "Nothing was written."))
            return True
        return False

    @staticmethod
    def _left(started: float) -> float:
        """What a page that started waiting at `started` (monotonic) may still wait: two
        reads in one request (a Stalwart server applied, then its connection tested) share
        pages.WAIT_SECONDS."""
        return max(1.0, pages.WAIT_SECONDS - (time.monotonic() - started))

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
        user = self.state.shared.api_user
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

    def _cucm_question(self, session: Session, key: str, label: str, action: str, question: str, button: str,
                       hidden: Mapping[str, str], facts: Iterable[tuple[str, str]],
                       messages: Iterable[tuple[str, str]] = ()) -> Response:
        """Before Cisco PDM writes in CUCM: what it is going to do. `action`: "publish", "update" or "remove"."""
        path = self._path(key)
        return self.question(
            session, title=SHARED_TITLE, topic=SHARED_TOPIC, question=question,
            button=Button(button, "delete" if action == "remove" else "submit"), path=f"{path}/cucm/{action}", back=path,
            hidden={"confirm": "1", **hidden}, related=[("shared", BACK_TO_LIST)], messages=messages,
            legend=f"Additional Directory {_quoted(label)}: Service in CUCM", facts=[Fact(what, text) for what, text in facts])

    async def cucm_publish(self, request: Request) -> Response:
        """“Publish to CUCM”: create the directory's IP Phone Service (after a question)."""
        session, key, form, refused = await self._action(request)
        if refused is not None:
            return refused
        back = self._path(key)
        name = clean_text(str(form.get("name") or ""))
        everywhere = form.get("everywhere") == "1"
        problem = service_name_problem(name)
        if problem is not None:
            return await self._directory_page(
                session, key, 400, where="publish", typed={"name": name, "everywhere": "1" if everywhere else "0"},
                errors={"name": SERVICE_NAME_PROBLEMS[problem]})
        if self._cucm_unwritable(session, key):
            return self._redirect(back)
        url = self._service_url(key)
        if form.get("confirm") != "1":
            label = (await asyncio.to_thread(self.state.store.labels)).get(key) or key
            return self._cucm_question(
                session, key, label, "publish", "You are about to create this phone service in CUCM. " + (
                    "It will be on all phones, after Apply Config or a restart; this choice cannot change later (the "
                    "service would have to be deleted and created again). Continue?" if everywhere else
                    "Then subscribe the wanted phones (and the Extension Mobility profiles) to it in CUCM: “On All "
                    "Phones” can no longer be chosen. Continue?"),
                "Publish to CUCM", {"name": name, "everywhere": "1" if everywhere else ""}, [
                    ("Service Name", name), ("ASCII Service Name", ascii_service_name(name)),
                    ("Service Description", service_description(key)), ("Service URL", url),
                    ("Service Category", "XML Service"), ("Service Type", "Directories"), ("Enable", "Yes"),
                    ("Enterprise Subscription", "Yes: on all phones" if everywhere
                     else "No: on the phones you subscribe to it in CUCM"),
                ])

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
                    session.flash += [("info", texts.ADDED), ("info", f"Service “{name}” created in CUCM. " + (
                        "The phones will show it after Apply Config or a restart." if everywhere else
                        "Now subscribe the wanted phones to it in CUCM, then Apply Config."))]
                finally:
                    await self._read_after_write()

        await self.bounded(session, publish(), CUCM_BUSY)
        return self._redirect(back)

    async def cucm_update(self, request: Request) -> Response:
        """“Update in CUCM”: the service's name and enabled state, and Cisco PDM's
        URL, type and category (after a question showing each change)."""
        session, key, form, refused = await self._action(request)
        if refused is not None:
            return refused
        back = self._path(key)
        uuid = normalize_uuid(str(form.get("uuid") or ""))
        # The page has a form per service: the fields of the second one have another name.
        n = str(form.get("n") or "")
        n = n.replace(".", "-") if re.fullmatch(r"\.[0-9]{1,3}", n) else ""
        name = clean_text(str(form.get(f"name{n}") or ""))
        enabled = form.get(f"enabled{n}") == "1"
        problem = service_name_problem(name)
        if problem is not None:
            return await self._directory_page(
                session, key, 400, where=uuid, typed={
                    "name": name, "enabled": "1" if enabled else "0",
                    **{was: str(form.get(was) or "") for was in ("was_name", "was_enabled")}},
                errors={"name": SERVICE_NAME_PROBLEMS[problem]})
        if self._cucm_unwritable(session, key):
            return self._redirect(back)
        if form.get("confirm") != "1":  # the question shows CUCM as it is now
            services = await self.bounded(session, self._fresh_services(session), CUCM_BUSY)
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
            session.flash.append(("info", texts.NO_CHANGE))
            return self._redirect(back)
        if form.get("confirm") != "1":
            label = (await asyncio.to_thread(self.state.store.labels)).get(key) or key
            count = len(services.subscriptions_of(uuid))
            copies = [("warning", plural(
                "Its {n} subscription keeps its copy of the old name and the old URL: then click “Update Subscriptions” on "
                "the service's page in CUCM.",
                "Its {n} subscriptions keep their copy of the old name and the old URL: then click “Update Subscriptions” on "
                "the service's page in CUCM.", count).format(n=count))]
            return self._cucm_question(
                session, key, label, "update", f"You are about to change the service “{service.name}” in CUCM. Continue?",
                "Update in CUCM", {
                    "uuid": uuid, "name": name, "enabled": "1" if enabled else "", "was_name": service.name,
                    "was_enabled": "1" if service.enabled else ""},
                [(what, f"{old} → {new}") for what, old, new in shown],
                copies if count and ("newServiceName" in fields or "serviceUrl" in fields) else [])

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
                    session.flash.append(("info", texts.NO_CHANGE))
                    return
                try:
                    await self.state.axl.update_phone_service(uuid, changes)
                except Exception as exc:
                    log.warning("%s could not update CUCM service %s (%s): %s", session.userid, uuid, key, exc)
                    self._write_failed(session, exc, "update")
                else:
                    log.info("%s updated CUCM service %r (%s) of additional directory %s: %s", session.userid,
                             current.name, uuid, key, ", ".join(sorted(changes)))
                    session.flash.append(("info", texts.UPDATED))
                    if services.subscriptions_of(uuid) and ("newServiceName" in changes or "serviceUrl" in changes):
                        session.flash.append(("info", (
                            f"Click “Update Subscriptions” on the page of the service “{name}” in CUCM, for its "
                            "subscriptions.")))
                finally:
                    await self._read_after_write()

        await self.bounded(session, update(), CUCM_BUSY)
        return self._redirect(back)

    async def cucm_remove(self, request: Request) -> Response:
        """“Delete from CUCM”: delete the service, and with it its subscriptions (after a question)."""
        session, key, form, refused = await self._action(request)
        if refused is not None:
            return refused
        back = self._path(key)
        uuid = normalize_uuid(str(form.get("uuid") or ""))
        if self._cucm_unwritable(session, key):
            return self._redirect(back)
        if form.get("confirm") != "1":  # the question counts the subscriptions as they are now
            services = await self.bounded(session, self._fresh_services(session), CUCM_BUSY)
            if services is None:
                return self._redirect(back)
            service = self._own_service(services, uuid, key)
            if service is None:
                session.flash.append(("error", SERVICE_GONE))
                return self._redirect(back)
            label = (await asyncio.to_thread(self.state.store.labels)).get(key) or key
            count = len(services.subscriptions_of(uuid))
            return self._cucm_question(
                session, key, label, "remove", texts.delete_one("IP Phone Service"), "Delete from CUCM",
                {"uuid": uuid, "count": str(count), "was_name": service.name,
                 "was_enabled": "1" if service.enabled else ""}, [
                    ("Service Name", service.name), ("Service URL", service.url or ""),
                    ("Enterprise Subscription", "Yes" if service.enterprise else "No"), ("Subscriptions", str(count))],
                [("warning", (ON_ALL_PHONES if service.enterprise and service.enabled and not count else
                              "No phone is subscribed to it. The directory stays in Cisco PDM." if count == 0 else plural(
                    "Its {n} subscription is deleted too: CUCM restarts that phone at once, and it no longer lists the "
                    "service. The directory stays in Cisco PDM.",
                    "Its {n} subscriptions are deleted too: CUCM restarts those phones at once, and they no longer list the "
                    "service. The directory stays in Cisco PDM.", count)).format(n=count))])

        count_field = str(form.get("count") or "")
        confirmed = int(count_field) if ID_RE.match(count_field) else 0

        async def remove() -> None:
            async with self.state.cucm_write_lock:
                services = await self._fresh_services(session)
                if services is None:
                    return
                current = self._own_service(services, uuid, key)
                if current is None:
                    session.flash.append(("error", SERVICE_GONE))
                    return
                if self._changed_since(current, form):  # renamed since: not the service that the question named
                    session.flash.append(("error", CUCM_CHANGED))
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
                    session.flash += [("info", texts.DELETED), *([("info", SUBSCRIBED_RESTART)] if count else [])]
                finally:
                    await self._read_after_write()

        await self.bounded(session, remove(), CUCM_BUSY)
        return self._redirect(back)

    async def _changed_meanwhile(self, session: Session, row: DirectoryRow) -> bool:
        """Whether an additional directory being deleted got another name or other sources since the question, and says so."""
        now = next((r for r in await asyncio.to_thread(self.state.store.shared_directories) if r.number == row.number), None)
        if now is None or _directory_row_key(now) == _directory_row_key(row):
            return False
        session.flash.append(("error", CHANGED_SINCE.format(record=row.label or row.number)))
        return True

    async def _remove_services(self, session: Session, row: DirectoryRow, named: Mapping[tuple[str, str], int]) -> int | None:
        """Delete the CUCM services that open an additional directory being deleted (the caller holds cucm_write_lock), all of
        them among those that the question named (`named`: {(uuid, name): its number of subscriptions}). Returns how many
        subscriptions went with them when none is left (then the directory may go); None, with the reason, if one stays."""
        key, label = row.number, row.label or row.number
        stays = ("error", f"The directory {_quoted(label)} was not deleted.")
        services = await self._fresh_services(session)
        if services is None:
            session.flash.append(stays)
            return None
        if await self._changed_meanwhile(session, row):
            return None
        unseen = [s.name for s in services.services(key) if (s.uuid, s.name) not in named]
        if unseen:
            session.flash += [("error", f"CUCM now has another service that opens {_quoted(label)}, which the question did "
                                        f"not name: {', '.join(_quoted(name) for name in unseen)}. Try again."), stays]
            await self._read_after_write()  # the next question names it
            return None
        grown = [s.name for s in services.services(key) if len(services.subscriptions_of(s.uuid)) > named[s.uuid, s.name]]
        if grown:  # CUCM would restart phones that the question did not count
            session.flash += [("error", f"More devices are subscribed to {', '.join(_quoted(name) for name in grown)} than "
                                        "the question said. Try again."), stays]
            await self._read_after_write()
            return None
        removed: list[str] = []
        ended = 0
        try:
            for service in services.services(key):
                await self.state.axl.remove_phone_service(service.uuid)
                removed.append(service.name)
                ended += len(services.subscriptions_of(service.uuid))
                log.info("%s deleted CUCM service %r (%s) with additional directory %s %r, with %d subscription(s)",
                         session.userid, service.name, service.uuid, key, label,
                         len(services.subscriptions_of(service.uuid)))
        except Exception as exc:
            log.warning("%s could not delete a CUCM service of %s: %s", session.userid, key, exc)
            self._write_failed(session, exc, "remove_service")
            if removed:
                names = ", ".join(_quoted(name) for name in removed)
                session.flash.append(("error", f"Already deleted from CUCM: {names}."))
            if ended:
                session.flash.append(("info", SUBSCRIBED_RESTART))
            session.flash.append(stays)
            return None
        finally:
            await self._read_after_write()
        return ended

    async def cucm_refresh(self, request: Request) -> Response:
        """“Refresh” in an additional directory's “CUCM Service”: read CUCM's phone
        services and subscriptions again now (read-only)."""
        session, key, _form, refused = await self._action(request)
        if refused is not None:
            return refused
        try:  # well within the proxy's timeout; the read goes on if it takes longer
            error = await asyncio.wait_for(asyncio.shield(self.state.reload_services()), pages.WAIT_SECONDS)
        except TimeoutError:
            session.flash.append(
                ("warning", "CUCM is not answering yet: the reading goes on, refresh the page in a moment.")
            )
            return self._redirect(self._path(key))
        if error is not None:
            reason = str(error) or type(error).__name__
            session.flash.append(("error", f"Reading CUCM's services failed: {reason}"))
        return self._redirect(self._path(key))

    # ----- “Stalwart Servers” (System): the servers Cisco PDM reads, with their app passwords ---

    async def stalwart_servers(self, request: Request) -> Response:
        """“Stalwart Servers”: Find and List of the Stalwart servers Cisco PDM reads, with
        what the service last read from each and the sources that name it."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        sources = await self._sources_by_server()
        stored = await asyncio.to_thread(self.state.store.stalwart_servers)
        reads = {row.config.name: self._server_read(row.config.name) for row in stored}
        listing = lists.listing(request.query_params, session.lists, "servers", path=SERVERS_PATH, columns=SERVER_COLUMNS,
                                search=("name", "url", "user"))

        def state(name: str) -> str:
            read = reads[name]
            return ("paused: Stalwart refuses the app password" if read["paused"] else "in error" if read["error"] else
                    f"read {self.when(read['read_at'])}" if read["read_at"] else "never read")

        def state_order(row: StalwartServerRow) -> tuple[int, str]:
            """What needs a look first, then the servers that were read, then those that never were."""
            read = reads[row.config.name]
            return 0 if read["paused"] or read["error"] else 1 if read["read_at"] else 2, read["read_at"] or ""

        def books(row: StalwartServerRow) -> int:
            found = reads[row.config.name]["books"]
            return -1 if found is None else found

        rows = []
        for row in listing.show(
                stored, {"name": lambda r: r.config.name, "url": lambda r: r.config.url, "user": lambda r: r.config.user},
                {"every": lambda r: r.config.refresh_seconds, "state": state_order, "books": books,
                 "sources": lambda r: len(sources.get(r.config.name, ()))}):
            cfg = row.config
            read, theirs = reads[cfg.name], sources.get(cfg.name, ())
            rows.append(ListRow([
                Cell(cfg.name, to=f"{SERVERS_PATH}/{cfg.name}"), cfg.url, cfg.user, f"{_minutes(cfg.refresh_seconds)} min",
                Cell(state(cfg.name), icon="warning") if read["paused"] or read["error"] else state(cfg.name),
                "" if read["books"] is None else read["books"], len(theirs)], key=_server_key(row, theirs)))
        return self.page(
            "ciscoapps/findlist.html", session, title=SERVERS_TITLE, topic=SERVER_TOPIC, listing=listing, rows=rows,
            name="Stalwart Servers", object="Stalwart Server", selected=f"{SERVERS_PATH}/delete",
            buttons=list_buttons(listing, add=f"{SERVERS_PATH}/new", select=True), messages=listing.result,
            empty="No Stalwart server yet.")

    async def stalwart_servers_delete(self, request: Request) -> Response:
        """“Delete Selected” on the Stalwart servers' list."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        form, refused = await self.read_form(request, session, back=SERVERS_PATH)
        if refused is not None:
            return refused
        sources = await self._sources_by_server()
        rows = {r.config.name: r for r in await asyncio.to_thread(self.state.store.stalwart_servers)}
        keys = {name: _server_key(r, sources.get(name, ())) for name, r in rows.items()}
        again = form.get("action") == "yes"
        found, lost = _ticked(form, keys, again=again)
        if not found:
            session.flash += lost or [("error", texts.none_selected("Stalwart Servers"))]
            return self._redirect(SERVERS_PATH)
        if not again:
            theirs = [source for name in found for source in sources.get(name, ())]
            return self.question(
                session, title=SERVERS_TITLE, topic=SERVER_TOPIC, question=texts.delete_several("Stalwart Servers"),
                button=Button("Delete", "delete"), path=f"{SERVERS_PATH}/delete", back=SERVERS_PATH,
                related=[("servers", BACK_TO_LIST)], messages=[("warning", self._server_lost(theirs, len(found))), *lost],
                hidden={"selected": [keys[name] for name in found]},
                groups=[Group("Stalwart Servers to Delete", grid=Grid(
                    ("Name", "Address", "Cisco PDM Account", "Sources"),
                    [(name, rows[name].config.url, rows[name].config.user, len(sources.get(name, ()))) for name in found])),
                    *await self._sources_group(theirs)])
        done = 0
        for name in found:
            if await self._server_removed(session, rows[name]):
                done += 1
            else:
                lost.append(("error", texts.gone(name)))
        session.flash += [("info", texts.records_deleted(done)), *lost]
        if self.state.stalwart is not None:
            await self._apply_servers(session)
        return self._redirect(SERVERS_PATH)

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

    async def _server(self, request: Request) -> tuple[Session | None, StalwartServerRow | None, Response | None]:
        """The Stalwart server a /ui/stalwart/servers/<name> address names."""
        session, refused = await self._guard(request, post=request.method == "POST")
        if refused is not None:
            return None, None, refused
        name = request.path_params["name"]
        row = await asyncio.to_thread(self.state.store.stalwart_server, name)
        if row is None and request.method == "POST":
            # A form of a server page that is gone (deleted meanwhile, or the second click of a
            # double click on “Delete”): back to the list, not to a 404.
            form = await request.form(max_files=0, max_fields=20, max_part_size=4096)
            if session.check_csrf(str(form.get("csrf") or "")):
                if session.use_form(str(form.get("form") or "")):  # not a resent form: say why
                    session.flash.append(("error", SERVER_GONE))
                return session, None, self._redirect(SERVERS_PATH)
        if row is None:
            return session, None, self.missing(session, title=SERVER_TITLE, key=name, topic=SERVER_TOPIC,
                                               related=[("servers", BACK_TO_LIST)])
        return session, row, None

    async def _server_view(
        self, session: Session, status: int = 200, *, row: StalwartServerRow | None,
        shown: Mapping[str, str] | None = None, errors: Mapping[str, str] | None = None, revision: int | None = None,
        typed: bool = False, error: str = "",
    ) -> Response:
        """A Stalwart server's page (row None: “Add New”); after a refusal, with
        what was typed (`shown`), but never the app password (`typed`: one was, to type again)."""
        new = row is None
        errors = errors or {}
        if errors:
            error = forms.refused(errors, SERVER_FIELDS, new=new)
        values = {"minutes": str(SERVER_MINUTES.default)} if new else {
            "url": row.config.url, "user": row.config.user, "minutes": str(_minutes(row.config.refresh_seconds))}
        values.update(shown or {})
        password = SERVER_PASSWORD
        kept = ""
        path = f"{SERVERS_PATH}/new" if new else f"{SERVERS_PATH}/{row.config.name}"
        if not new and row.password_set_at:
            kept = f"set on {self.when(row.password_set_at)}" + (f" by {row.password_set_by}" if row.password_set_by else "")
        elif not new:
            password = replace(password, required=False, note="None is saved: Cisco PDM cannot connect.")

        def field(f: Field) -> Row:
            return Row(f, values.get(f.key, ""), errors.get(f.key, ""))

        groups = [
            Group("Stalwart Server Information", [
                field(SERVER_NAME) if new else Fact(SERVER_NAME.label, row.config.name), field(SERVER_URL),
                field(SERVER_MINUTES)]),
            Group("Account Information", [field(SERVER_USER), Row(
                password, "", errors.get("password", "") or (texts.NOT_KEPT if typed else ""), set_info=kept)]),
        ]
        buttons = [SAVE]
        if not new:
            groups.insert(0, Group("Real-time Status", await self._server_facts(row)))
            buttons += [delete(f"{path}/delete"), Button("Test Connection", "test", post=f"{path}/test"),
                        add_new(f"{SERVERS_PATH}/new")]
        return self.page(
            "ciscoapps/form.html", session, status, title=SERVER_TITLE, topic=SERVER_TOPIC, new=new, buttons=buttons,
            related=[("servers", BACK_TO_LIST), *([("stalwart", BOOKS_TITLE)] if self._any_server() else [])],
            messages=[("error", error)] if error else [], groups=groups, save=path if new else f"{path}/save",
            # The revision the server was read at: a save over another admin's newer one is refused.
            hidden={} if new else {"revision": str(row.rev if revision is None else revision)})

    async def _server_facts(self, row: StalwartServerRow) -> list[Fact]:
        """What the service last read from a server, and the sources that read it."""
        name = row.config.name
        read = self._server_read(name)
        read_at = self.when(read["read_at"]) if read["read_at"] else ""
        labels = await asyncio.to_thread(self.state.store.labels)
        sources = [self._source_cell(s, labels) for s in await asyncio.to_thread(self.state.store.stalwart_sources, name)]
        if read["paused"]:
            facts = [Fact("State", read["paused"], icon="warning")]
        elif read["error"]:
            facts = [Fact("State", f"the last read failed: {read['error']}", icon="warning"),
                     *([Fact("Last Successful Read", read_at)] if read_at else [])]
        else:
            facts = [Fact("State", f"read {read_at}, then every {_minutes(row.config.refresh_seconds)} minutes" if read_at else
                          "never read" if self.state.stalwart is not None else
                          "never read (Cisco PDM does not connect to Stalwart from here)")]
        if read["account"]:
            facts.append(Fact("Account Seen by Stalwart", read["account"]))
        if read["books"] is not None:
            facts.append(Fact("Shared Address Books", f"{read['books']} read-only", to="/stalwart"))
        by = f" by {row.updated_by}" if row.updated_by else ""
        return [*facts, Fact("Stalwart Address Book Sources", sources[0].text, to=sources[0].to, more=tuple(sources[1:]))
                if sources else Fact("Stalwart Address Book Sources", "no sources"),
                Fact("Added", self.when(row.created_at)), Fact("Modified", self.when(row.updated_at) + by)]

    @staticmethod
    def _server_checks(form, others: list[StalwartConfig], *, name: str | None = None) -> tuple[
            StalwartConfig | None, str, forms.Typed]:
        """A server's settings as typed, checked as config.stalwart_config does (against the
        other servers), and its app password (required for a new server; else empty keeps the
        stored one): (the configuration, or None; the password, "" when none was typed; what the form holds).
        `name`: a saved server's, which does not change. Never log the password, show it or put it back in a page."""
        def app_password(field: Field, value: Any) -> str | None:
            if field is not SERVER_PASSWORD or (name is not None and not str(value).strip()):
                return None
            try:
                check_app_password(str(value).strip(), "the app password typed")
            except SecretError:
                return field.error
            return None

        typed = forms.read(SERVER_FIELDS if name is None else SERVER_FIELDS[1:], form,
                           kept=() if name is None else ("password",), check=app_password)
        if typed.absent:
            return None, "", typed
        # The white space around it is dropped (an app password has none: a copy and paste may add some).
        password = str(form.get(SERVER_PASSWORD.name) or "").strip()
        values, errors = typed.values, typed.errors
        if name is None and values.get("name") in SERVER_RESERVED:
            errors["name"] = texts.not_valid(SERVER_NAME.label, SERVER_ERRORS["name_reserved"].format(name=values["name"]))
        cfg = None
        if not {"name", "url", "user", "minutes"} & set(errors):
            own = values["name"] if name is None else name
            try:
                cfg = stalwart_config(own, values["url"], values["user"], values["minutes"] * 60, others=others)
            except StalwartProblem as problem:
                key, text = _server_problem(problem, own, values["user"], others)
                errors[key] = text
        return (None if errors else cfg), password, typed

    async def stalwart_server_new(self, request: Request) -> Response:
        """“Add New”: a server's name (fixed once added), its address, Cisco PDM's
        account there with its app password, and how often it is read. “Save” adds
        it; the service follows it at once, and the connection is tested."""
        session, refused = await self._guard(request, post=request.method == "POST")
        if refused is not None:
            return refused
        if request.method == "GET":
            return await self._server_view(session, row=None)
        form, refused = await self.read_form(request, session, back=SERVERS_PATH, keep_token=True)
        if refused is not None:
            return refused
        started = time.monotonic()
        store = self.state.store
        others = [r.config for r in await asyncio.to_thread(store.stalwart_servers)]
        cfg, password, typed = self._server_checks(form, others)
        if typed.absent:
            return self.refusal(request, 400, INCOMPLETE)
        if cfg is None:
            return await self._server_view(session, 400, row=None, shown=typed.texts, errors=typed.errors,
                                           typed=bool(password))
        if not session.use_form(str(form.get("form") or "")):  # sent twice (double click): added once
            return self._redirect(SERVERS_PATH)
        try:
            await asyncio.to_thread(store.add_stalwart_server, cfg, password, session.userid)
        except StoreError as exc:  # the same name or account, added meanwhile by another admin
            log.warning("%s could not add Stalwart server %s: %s", session.userid, cfg.name, exc)
            return await self._server_view(session, 409, row=None, shown=typed.texts, typed=True,
                                           error=f"Add failed. {SERVER_TAKEN}")
        del password
        # A new app password: an old refused-login pause of this login (a server deleted and
        # added again) ends, as when a server's password is replaced.
        if self.state.stalwart is not None:
            await self.state.stalwart.forget_pause(cfg)
        log.info("%s added Stalwart server %s: %s, account %s, read every %d min", session.userid, cfg.name, cfg.url,
                 cfg.user, _minutes(cfg.refresh_seconds))
        session.flash.append(("info", texts.ADDED))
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
        form, refused = await self.read_form(request, session, back=back, keep_token=True)
        if refused is not None:
            return refused
        started = time.monotonic()
        store = self.state.store
        field = str(form.get("revision") or "")
        revision = int(field) if ID_RE.match(field) else -1  # anything else: a conflict, not a crash
        others = [r.config for r in await asyncio.to_thread(store.stalwart_servers) if r.config.name != name]
        cfg, password, typed = self._server_checks(form, others, name=name)
        if typed.absent:
            return self.refusal(request, 400, INCOMPLETE)
        if cfg is None:
            return await self._server_view(session, 400, row=row, shown=typed.texts, errors=typed.errors, revision=revision,
                                           typed=bool(password))
        old = row.config
        if cfg.url != old.url and not password:
            # A stored app password only ever goes to the address it was typed for: sent to a new
            # (perhaps mistyped) host, it would be given away.
            return await self._server_view(session, 400, row=row, shown=typed.texts, errors={"password": NEW_ADDRESS},
                                           revision=revision)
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
            session.flash.append(("info", texts.NO_CHANGE))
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
            return await self._server_view(session, 409, row=fresh, typed=bool(password),
                                           error=texts.changed_meanwhile("This Stalwart server", exc.by or ""))
        except StoreError as exc:  # deleted meanwhile, or its account now another server's
            log.warning("%s could not change Stalwart server %s: %s", session.userid, name, exc)
            fresh = await asyncio.to_thread(store.stalwart_server, name)
            if fresh is None:
                session.flash.append(("error", SERVER_GONE))
                return self._redirect(SERVERS_PATH)
            return await self._server_view(session, 409, row=fresh, shown=typed.texts, revision=revision,
                                           typed=bool(password), errors={"user": texts.not_unique(SERVER_USER.label)})
        new_password = bool(password)
        del password
        log.info("%s changed Stalwart server %s (%s, account %s): %s", session.userid, name, cfg.url, cfg.user,
                 ", ".join(changes))
        session.flash.append(("info", texts.UPDATED))
        await self._server_applied(session, name, started, test=moved or new_password, wake=moved or new_password)
        return self._redirect(back)

    async def stalwart_server_test(self, request: Request) -> Response:
        """“Test Connection” on a server's page: Cisco PDM logs in and lists the books
        shared with it (read-only), now."""
        session, row, refused = await self._server(request)
        if refused is not None:
            return refused
        back = f"{SERVERS_PATH}/{row.config.name}"
        _form, refused = await self.read_form(request, session, back=back)
        if refused is not None:
            return refused
        await self._test_server(session, row.config.name)
        return self._redirect(back)

    @staticmethod
    def _server_lost(sources: Sequence[SourceRow], servers: int = 1) -> str:
        """What the deletion of Stalwart servers takes with them."""
        entries = sum(s.contacts for s in sources)
        what = ""
        if sources:
            what = plural(
                "The “Stalwart Address Book” source below is deleted too, with its entries ({entries}): the phones will no "
                "longer show them. ",
                "The {n} “Stalwart Address Book” sources below are deleted too, with their entries ({entries}): the phones "
                "will no longer show them. ", len(sources)).format(n=len(sources), entries=entries)
        return plural("The app password is deleted too. ", "The app passwords are deleted too. ", servers) + what + (
            "The address books stay in Stalwart: to get them back, add the server again, then each address book as a source.")

    async def _sources_group(self, sources: Sequence[SourceRow]) -> list[Group]:
        """The sources that go with Stalwart servers: they are listed, so none goes unseen."""
        if not sources:
            return []
        labels = await asyncio.to_thread(self.state.store.labels)
        return [Group("Sources to Delete", grid=Grid(("Source", "Directory", "Entries"), [
            (Cell(s.label, to=f"/src/{s.id}"),
             Cell(_directory_name(s.number, labels.get(s.number)), to=self._path(s.number)), s.contacts) for s in sources]))]

    async def _server_removed(self, session: Session, row: StalwartServerRow) -> bool:
        """Delete a server, its app password and its sources with their entries (someone's own contacts must not stay with
        nothing reading them). False: another admin did, a moment before."""
        cfg = row.config
        removed = await asyncio.to_thread(self.state.store.remove_stalwart_server, cfg.name)
        if removed is None:
            return False
        log.info("%s deleted Stalwart server %s (%s, account %s), its app password and %d “Stalwart Address Book” "
                 "source(s) with their entries", session.userid, cfg.name, cfg.url, cfg.user, removed)
        return True

    async def stalwart_server_delete(self, request: Request) -> Response:
        """“Delete” on a server's page, after a question that lists its “Stalwart Address Book”
        sources: they go with it, with their entries, as does its app password. The books stay in Stalwart."""
        session, row, refused = await self._server(request)
        if refused is not None:
            return refused
        cfg = row.config
        back = f"{SERVERS_PATH}/{cfg.name}"
        form = None
        if request.method == "POST":
            form, refused = await self.read_form(request, session, back=back)
            if refused is not None:
                return refused
            row = await asyncio.to_thread(self.state.store.stalwart_server, cfg.name)  # as it is now: the form took its time
            if row is None:
                session.flash.append(("error", SERVER_GONE))
                return self._redirect(SERVERS_PATH)
            cfg = row.config
        sources = (await self._sources_by_server()).get(cfg.name, [])
        key = _server_key(row, sources)
        status, messages = 200, []
        if form is not None:
            field = str(form.get("count") or "")
            confirmed = int(field) if ID_RE.match(field) else -1
            # The question was for this server and these sources, not for one added since under the same name.
            if key in lists.selected(form) and len(sources) <= confirmed:
                if not await self._server_removed(session, row):
                    session.flash.append(("error", texts.gone(cfg.name)))
                    return self._redirect(SERVERS_PATH)
                session.flash.append(("info", texts.DELETED))
                if self.state.stalwart is not None:
                    await self._apply_servers(session)
                return self._redirect(SERVERS_PATH)
            status = 409  # a source added since the question would go unseen
            messages = [("error", plural(
                "This server now has {n} “Stalwart Address Book” source, not {confirmed}: nothing was deleted. "
                "Check below, then try again.",
                "This server now has {n} “Stalwart Address Book” sources, not {confirmed}: nothing was deleted. "
                "Check below, then try again.", len(sources),
            ).format(n=len(sources), confirmed=confirmed) if 0 <= confirmed < len(sources) else CHANGED_SINCE.format(
                record=cfg.name))]
        return self.question(
            session, status=status, title=SERVER_TITLE, topic=SERVER_TOPIC, question=texts.delete_one("Stalwart Server"),
            button=Button("Delete", "delete"), path=f"{back}/delete", back=back, related=[("servers", BACK_TO_LIST)],
            messages=[("warning", self._server_lost(sources)), *messages],
            hidden={"count": str(len(sources)), "selected": key}, legend="Stalwart Server to Delete",
            facts=[Fact("Name", cfg.name), Fact("Address", cfg.url), Fact("Cisco PDM Account", cfg.user)],
            groups=await self._sources_group(sources))

    async def _server_applied(self, session: Session, name: str, started: float, *, test: bool, wake: bool = False) -> None:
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
        if test:
            await self._test_server(session, name, self._left(started), fresh=True)
        server = self.state.stalwart.servers.get(name)
        if wake and server is not None and not server.paused:  # after the test: it would wait for the job's read
            server.wake.set()

    async def _apply_servers(self, session: Session, wait: float = math.inf) -> bool:
        """The service follows the servers as saved now (State.reload_stalwart: their jobs
        start, restart or stop), within `wait` seconds (and WAIT_SECONDS): a read of Stalwart still running holds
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

        return bool(await self.bounded(session, reload(), NOT_APPLIED, wait))

    async def _test_server(self, session: Session, name: str, wait: float = math.inf, *,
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

        if not await self.bounded(session, test(), TEST_BUSY, wait):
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
        return "info", plural(
            "Connection to Stalwart “{name}” successful: Cisco PDM connects to it as {account}, and {n} address book "
            "is shared with it read-only.",
            "Connection to Stalwart “{name}” successful: Cisco PDM connects to it as {account}, and {n} address books "
            "are shared with it read-only.", count,
        ).format(name=name, account=discovery.own_name, n=count)
