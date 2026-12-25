"""The config page (admins only): the host's common login, CSRF, directories, CSV uploads. What every
application does alike (who may see a page, Logout, the inactivity box) is tested with the library, in
cisco-apps; here, that Cisco PDM uses it."""

import dataclasses
import html
import re

import pytest
from ciscoapps_client import COOKIE
from ciscoapps_client.testing import APPS, FakeCiscoApps
from starlette.testclient import TestClient

from ciscopdm import config
from ciscopdm.server import create_app
from ciscopdm.sources.csvfile import skipped_note
from ciscopdm.web.views import MAX_UPLOAD, AdminViews
from tests.test_phone import EXAMPLE, make_state

SITE = "https://testserver"
LOGIN = f"{SITE}/?app=cisco-pdm"  # the host's login page, Cisco PDM chosen
BASE = "https://testserver/ui"
ORIGIN = {"Origin": "https://testserver"}
CSV = "Nom;Téléphone\nDupont Jean;01 23 45 67 89\nMartin Paul;06 12 34 56 78\n".encode()


def web_state(tmp_path, fake=None, socket=True):
    """Cisco PDM's state with its config page at BASE; cisco-apps is `fake`."""
    fake = fake or FakeCiscoApps("cisco-pdm", password=True)
    state = make_state(tmp_path, socket=socket, apps=fake.client())
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    return state


def browser(state, admin, fake):
    """A browser behind Apache's HTTPS site; login() gives it a session of `fake`."""
    client = TestClient(create_app(state, run_jobs=False, admin=admin), base_url=SITE,
                        headers={"X-Cisco-Pdm-Https": "1"}, follow_redirects=False)
    client.fake = fake
    return client


@pytest.fixture
def web(tmp_path):
    """(the browser, the state, the stand-in for cisco-apps, the views)"""
    fake = FakeCiscoApps("cisco-pdm", password=True)
    state = web_state(tmp_path, fake)
    admin = AdminViews(state)
    yield browser(state, admin, fake), state, fake, admin
    state.store.close()


def login(client, user="gbernard", name="Gabriel Bernard", **more):
    """Somebody logs in on the host's login page, and lands on Cisco PDM's home page."""
    if COOKIE in client.cookies:
        client.cookies.delete(COOKIE)
    client.cookies.set(COOKIE, client.fake.log_in(user, name, **more), domain="testserver.local", path="/")
    return client.get("/ui/about")


def session_of(admin):
    (session,) = admin.apps._sessions.values()
    return session


def csrf_of(admin):
    return session_of(admin).csrf


IDLE_SCRIPT_TAG = re.compile(r'<script src="https://testserver/ui/static/idle\.js\?v=[0-9a-f]{12}" defer></script>')


def no_inline_script(text):
    """The CSP allows one script, the inactivity box's, by its address in cisco-apps' library:
    a page holds no other script, and nothing inline."""
    return "<script" not in IDLE_SCRIPT_TAG.sub("", text, count=1)


def new_form(admin):
    """A single-use form token, as a rendered page would carry."""
    return session_of(admin).new_form()


def test_plain_http_is_refused(web):
    client, *_ = web
    login(client)
    for path in ("/ui/", "/ui/about", "/ui/go?to=lines", "/ui/session"):
        assert client.get(path, headers={"X-Cisco-Pdm-Https": ""}).status_code == 403, path


def test_https_header_is_trusted_only_from_the_socket_or_a_proxy(tmp_path):
    state = web_state(tmp_path, socket=False)
    app = create_app(state, run_jobs=False, admin=AdminViews(state))
    headers = {"X-Cisco-Pdm-Https": "1"}
    outsider = TestClient(app, base_url=SITE, client=("192.0.2.9", 5000), follow_redirects=False)
    assert outsider.get("/ui/about", headers=headers).status_code == 403
    proxy = TestClient(app, base_url=SITE, client=("127.0.0.1", 5000), follow_redirects=False)
    assert proxy.get("/ui/about", headers=headers).headers["location"] == LOGIN
    state.store.close()


