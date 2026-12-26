"""The menu bar, the header, the About page (the page after login) and the online help (web/views.py's HELP): Help > Contents,
This Page (each page's own topic) and About."""

from __future__ import annotations

import dataclasses
import re
import time
from pathlib import Path

import pytest
from ciscoapps_client import texts
from ciscoapps_client.reading import read

from ciscopdm.config import StalwartConfig
from ciscopdm.web import views
from tests.test_web import BASE, LOGIN, login, page, web  # noqa: F401 - pytest fixture

TEMPLATES = Path(views.__file__).parent / "templates"
HELP = TEMPLATES / "help"
SECTIONS, TOPICS = views.HELP.sections, views.HELP.topics


def this_page(shown):
    """The topic that Help > This Page opens."""
    return dict(shown.menus["Help"])["This Page"].removeprefix(f"{BASE}/help/")


# ----- the menu bar and the header ------------------------------------------------------------


def test_the_menus_are_cucms_system_first_help_last_with_nouns(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    shown = page(client, "/ui/s/")
    assert list(shown.menus.items()) == [
        ("System", [("Stalwart Servers", f"{BASE}/stalwart/servers"), ("CUCM Refresh Settings", f"{BASE}/settings/cucm"),
                    ("Phone Settings", f"{BASE}/settings/phones"), ("Directory Sync Jobs", f"{BASE}/line-services")]),
        # Each item opens its Find and List page; “Add New” is there. The Stalwart address books
        # only once Cisco PDM has a Stalwart server.
        ("Directory", [("Line Directory", f"{BASE}/n/"), ("Additional Directory", f"{BASE}/s/")]),
        ("Help", [("Contents", f"{BASE}/help/"), ("This Page", f"{BASE}/help/shared-directories"),
                  ("About", f"{BASE}/about")]),
    ]
    menu = shown.root.first("ul", id="udm")
    # Contents and This Page open the help's own window.
    assert [a.text for a in menu.all("a", target="HelpSystem")] == ["Contents", "This Page"]
    assert not [a for a in menu.all("a", href=True) if "/new" in a.attrs["href"]]


def test_the_header_shows_the_user_then_about_then_logout(web):  # noqa: F811
    client, *_ = web
    login(client)
    header = page(client, "/ui/n/").root.first("div", id="topnavbar")
    text = header.text
    assert text.index("gbernard") < text.index("About") < text.index("Logout")
    # As CUCM's header: the logo and the title are not links; "Skip to Content" goes to the page's content.
    links = {a.text: a.attrs["href"] for a in header.all("a", href=True)}
    assert links["About"] == f"{BASE}/about" and links["Skip to Content"].startswith("#")
    assert not [word for word in links if "Cisco" in word]


# ----- About: the page after login --------------------------------------------------------------


def home(shown) -> dict[str, object]:
    """The parts of the About page, as CUCM's home page has them: the band with its facts, the login, what the application
    is."""
    content = shown.root.first("main")
    band = content.first("div", class_="homeband")
    login_line = next(n for n in content.all("div") if n.text.startswith("User "))
    return {
        "band": band.text,
        "facts": [band.first(class_="cuesLoginProductName").text, *(n.text for n in band.all(class_="cuesLoginVersionInfo"))],
        "login": login_line.text,
        "notice": [p.text for p in content.first("div", class_="home-notice").all("p")],
    }


def test_login_lands_on_about_as_cucms_home_page(web, monkeypatch):  # noqa: F811
    client, state, *_ = web
    monkeypatch.setattr(views, "version", lambda: "9.8.7")
    monkeypatch.setattr(views, "system", lambda: "Debian GNU/Linux 13 (trixie)")
    monkeypatch.setattr(views.socket, "gethostname", lambda: "svc1")
    monkeypatch.setattr(views.platform, "python_version", lambda: "3.13.5")
    state.inventory = dataclasses.replace(state.inventory, loaded_at=time.time() - 150)  # read 2.5 minutes ago
    about = login(client)
    assert client.get("/ui/").headers["location"] == f"{BASE}/about"  # Cisco PDM's own address
    shown = read(about)
    assert about.status_code == 200 and shown.tab == "Cisco Phone Directories Manager"
    # CUCM's title bar, empty; no toolbar, no Related Links, and a Status box only with a message.
    assert (shown.title, shown.toolbar, shown.bottom, shown.related, shown.status) == ("", [], [], [], [])
    parts = home(shown)
    assert parts["facts"][:3] == [
        "Cisco Phone Directories Manager", "System version: 9.8.7",
        "Installation: Debian GNU/Linux 13 (trixie), Python 3.13.5, server svc1"]
    assert parts["facts"][3] == "Last Successful CUCM Read: 2 minutes ago"  # CUCM's: its last backup
    assert len(parts["facts"]) == 4 and "Stalwart" not in parts["band"]  # no Stalwart server: no line
    # CUCM shows the login before this one: there is none yet.
    assert parts["login"] == "User gbernard has no earlier login to this server on record."
    # The same two lines as on cisco-apps' login page (its preset, share/products/cisco-pdm.toml).
    assert parts["notice"] == [
        "Cisco PDM gives Cisco IP phones their line directories and additional directories.",
        "Not a Cisco product. The Cisco images come from the CUCM publisher.",
        "For information about Cisco PDM please see its Online Help."]
    assert [(a.attrs["href"], a.attrs["target"]) for a in shown.root.first("main").all("a", href=True)] == [
        (f"{BASE}/help/", "HelpSystem")]
    login(client, previous_login=("2026-11-20T08:00:00+00:00", "192.0.2.7"))
    # As CUCM writes it: "User axladmin last logged in to this cluster on Tuesday, November 24, 2026 2:10 AM CET, ..."
    again = home(page(client, "/ui/about"))
    assert re.fullmatch(r"User gbernard last logged in to this server on Friday, November 20, 2026 \d{1,2}:00 [AP]M "
                        r"\S+, from 192\.0\.2\.7 using HTTPS", again["login"])


def test_a_date_as_cucms_home_page_writes_it():
    from datetime import datetime

    assert texts.long_date(datetime(2026, 11, 24, 2, 10), "CET") == "Tuesday, November 24, 2026 2:10 AM CET"
    assert texts.long_date(datetime(2026, 11, 24, 14, 5), "CET").endswith("2:05 PM CET")
    assert texts.long_date(datetime(2026, 11, 24, 0, 5), "CET").endswith("12:05 AM CET")


@pytest.mark.parametrize("seconds, en", [
    (0, "0 minutes ago"), (59, "0 minutes ago"),
    (60, "1 minute ago"), (3599, "59 minutes ago"),
    (3600, "1 hour ago"), (47 * 3600, "47 hours ago"),
    (48 * 3600, "2 days ago"), (-5, "0 minutes ago"),
])
def test_the_last_reads_age_as_cucms_last_backup(seconds, en):
    assert texts.age(1000.0, now=1000.0 + seconds) == en
    assert texts.age(None) is None


def test_about_says_when_cucm_was_not_read_yet(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    state.inventory = None  # the service is starting
    facts = home(page(client, "/ui/about"))["facts"]
    assert facts[3] == "Last Successful CUCM Read: none yet (the service is starting)"


def test_about_says_when_cucm_reads_keep_failing(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    state.inventory = None
    state.jobs["inventory"] = {"error": "timed out", "failed_at": time.time()}
    facts = home(page(client, "/ui/about"))["facts"]
    assert facts[3] == "Last Successful CUCM Read: none yet (the reads fail: see “cisco-pdm check” and the log)"


def test_about_has_a_stalwart_line_only_with_stalwart_servers(web, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    client, state, *_ = web
    login(client)
    servers = {"a": SimpleNamespace(read_at=time.time() - 7200, error="refused", paused=False),
               "b": SimpleNamespace(read_at=None, error=None, paused=True)}
    monkeypatch.setattr(state, "stalwart", SimpleNamespace(servers=servers))
    facts = home(page(client, "/ui/about"))["facts"]
    assert facts[4] == "Last Successful Stalwart Read: 2 hours ago (2 servers in error: see System > Stalwart Servers)"
    servers["a"].read_at = None
    assert home(page(client, "/ui/about"))["facts"][4] == (
        "Last Successful Stalwart Read: none yet (2 servers in error: see System > Stalwart Servers)")
    servers.clear()
    assert len(home(page(client, "/ui/about"))["facts"]) == 4  # no server: no line


def test_far_dates_never_break_a_page(web):  # noqa: F811
    _, state, _, admin = web
    state.shared = dataclasses.replace(state.shared, timezone="Europe/Paris")  # past year 9999 there, east of UTC
    never = "9999-12-31T23:59:59+00:00"  # a certificate "valid until" with no end (RFC 5280)
    assert admin.when(never) == never and admin.long_when(never) == never  # shown as stored, no 500
    assert admin.when("2026-11-24T01:10:00+00:00") == "2026-11-24 02:10 CET"


def test_about_needs_a_session(web):  # noqa: F811
    client, *_ = web
    assert client.get("/ui/about").headers["location"] == LOGIN


# ----- the online help ---------------------------------------------------------------------------


def test_contents_lists_every_topic_by_menu_in_its_own_window(web):  # noqa: F811
    client, *_ = web
    assert client.get("/ui/help/").headers["location"] == LOGIN  # a session, as every page
    login(client)
    assert client.get("/ui/help").headers["location"] == f"{BASE}/help/"
    shown = page(client, "/ui/help/")
    assert shown.status_code == 200 and shown.tab == "Contents - Cisco PDM Administration Online Help"
    assert shown.root.first("h1").text == "Cisco PDM Administration Online Help"
    assert shown.menus == {} and shown.root.all("script") == []  # a window of its own
    # CUCM's order: About this Guide, the overview, then one part per menu; Troubleshooting last.
    sections = [s.title for s in SECTIONS]
    assert sections == ["About this Guide", "Cisco PDM Administration Overview", "System Menu", "Directory Menu",
                        "Troubleshooting"]
    every = [(f"{BASE}/help/{topic.id}", topic.title) for topic in TOPICS.values()]
    for part in (shown.root.first("nav", class_="help-toc").first("ul"), shown.root.first("main")):
        assert [(a.attrs["href"], a.text) for a in part.all("a")] == every
    assert [t.id for t in SECTIONS[2].topics] == [
        "settings-pages", "stalwart-servers", "cucm-refresh", "phone-settings", "line-services"]
    assert [t.id for t in SECTIONS[3].topics] == [
        "line-directories", "shared-directories", "stalwart-books", "sources"]
    assert [t.id for t in SECTIONS[4].topics] == ["troubleshooting"]


@pytest.mark.parametrize("topic", sorted(TOPICS))
def test_each_topic_has_its_page_with_the_contents_on_its_left(web, topic):  # noqa: F811
    client, *_ = web
    login(client)
    shown = page(client, f"/ui/help/{topic}")
    assert shown.status_code == 200
    assert shown.tab == f"{TOPICS[topic].title} - Cisco PDM Administration Online Help"
    assert [a.attrs["href"] for a in shown.root.all("a", aria_current="page")] == [f"{BASE}/help/{topic}"]
    main = shown.root.first("main", class_="help-topic")
    assert [h.text for h in main.all("h2")] == [TOPICS[topic].title]
    anchors = {node.attrs["id"] for node in main.all() if "id" in node.attrs}
    for linked, _, anchor in [a.attrs["href"].partition("#") for a in main.all("a", href=True)]:
        if not linked:  # in this topic
            assert anchor in anchors, (topic, anchor)
            continue
        ours, theirs = linked.removeprefix(f"{BASE}/help/"), linked.removeprefix("https://testserver/cisco-apps/help/")
        # A topic links only to topics that exist, and to those of cisco-apps' help.
        assert ours in TOPICS or theirs in ("login", "administrators", "cucm-settings"), (topic, linked)


def test_every_topic_is_a_template_of_help():
    """help/<topic>.html, one per topic (English only: no folder per language), and nothing else."""
    assert sorted(p.name for p in HELP.iterdir()) == sorted(f"{t}.html" for t in TOPICS)
    # The other pages are the library's; these two have what it does not have.
    assert sorted(p.name for p in TEMPLATES.iterdir()) == ["directory.html", "help", "source.html"]


def test_a_topic_named_as_a_page_is_the_topic_never_the_page(web):  # noqa: F811
    client, *_ = web
    login(client)
    shown = page(client, "/ui/help/about")  # the library has a page of this name
    main = shown.root.first("main", class_="help-topic")
    assert shown.status_code == 200 and main.first("h2").text == "About Page"
    assert main.all("form") == [] and shown.root.first(class_="homeband") is None


def test_the_descriptions_of_the_fields_are_in_the_help(web):  # noqa: F811
    """They are written once, beside the fields: the help prints them, the pages do not."""
    client, *_ = web
    login(client)
    described = {b.text for b in page(client, "/ui/help/stalwart-servers").root.all("b")}
    assert {f"{field.label}:" for field in views.SERVER_FIELDS} <= described


@pytest.mark.parametrize("path", [
    "/ui/help/nope", "/ui/help/en", "/ui/help/..%2Fabout.html", "/ui/help/about.html", "/ui/help/%2E%2E",
    "/ui/help/en%2Fabout", "/ui/help/en/about", "/ui/help/en/login", "/ui/help/ABOUT",
    # templates outside help/ (the library's pages, Cisco PDM's own) and cisco-apps' topics are never topics
    "/ui/help/help", "/ui/help/page", "/ui/help/directory", "/ui/help/source", "/ui/help/administrators",
    "/ui/help/ciscoapps%2Fpage", "/ui/help/..%2Fsource", "/ui/help/help%2Fabout", "/ui/help/%2E%2E%2Flogin",
])
def test_an_unknown_topic_is_404_never_a_file(web, path):  # noqa: F811
    client, *_ = web
    login(client)
    response = client.get(path)
    assert response.status_code == 404
    if "/" not in path.removeprefix("/ui/help/").replace("%2F", "/"):  # else no route at all: a plain 404
        assert [h.text for h in read(response).root.first("main").all("h2")] == ["Topic Not Found"]


# ----- “Help > This Page” on every page --------------------------------------------------------

# GET routes that are not pages with the menu bar.
NOT_PAGES = {"/ui", "/ui/", "/ui/n", "/ui/s", "/ui/stalwart/servers/", "/ui/go", "/ui/login", "/ui/session",
             "/ui/static/cisco-pdm.css", "/ui/static/ciscoapps.css", "/ui/static/ciscoapps.js",
             "/ui/static/idle.js", "/ui/help", "/ui/help/", "/ui/help/{topic}"}
# GET pages that show what their query names: a job's page (System > Directory Sync Jobs) by its Job Id.
QUERIES = {"/ui/line-services/job": "?id=1"}


def test_every_page_opens_its_own_help_topic(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    shared = state.store.add_shared("Fournisseurs")
    source = state.store.add_source("+33140000101", "manual", "Accueil", contacts=[])
    state.store.add_stalwart_server(StalwartConfig("lab", "https://mail.example.test", "cisco-pdm@example.test"),
                                    "app_" + "a" * 36)
    params = {"digits": "33140000101", "sid": shared, "source_id": str(source), "name": "lab"}
    login(client)
    seen = {}
    for route in admin.routes():
        if "GET" not in (route.methods or ()) or route.path in NOT_PAGES:
            continue
        path = re.sub(r"\{(\w+)\}", lambda m: params[m.group(1)], route.path) + QUERIES.get(route.path, "")
        shown = page(client, path)
        if route.path == "/ui/n/{digits}/delete":  # a line carries this number: only its page, which says so
            assert shown.status_code in (303, 404), path
            continue
        assert shown.status_code in (200, 404), (path, shown.status_code)
        topic = this_page(shown)
        assert topic in TOPICS, (path, topic)  # the page's own topic, not just the contents
        assert client.get(f"/ui/help/{topic}").status_code == 200, (path, topic)
        seen[route.path] = topic
    # Not found pages too, by the list they lead back to.
    for path, topic in (("/ui/n/33999999999", "line-directories"), ("/ui/s/zzzzzzzzzzzz", "shared-directories"),
                        ("/ui/src/99999", "sources"),
                        ("/ui/stalwart/servers/nope", "stalwart-servers")):
        assert this_page(page(client, path)) == topic, path
    assert seen["/ui/n/"] == "line-directories" and seen["/ui/about"] == "about"
    assert seen["/ui/s/{sid}"] == "shared-directories"
    assert seen["/ui/src/{source_id}"] == "sources" and seen["/ui/n/{digits}/src/new"] == "sources"
    assert seen["/ui/settings/cucm"] == "cucm-refresh" and seen["/ui/settings/phones"] == "phone-settings"
    assert seen["/ui/line-services"] == "line-services"
    assert seen["/ui/stalwart/servers"] == seen["/ui/stalwart/servers/{name}"] == "stalwart-servers"
    assert seen["/ui/stalwart"] == "stalwart-books"
    assert seen["/ui/s/{sid}/delete"] == "shared-directories" and seen["/ui/src/{source_id}/delete"] == "sources"
    assert seen["/ui/stalwart/servers/{name}/delete"] == "stalwart-servers"


def test_a_topic_title_reads_as_its_menu_item(web):  # noqa: F811
    """The menu says “Line Directory”: so do the help's contents and the topic's title."""
    client, *_ = web
    login(client)
    assert page(client, "/ui/help/line-directories").tab.startswith("Line Directory - ")
    assert "Line Directory" in page(client, "/ui/help/").root.text