def test_the_login_is_the_hosts(web):
    client, state, fake, admin = web
    assert client.get("/ui/").headers["location"] == f"{BASE}/about"
    assert client.get("/ui/login").headers["location"] == f"{BASE}/about"  # a bookmark of the login page of version 0.1
    for path in ("/ui/about", "/ui/n/", "/ui/n/33140000101", "/ui/settings/phones", "/ui/help/"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == LOGIN, path
    home = login(client)
    assert home.status_code == 200 and "<b>Gabriel Bernard</b>" in home.text
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]
    assert home.headers["cache-control"] == "no-store"
    # No page asks for a password of CUCM, and nothing of the login is Cisco PDM's.
    assert 'type="password"' not in home.text and client.post("/ui/login", headers=ORIGIN).status_code == 405
    lines = client.get("/ui/n/")
    for number in ("+33140000101", "+33199009101", "+33140000900", "+33140000102"):
        assert number in lines.text  # an admin sees every line's directory, dlee's too
    # Logged out in another application of the host: here too, at the next click.
    fake.logins.clear()
    assert client.get("/ui/n/").headers["location"] == f"{LOGIN}&expired=1"


def test_an_administrator_no_more_loses_access_at_the_next_click(web):
    client, _, fake, _ = web
    login(client)
    fake.not_admin.add("gbernard")
    assert client.get("/ui/n/").headers["location"] == f"{LOGIN}&ended=1"


def test_while_cisco_apps_does_not_answer_the_pages_say_so_and_the_phones_go_on(web):
    client, _, fake, _ = web
    login(client)
    fake.down = True
    response = client.get("/ui/n/")
    assert response.status_code == 503 and "common login of this server does not answer" in response.text
    health = client.get("/health")
    assert health.status_code == 200 and health.json()["login (cisco-apps)"] == "does not answer"
    phone = client.get("/phone/dir?name=SEP000000000001&d=33140000101", headers={"X-Forwarded-For": "10.1.1.1"})
    assert "Contact 000" in phone.text
    fake.down = False
    assert client.get("/ui/n/").status_code == 200


class RefusedAxl:
    """Cisco PDM's AXL client while CUCM refuses its password."""

    def auth_retry_in(self):
        return 600.0


def test_the_pages_say_when_cisco_pdm_will_try_cucm_again(web):
    client, state, *_ = web
    login(client)
    state.axl = RefusedAxl()
    page = html.unescape(client.get("/ui/n/").text)
    assert "CUCM refuses the password of the account cisco-apps-api" in page and "will try again at" in page
    assert "Cisco Apps Administration, System > CUCM Settings" in page  # where to save the new one


def test_logout_logs_out_of_every_application(web):
    client, _, fake, admin = web
    login(client)
    response = client.post("/ui/logout", data={"csrf": csrf_of(admin)}, headers=ORIGIN)
    assert response.status_code == 303 and response.headers["location"] == LOGIN and not fake.logins
    assert "clear-site-data" not in response.headers


def test_an_admin_opens_any_lines_directory(web):
    client, state, *_ = web
    login(client)
    assert client.get("/ui/n/33140000101").status_code == 200
    assert client.get("/ui/n/33140000102").status_code == 200  # dlee's line: any admin manages it
    assert client.get("/ui/n/33999999999").status_code == 404  # not a line in CUCM, no directory
    assert client.get("/ui/n/abc").status_code == 404
    state.store.set_label("+33999999999", "Ancienne ligne")  # a directory left from a removed line
    assert client.get("/ui/n/33999999999").status_code == 200


def upload(client, admin, digits="33140000101", data=CSV, **fields):
    """“Add a New Source” on a line directory's page, with a CSV file."""
    return client.post(
        f"/ui/n/{digits}/src/new",
        data={"csrf": csrf_of(admin), "form": new_form(admin), "kind": "csv", **fields},
        files={"file": ("contacts.csv", data, "text/csv")},
        headers=ORIGIN,
    )


def save_source(client, admin, source_id, data=None, **fields):
    """A source page's “Save”: its name, and a file that replaces its contacts."""
    return client.post(
        f"/ui/src/{source_id}/save",
        data={"csrf": csrf_of(admin), "form": new_form(admin), **fields},
        files={"file": ("autre.csv", data, "text/csv")} if data is not None else None,
        headers=ORIGIN,
    )


def test_add_rename_replace_and_delete_a_source(web):
    client, state, _, admin = web
    login(client)

    response = upload(client, admin, name="Clients")
    (source,) = state.store.sources("+33140000101")
    assert response.status_code == 303 and response.headers["location"] == f"{BASE}/src/{source.id}"
    assert (source.label, source.owner, source.contacts, source.settings) == ("Clients", "gbernard", 2, {"file": "contacts.csv"})
    page = html.unescape(client.get(f"/ui/src/{source.id}").text)
    assert "Source “Clients” added: 2 contacts." in page and "Dupont Jean" in page
    assert "Source “Clients” added" not in html.unescape(client.get(f"/ui/src/{source.id}").text)  # shown once

    replaced = save_source(client, admin, source.id, b"Nom;Numero\nSeul Contact;0140000000\n", name="Clients")
    assert replaced.status_code == 303 and replaced.headers["location"] == f"{BASE}/src/{source.id}"
    assert state.store.source(source.id).contacts == 1 and state.store.source(source.id).settings == {"file": "autre.csv"}
    assert save_source(client, admin, source.id, name="Clients Paris").status_code == 303
    assert state.store.source(source.id).label == "Clients Paris"
    assert "Source name saved." in html.unescape(client.get(f"/ui/src/{source.id}").text)

    label = client.post(
        "/ui/n/33140000101/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "Bureau Paris"}, headers=ORIGIN
    )
    assert label.status_code == 303 and state.store.labels()["+33140000101"] == "Bureau Paris"

    def delete(**extra):
        return client.post(
            f"/ui/src/{source.id}/delete", data={"csrf": csrf_of(admin), "form": new_form(admin), **extra}, headers=ORIGIN
        )

    asked = delete()
    assert asked.status_code == 200 and "You are about to permanently delete the source" in html.unescape(asked.text)
    assert state.store.source(source.id) is not None  # not yet
    done = delete(confirm="1")
    assert done.status_code == 303 and done.headers["location"] == BASE + "/n/33140000101"
    assert state.store.sources("+33140000101") == []
    assert client.get(f"/ui/src/{source.id}").status_code == 404


def test_bad_csv_is_reported(web):
    client, state, _, admin = web
    login(client)
    response = upload(client, admin, data=b"\x00\x01")
    assert response.status_code == 400 and "File refused" in html.unescape(response.text)
    assert state.store.sources("+33140000101") == []
    no_file = client.post(
        "/ui/n/33140000101/src/new", data={"csrf": csrf_of(admin), "form": new_form(admin), "kind": "csv"}, headers=ORIGIN
    )
    assert no_file.status_code == 400 and "Choose the source's CSV file" in html.unescape(no_file.text)


def test_forms_need_csrf_and_same_origin(web):
    client, state, _, admin = web
    login(client)
    csrf = csrf_of(admin)
    source = state.store.add_source("+33140000101", "csv", "A", contacts=[])
    for path in ("/ui/n/33140000101/save", f"/ui/src/{source}/save", f"/ui/src/{source}/delete"):
        assert client.post(path, data={"label": "x", "name": "x"}, headers=ORIGIN).status_code == 403
        assert client.post(path, data={"csrf": "nope", "label": "x", "name": "x"}, headers=ORIGIN).status_code == 403
        assert client.post(path, data={"csrf": csrf, "label": "x", "name": "x"}).status_code == 403  # no Origin
        other = client.post(path, data={"csrf": csrf, "label": "x", "name": "x"}, headers={"Origin": "https://evil.example"})
        assert other.status_code == 403
    assert state.store.labels()["+33140000101"] is None
    assert state.store.source(source).label == "A"


def test_a_source_page_names_its_own_directory(web):
    """A source is reached through its id: its page and actions belong to its own directory."""
    client, state, _, admin = web
    other = state.store.add_source("+33140000102", "csv", "Dlee", contacts=[])
    login(client)
    page = html.unescape(client.get(f"/ui/src/{other}").text)
    assert "+33140000102" in page and 'value="n33140000102" selected' in page  # “Back To Directory”
    assert client.get("/ui/go?to=n33140000102").headers["location"] == BASE + "/n/33140000102"
    for bad in ("abc", "²", "9" * 25, "-1"):
        assert client.get(f"/ui/src/{bad}").status_code == 404


def test_too_large_upload_is_refused(web):
    client, state, _, admin = web
    login(client)
    source = state.store.add_source("+33140000101", "csv", "A", contacts=[])
    for path in ("/ui/n/33140000101/src/new", f"/ui/src/{source}/save"):
        response = client.post(
            path,
            content=b"x",
            headers={**ORIGIN, "Content-Length": str(MAX_UPLOAD + 1), "Content-Type": "multipart/form-data; boundary=x"},
        )
        assert response.status_code == 413


def test_css_is_served(web):
    client, *_ = web
    login(client)
    response = client.get("/ui/static/cisco-pdm.css")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/css")
    # Pages name the stylesheet with its version: a new one is not hidden by the browser's copy.
    page = client.get("/ui/about").text
    href = page.split('rel="stylesheet" href="', 1)[1].split('"', 1)[0]
    assert href.startswith(f"{BASE}/static/cisco-pdm.css?v=") and len(href.rsplit("=", 1)[1]) == 12
    assert client.get(href.removeprefix("https://testserver")).content == response.content
    # CUCM's favicon, at the address where Apache serves cisco-apps' copy of CUCM's images.
    assert f'<link rel="icon" href="{BASE}/static/cucm/favicon.ico">' in page


def test_admin_url_must_be_https(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[web]\nadmin_base_url = "http://h/pdm"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="https"):
        config.load(path)
    assert config.load(EXAMPLE).web.admin_base_url == "https://svc.example.net/pdm"


def test_crafted_form_values_are_refused_not_crashing(web):
    client, state, _, admin = web
    login(client)
    assert client.post("/ui/n/33140000101/save", data={"csrf": "é", "label": "x"}, headers=ORIGIN).status_code == 403
    source = state.store.add_source("+33140000101", "csv", "A", contacts=[])
    for bad in ("²", "9" * 25, "-1"):
        response = client.post(f"/ui/src/{bad}/delete", data={"csrf": csrf_of(admin), "confirm": "1"}, headers=ORIGIN)
        assert response.status_code == 404
    assert client.get("/ui/go?to=n12").headers["location"] == BASE + "/about"  # not a number: home
    assert state.store.source(source) is not None


def test_no_trailing_slash_redirects(web):
    client, *_ = web
    response = client.get("/ui/n/33140000101/")
    assert response.status_code == 404  # never a redirect to the backend's own address


def test_a_page_acts_once(web):
    """A double click on Enregistrer imports the file once."""
    client, state, _, admin = web
    login(client)
    token = new_form(admin)
    for _ in range(2):
        response = client.post(
            "/ui/n/33140000101/src/new",
            data={"csrf": csrf_of(admin), "form": token, "name": "Clients", "kind": "csv"},
            files={"file": ("contacts.csv", CSV, "text/csv")},
            headers=ORIGIN,
        )
        assert response.status_code == 303
    assert len(state.store.sources("+33140000101")) == 1


def test_rendered_pages_carry_a_form_token(web):
    client, *_ = web
    login(client)
    page = client.get("/ui/n/33140000101").text
    assert page.count('name="form"') == 1  # the page's form (no source yet, so no "Supprimer la sélection")


def test_admin_url_checks():
    from ciscopdm.config import ConfigError, _admin_url

    _admin_url("https://svc.example.net/pdm")
    _admin_url("https://svc.example.net:8443")
    for bad in ("https://host:99999/x", "https://host:abc", "https://exemple-é.fr", "https://user@host/x"):
        with pytest.raises(ConfigError):
            _admin_url(bad)


# ----- Cisco PDM's address, CUCM's images, navigation, Find and List, multi-select ------------------


def test_cisco_pdm_serves_no_cucm_image_apache_does(web):
    """The pages name CUCM's images under <web.admin_base_url>/static/cucm/, which Apache serves from
    cisco-apps' folder (deploy/apache/cisco-pdm-ssl.conf): Cisco PDM itself has no such route, and
    never asks CUCM for them."""
    client, _, _, admin = web
    login(client)
    page = client.get("/ui/n/").text
    assert f'<link rel="icon" href="{BASE}/static/cucm/favicon.ico">' in page
    for path in ("/ui/static/cucm/Save24.gif", "/ui/static/cucm/favicon.ico", "/ui/static/cucm/ciscologo.gif"):
        assert client.get(path).status_code == 404, path
    assert not [route.path for route in admin.routes() if "/cucm/{" in route.path and "static" in route.path]
    assert not hasattr(admin, "theme")


def test_navigation_is_the_hosts_menu(web):
    """The applications of the host, as on its login page, and CUCM's administration."""
    client, *_ = web
    page = html.unescape(login(client).text)
    options = re.findall(r'<option value="([^"]+)"( selected)?>([^<]+)</option>', page[: page.index('<nav class="menubar"')])
    assert [(key, name) for key, _, name in options] == [(a["key"], a["name"]) for a in APPS]
    assert [key for key, chosen, _ in options if chosen] == ["cisco-pdm"]
    assert "Installed Applications" not in page


def test_related_links_go_has_fixed_targets(web):
    client, *_ = web
    login(client)
    assert client.get("/ui/go?to=lines").headers["location"] == f"{BASE}/n/"  # the line directories' Find and List
    for target in ("about", "ccmadmin", "admins", "https://evil.example", "//evil.example", ""):
        assert client.get("/ui/go", params={"to": target}).headers["location"] == f"{BASE}/about"
    assert client.get("/ui/n").headers["location"] == f"{BASE}/n/"  # the line directories, where they were


def test_find_and_list_search(web):
    client, state, _, _ = web
    login(client)
    state.store.set_label("+33199009101", "Maison")

    def found(**params):
        page = client.get("/ui/n/", params=params).text
        grid = page[page.index('<table class="grid">') :]  # not the menu, which lists every number
        return [n for n in ("+33140000101", "+33199009101", "+33140000900") if n in grid]

    assert found() == ["+33140000101", "+33199009101", "+33140000900"]
    assert found(field="number", op="begins", q="019900") == ["+33199009101"]  # national digits
    assert found(field="number", op="begins", q="+33 1 4") == ["+33140000101", "+33140000900"]
    assert found(field="number", op="ends", q="0900") == ["+33140000900"]
    assert found(field="label", op="contains", q="mais") == ["+33199009101"]
    assert found(field="label", op="empty") == ["+33140000101", "+33140000900"]
    assert found(field="number", op="contains", q="abc") == []
    assert len(found(field="number", op="notempty", q="abc")) == 3  # the text box does not count here
    assert "No directory matches the search" in client.get("/ui/n/", params={"field": "label", "q": "zzz"}).text
    assert found(field="nope", op="nope", q="0140") == ["+33140000101", "+33140000900"]  # defaults


def test_association_lists_the_sources_then_adds_one(web):
    """As a phone's lines in CUCM: “Source [1] - …”, then “Add a New Source” (CUCM's "Add a new DN")."""
    client, state, *_ = web
    login(client)
    a = state.store.add_source("+33140000101", "csv", "Clients", contacts=[])
    b = state.store.add_source("+33140000101", "csv", "Fournisseurs", contacts=[])
    page = html.unescape(client.get("/ui/n/33140000101").text)
    assoc = page[page.index("<legend>Association</legend>") : page.index('<div class="cfg-main">')]
    assert f'href="{BASE}/src/{a}"' in assoc and "Source [1] - Clients" in assoc
    assert f'href="{BASE}/src/{b}"' in assoc and "Source [2] - Fournisseurs" in assoc
    assert f'href="{BASE}/n/33140000101/src/new"' in assoc and "Source [3] - Add a New Source" in assoc
    assert "CSV File, 0 contacts" in assoc
    assert "+33140000900" not in assoc  # no other directories: those are on Find and List
    new = html.unescape(client.get("/ui/n/33140000101/src/new").text)  # the type first, as CUCM's Add New Phone
    assert "Source Type" in new and '<option value="csv" selected>CSV File' in new and "Manual Entries" in new
    assert 'name="file"' not in new and ">Next<" in new
    csv_form = html.unescape(client.get("/ui/n/33140000101/src/new?kind=csv").text)
    assert 'name="file"' in csv_form and '<input type="hidden" name="kind" value="csv">' in csv_form


def test_directory_page_shows_cucm_layout(web):
    client, state, *_ = web
    login(client)
    page = html.unescape(client.get("/ui/n/33140000101").text)
    assert "Directory Configuration" in page and "Association" in page and "Status: Ready" in page
    assert "Source [1] - Add a New Source" in page  # no source yet
    assert "Line [" in page  # the phone lines that carry the number
    assert 'type="file"' not in page and "removeform" not in page  # sources have pages of their own


def test_pages_have_no_inline_style(web):
    """The Content-Security-Policy (style-src 'self') would block inline styles, and allows one
    script only, the inactivity box's, by its address."""
    client, state, *_ = web
    login(client)
    state.store.add_source("+33140000101", "csv", "A", contacts=[])
    for path in ("/ui/n/", "/ui/n/33140000101", "/ui/n/33999999999"):
        text = client.get(path).text
        assert " style=" not in text and no_inline_script(text) and IDLE_SCRIPT_TAG.search(text)


def test_save_saves_the_directorys_own_settings(web):
    """The directory page's “Save”, as CUCM's Save: the name (sources have their own pages)."""
    client, state, _, admin = web
    login(client)

    def save(label):
        return client.post(
            "/ui/n/33140000101/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": label}, headers=ORIGIN
        )

    assert save("Bureau").status_code == 303 and state.store.labels()["+33140000101"] == "Bureau"
    assert "Directory name saved." in html.unescape(client.get("/ui/n/33140000101").text)
    save("Bureau")
    shown = html.unescape(client.get("/ui/n/33140000101").text)
    assert "Update successful" in shown and "Nothing changed." in shown
    save("")
    assert state.store.labels()["+33140000101"] is None
    assert "Directory name cleared." in html.unescape(client.get("/ui/n/33140000101").text)


def test_times_are_shown_with_their_zone(web):
    _, state, _, admin = web
    state.shared = dataclasses.replace(state.shared, timezone="Europe/Paris")
    assert admin._when("2026-11-19T16:30:05+00:00") == "2026-11-19 17:30 CET"
    assert admin._when("2026-11-19T16:30:05") == "2026-11-19 17:30 CET"  # stored without zone = UTC
    assert admin._when(None) == "" and admin._when("garbage") == "garbage"


def test_the_grey_toolbar_is_shown_only_with_items(web):
    """As CUCM's Find and List Cisco Unified CMs: no empty toolbar under the title bar."""
    client, state, *_ = web
    login(client)
    state.store.add_shared("Fournisseurs")
    for path in ("/ui/n/", "/ui/n/33999999999"):  # Find and List, 404
        assert 'class="toolbar"' not in client.get(path).text, path
    for path in ("/ui/n/33140000101", "/ui/s/", f"/ui/s/{state.store.shared_labels()[0][0]}", "/ui/s/new"):
        page = client.get(path).text
        assert page.count('class="toolbar"') == 1 and 'class="tb-item"' in page, path


def test_menu_titles_only_open_their_menu(web):
    """As in CUCM: clicking “System”, “Directory” or “Help” goes nowhere; the items do."""
    import re

    client, *_ = web
    login(client)
    page = client.get("/ui/n/").text
    titles = re.findall(r'<(\w+) class="navbutton"([^>]*)>', page)
    assert [t[0] for t in titles] == ["span", "span", "span"]
    assert all("href" not in attrs and 'tabindex="0"' in attrs for _, attrs in titles)  # keyboard and taps still open it
    assert f'<a href="{BASE}/n/">Line Directory</a>' in page


def test_a_click_cannot_leave_a_menu_open(web):
    """Menus open while the mouse is over them, or for the keyboard (Tab): never just because a
    title was clicked or its text selected, which would leave two menus open."""
    client, *_ = web
    import re

    css = client.get("/ui/static/cisco-pdm.css").text
    assert ":focus-within" not in re.sub(r"/\*.*?\*/", "", css, flags=re.S)  # in rules, not comments
    assert ".udm > li:hover > ul, .udm > li:has(:focus-visible) > ul { display: block; }" in css
    rule = css[css.index(".udm > li > .navbutton {") :]
    assert "user-select: none" in rule[: rule.index("}")]


def test_a_source_that_is_gone_says_so_and_its_forms_lead_back_to_its_directory(web):
    client, state, _, admin = web
    login(client)
    source = state.store.add_source("+33140000101", "csv", "Clients", contacts=[])
    state.store.remove_source(source)
    page = html.unescape(client.get(f"/ui/src/{source}").text)
    assert "This source does not exist (or no longer exists)." in page and "Source Configuration" in page
    assert "This directory does not exist" not in page

    def post(action, form_token, **extra):
        return client.post(
            f"/ui/src/{source}/{action}",
            data={"csrf": csrf_of(admin), "form": form_token, "dir": "+33140000101", **extra},
            headers=ORIGIN,
        )

    saved = post("save", new_form(admin), name="Autre")  # deleted meanwhile by another admin
    assert saved.status_code == 303 and saved.headers["location"] == BASE + "/n/33140000101"
    assert "deleted meanwhile" in html.unescape(client.get("/ui/n/33140000101").text)
    resent = post("delete", "a-used-token", confirm="1")  # the second click of a double click
    assert resent.status_code == 303 and resent.headers["location"] == BASE + "/n/33140000101"
    assert "deleted meanwhile" not in html.unescape(client.get("/ui/n/33140000101").text)
    for bad in ("/evil", "s0", "+12", "s1\n", "https://evil.example"):
        assert post("save", new_form(admin), dir=bad).status_code == 404
    assert client.post(f"/ui/src/{source}/save", data={"csrf": "nope", "dir": "+33140000101"}, headers=ORIGIN).status_code == 404


def test_a_csv_sources_skipped_lines_note(web):
    assert skipped_note(0) is None
    assert skipped_note(1) == "1 line of the file was skipped."
    assert skipped_note(3) == "3 lines of the file were skipped."
    client, state, _, admin = web
    login(client)
    assert upload(client, admin, data="Dupont;01 23 45 67 89\nMartin;n/a\n".encode()).status_code == 303
    (source,) = state.store.sources("+33140000101")
    assert "1 line of the file was skipped." in html.unescape(client.get(f"/ui/src/{source.id}").text)


def test_only_a_csv_source_takes_a_file(web):
    client, state, _, admin = web
    login(client)
    other = state.store.add_source("+33140000101", "stalwart", "Carnet",
                                   settings={"v": 1, "server": "lab", "account": "b", "book": "c1", "owner": "o@m.test"})
    response = save_source(client, admin, other, CSV, name="Carnet")
    assert response.status_code == 303 and state.store.source(other).contacts == 0
    assert "is not a CSV file" in html.unescape(client.get(f"/ui/src/{other}").text)


def test_the_shared_menu_has_no_list_of_directories(web):
    """The “Directory” menu leads to the additional directories' Find and List (with “Add New”), not to
    each directory."""
    client, state, *_ = web
    login(client)
    state.store.add_shared("Fournisseurs")
    page = html.unescape(client.get("/ui/n/").text)
    menu = page[page.index('<nav class="menubar"') : page.index("</nav>")]
    assert f'<a href="{BASE}/s/">Additional Directory</a>' in menu and f"{BASE}/s/new" not in menu
    assert "Fournisseurs" not in menu and "/s/sharedkey" not in menu
