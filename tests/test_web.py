"""The config page (admins only): the host's common login, CSRF, directories, CSV uploads. What every
application does alike (who may see a page, Logout, the inactivity box) is tested with the library, in
cisco-apps; here, that Cisco PDM uses it."""

import dataclasses
import re

import pytest
from ciscoapps_client import COOKIE, forms, texts
from ciscoapps_client.reading import read
from ciscoapps_client.testing import APPS, FakeCiscoApps
from starlette.testclient import TestClient

from ciscopdm import config
from ciscopdm.server import create_app
from ciscopdm.sources.csvfile import skipped_note
from ciscopdm.web import views
from ciscopdm.web.views import MAX_SMALL, MAX_UPLOAD, AdminViews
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


SCRIPT_TAG = r'<script src="https://testserver/ui/static/{name}\.js\?v=[0-9a-f]{{12}}" defer></script>'


def no_inline_script(text):
    """The CSP allows the two scripts of cisco-apps' library, the inactivity box's and the lists', by their addresses:
    a page holds no other script, and nothing inline."""
    for name in ("idle", "ciscoapps"):
        text = re.sub(SCRIPT_TAG.format(name=name), "", text, count=1)
    return "<script" not in text


def page(client, path, **params):
    """A page as its reader sees it (ciscoapps_client.reading)."""
    return read(client.get(path, params=params or None))


def after(client, response):
    """The page that a redirect leads to."""
    assert response.status_code == 303, (response.status_code, read(response).status)
    return page(client, response.headers["location"].removeprefix(SITE))


def said(shown):
    """The lines of the Status box, without their icons."""
    return [text for _kind, text in shown.status]


def confirm(client, asked, button="Delete", **typed):
    """A question's button, clicked: what the browser then receives, a redirect as it is."""
    assert button in asked.toolbar and "Cancel" in asked.toolbar, asked.toolbar
    _method, address, fields = asked.form("pageform")
    data = {}
    for name, value in fields:
        data.setdefault(name, []).append(value)
    return client.post(address.removeprefix(SITE), data={**data, "action": "yes", **typed}, headers=ORIGIN)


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
    assert home.status_code == 200 and "gbernard" in read(home).root.first("div", id="topnavbar").text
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
    (notice,) = [text for kind, text in page(client, "/ui/n/").status if kind == "warning"]
    assert "CUCM refuses the password of the account cisco-apps-api" in notice and "will try again at" in notice
    assert "Cisco Apps Administration, System > CUCM Settings" in notice  # where to save the new one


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
    shown = page(client, f"/ui/src/{source.id}")
    assert shown.status == [("info", texts.ADDED)] and shown.values["Contacts"] == "2"
    assert "Dupont Jean" in shown.groups["Source Contacts"].text and shown.title == "Source Configuration"
    assert page(client, f"/ui/src/{source.id}").status == [("info", texts.READY)]  # shown once

    replaced = save_source(client, admin, source.id, b"Nom;Numero\nSeul Contact;0140000000\n", name="Clients")
    assert replaced.status_code == 303 and replaced.headers["location"] == f"{BASE}/src/{source.id}"
    assert state.store.source(source.id).contacts == 1 and state.store.source(source.id).settings == {"file": "autre.csv"}
    assert save_source(client, admin, source.id, name="Clients Paris").status_code == 303
    assert state.store.source(source.id).label == "Clients Paris"
    assert page(client, f"/ui/src/{source.id}").status == [("info", texts.UPDATED)]

    label = client.post(
        "/ui/n/33140000101/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "Bureau Paris"}, headers=ORIGIN
    )
    assert label.status_code == 303 and state.store.labels()["+33140000101"] == "Bureau Paris"

    shown = page(client, f"/ui/src/{source.id}")
    assert shown.link("Delete") == f"{BASE}/src/{source.id}/delete"
    asked = page(client, f"/ui/src/{source.id}/delete")
    assert asked.status_code == 200 and texts.delete_one("Source") in asked.root.text
    assert ("warning", views.SOURCE_LOST["csv"]) in asked.status and asked.values["Source Name"] == "Clients Paris"
    assert asked.toolbar == asked.bottom == ["Delete", "Cancel"] and asked.link("Cancel") == f"{BASE}/src/{source.id}"
    assert state.store.source(source.id) is not None  # not yet
    done = confirm(client, asked)
    assert done.status_code == 303 and done.headers["location"] == BASE + "/n/33140000101"
    assert state.store.sources("+33140000101") == []
    assert after(client, done).status == [("info", texts.DELETED)]
    assert client.get(f"/ui/src/{source.id}").status_code == 404


def test_a_source_changed_since_its_question_is_asked_again(web):
    client, state, _, _admin = web
    login(client)
    source = state.store.add_source("+33140000101", "csv", "Clients", contacts=[])
    asked = page(client, f"/ui/src/{source}/delete")
    state.store.rename_source(source, "Fournisseurs", "dlee")
    again = asked.press(client, "Delete", headers=ORIGIN)
    assert again.status_code == 409 and state.store.source(source) is not None
    assert ("error", views.CHANGED_SINCE.format(record="Fournisseurs")) in again.status
    assert again.values["Source Name"] == "Fournisseurs"
    late = page(client, f"/ui/src/{source}/delete")
    assert again.press(client, "Delete", headers=ORIGIN).status_code == 303 and state.store.source(source) is None
    gone = after(client, confirm(client, late))
    assert gone.status == [("error", views.SOURCE_GONE), ("info", texts.DELETED)]


def test_bad_csv_is_reported(web):
    client, state, _, admin = web
    login(client)
    response = upload(client, admin, data=b"\x00\x01")
    assert response.status_code == 400 and "File refused" in read(response).problems["file"]
    assert state.store.sources("+33140000101") == []
    no_file = client.post(
        "/ui/n/33140000101/src/new", data={"csrf": csrf_of(admin), "form": new_form(admin), "kind": "csv"}, headers=ORIGIN
    )
    assert no_file.status_code == 400 and read(no_file).problems == {"file": texts.required("CSV File")}
    assert read(no_file).status == [("error", forms.refused({"file": texts.required("CSV File")}, [views.CSV_FILE], new=True))]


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
    shown = page(client, f"/ui/src/{other}")
    assert shown.values["Directory"] == "+33140000102" and shown.related[0] == ("n33140000102", "Back To Directory")
    assert client.get("/ui/go?to=n33140000102").headers["location"] == BASE + "/n/33140000102"
    for bad in ("abc", "²", "9" * 18, "9" * 19, "9" * 30, "-1"):  # SQLite holds 19 digits at most
        assert client.get(f"/ui/src/{bad}").status_code == 404


def test_too_large_upload_is_refused(web):
    client, state, _, admin = web
    login(client)
    source = state.store.add_source("+33140000101", "csv", "A", contacts=[])
    for path in ("/ui/n/33140000101/src/new", f"/ui/src/{source}/save"):
        response = client.post(
            path,
            content=b"x",
            headers={**ORIGIN, "Content-Length": str(MAX_UPLOAD + 1), "Content-Type": "multipart/form-data; boundary=x",
                     "Accept": "text/html"},
        )
        assert response.status_code == 413
        assert "The request is too large." in read(response).root.text and "At most 5184 KB." in response.text


def test_a_body_too_large_for_a_form_without_a_file_is_not_read(web):
    """Also when its record is gone: the page then reads the form to know its directory."""
    client, *_ = web
    login(client)
    for path in ("/ui/src/99/delete", "/ui/src/99/move", "/ui/src/99/refresh", "/ui/stalwart/servers/old/save",
                 "/ui/stalwart/servers/old/test", "/ui/stalwart/servers/old/delete"):
        response = client.post(path, content=b"csrf=" + b"x" * MAX_SMALL, headers={
            **ORIGIN, "Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html"})
        assert response.status_code == 413, path


def test_the_files_of_the_pages_are_at_cisco_pdms_address(web):
    """The library's style sheet and scripts, and Cisco PDM's own sheet after it, named with their version: a new one is not
    hidden by the browser's copy. CUCM's favicon, at the address where Apache serves cisco-apps' copy of CUCM's images."""
    client, *_ = web
    login(client)
    root = page(client, "/ui/about").root
    sheets = [n.attrs["href"] for n in root.all("link", rel="stylesheet")]
    scripts = [n.attrs["src"] for n in root.all("script")]
    assert [s.split("?")[0] for s in sheets] == [f"{BASE}/static/ciscoapps.css", f"{BASE}/static/cisco-pdm.css"]
    assert sorted(s.split("?")[0] for s in scripts) == [f"{BASE}/static/ciscoapps.js", f"{BASE}/static/idle.js"]
    for address in (*sheets, *scripts):
        response = client.get(address.removeprefix(SITE))
        assert response.status_code == 200 and len(address.rsplit("?v=", 1)[1]) == 12, address
    response = client.get(sheets[1].removeprefix(SITE))
    assert response.headers["content-type"].startswith("text/css") and ".association" in response.text
    assert response.content == client.get("/ui/static/cisco-pdm.css").content
    assert root.first("link", rel="icon").attrs["href"] == f"{BASE}/static/cucm/favicon.ico"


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
    for bad in ("²", "9" * 18, "9" * 30, "-1"):
        response = client.post(f"/ui/src/{bad}/delete", data={"csrf": csrf_of(admin), "action": "yes"}, headers=ORIGIN)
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
    text = client.get("/ui/n/33140000101").text
    assert text.count('name="form"') == 1  # the page's form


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
    assert page(client, "/ui/n/").root.first("link", rel="icon").attrs["href"] == f"{BASE}/static/cucm/favicon.ico"
    for path in ("/ui/static/cucm/Save24.gif", "/ui/static/cucm/favicon.ico", "/ui/static/cucm/ciscologo.gif"):
        assert client.get(path).status_code == 404, path
    assert not [route.path for route in admin.routes() if "/cucm/{" in route.path and "static" in route.path]
    assert not hasattr(admin, "theme")


def test_navigation_is_the_hosts_menu(web):
    """The applications of the host, as on its login page, and CUCM's administration."""
    client, *_ = web
    response = login(client)
    options = read(response).root.first("div", id="topnavbar").all("option")
    assert [(o.attrs["value"], o.text) for o in options] == [(a["key"], a["name"]) for a in APPS]
    assert [o.attrs["value"] for o in options if "selected" in o.attrs] == ["cisco-pdm"]
    assert "Installed Applications" not in response.text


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
        numbers = [row[0] for row in page(client, "/ui/n/", **params).rows]
        return [n for n in ("+33140000101", "+33199009101", "+33140000900") if n in numbers]

    assert found() == ["+33140000101", "+33199009101", "+33140000900"]
    assert found(field="number", op="begins", q="019900") == ["+33199009101"]  # national digits
    assert found(field="number", op="begins", q="+33 1 4") == ["+33140000101", "+33140000900"]
    assert found(field="number", op="ends", q="0900") == ["+33140000900"]
    assert found(field="label", op="contains", q="mais") == ["+33199009101"]
    assert found(field="label", op="empty") == ["+33140000101", "+33140000900"]
    assert found(field="number", op="contains", q="abc") == []
    assert len(found(field="number", op="notempty", q="abc")) == 3  # the text box does not count here
    nothing = page(client, "/ui/n/", field="label", q="zzz")
    assert nothing.rows == [] and "No record matches the search." in nothing.empty
    assert found(field="nope", op="nope", q="0140") == ["+33140000101", "+33140000900"]  # defaults


def test_association_lists_the_sources_then_adds_one(web):
    """As a phone's lines in CUCM: “Source [1] - …”, then “Add a New Source” (CUCM's "Add a new DN")."""
    client, state, *_ = web
    login(client)
    a = state.store.add_source("+33140000101", "csv", "Clients", contacts=[])
    b = state.store.add_source("+33140000101", "csv", "Fournisseurs", contacts=[])
    shown = page(client, "/ui/n/33140000101")
    assoc = shown.groups["Association"]
    assert [(link.attrs["href"], link.text) for link in assoc.all("a")] == [
        (f"{BASE}/src/{a}", "Source [1] - Clients"), (f"{BASE}/src/{b}", "Source [2] - Fournisseurs"),
        (f"{BASE}/n/33140000101/src/new", "Add a New Source")]
    assert [tr.all("td")[0].text for tr in assoc.all("tr")] == ["1", "2", "3"] and "CSV File, 0 contacts" in assoc.text
    assert "+33140000900" not in assoc.text  # no other directories: those are on Find and List
    new = page(client, "/ui/n/33140000101/src/new")  # the type first, as CUCM's Add New Phone
    offered = new.root.first("select", id="kind").all("option")
    assert [(o.attrs["value"], o.text) for o in offered] == [
        ("csv", "CSV File"), ("manual", "Manual Entries"), ("cucm_lines", "CUCM Lines"), ("cucm_users", "CUCM Users")]
    assert new.values["Source Type"] == "CSV File" and new.toolbar == new.bottom == ["Next"]
    assert new.root.first("input", type="file") is None and new.form("pageform")[0] == "get"
    csv_form = new.press(client, "Next", kind="csv")
    assert csv_form.root.first("input", type="file").attrs["name"] == "file" and csv_form.toolbar == ["Save"]
    assert dict(csv_form.form("pageform")[2])["kind"] == "csv"


def test_directory_page_shows_cucm_layout(web):
    client, state, *_ = web
    login(client)
    shown = page(client, "/ui/n/33140000101")
    assert shown.title == "Directory Configuration" and shown.status == [("info", texts.READY)]
    assert list(shown.groups) == ["Association", "Real-time Status", "Directory Information", "Contacts"]
    assert [a.text for a in shown.groups["Association"].all("a")] == ["Add a New Source"]  # no source yet
    assert "Line [" in shown.values["Lines"]  # the phone lines that carry the number
    assert shown.root.first("input", type="file") is None  # sources have pages of their own
    assert shown.toolbar == shown.bottom == ["Save"]  # a line carries it: no Delete


def test_pages_have_no_inline_style(web):
    """The Content-Security-Policy (style-src 'self') would block inline styles, and allows the two scripts of the library
    only, by their addresses."""
    client, state, *_ = web
    login(client)
    state.store.add_source("+33140000101", "csv", "A", contacts=[])
    policy = client.get("/ui/about").headers["content-security-policy"]
    assert f"script-src {BASE}/static/idle.js {BASE}/static/ciscoapps.js;" in policy and "style-src 'self';" in policy
    for path in ("/ui/n/", "/ui/n/33140000101", "/ui/n/33999999999"):
        text = client.get(path).text
        assert " style=" not in text and no_inline_script(text) and text.count("<script") == 2


def test_save_saves_the_directorys_own_settings(web):
    """The directory page's “Save”, as CUCM's Save: the name (sources have their own pages)."""
    client, state, _, admin = web
    login(client)

    def save(label):
        return client.post(
            "/ui/n/33140000101/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": label}, headers=ORIGIN
        )

    assert save("Bureau").status_code == 303 and state.store.labels()["+33140000101"] == "Bureau"
    shown = page(client, "/ui/n/33140000101")
    assert shown.status == [("info", texts.UPDATED)] and shown.values["Display Name on Phone"] == "Bureau"
    assert after(client, save("Bureau")).status == [("info", texts.NO_CHANGE)]
    assert after(client, save("")).status == [("info", texts.UPDATED)]
    assert state.store.labels()["+33140000101"] is None
    long = save("x" * 33)
    assert long.status_code == 400 and read(long).problems == {"label": texts.too_long("Display Name on Phone", 32)}
    assert read(long).values["Display Name on Phone"] == "x" * 33 and state.store.labels()["+33140000101"] is None


def test_times_are_shown_with_their_zone(web):
    _, state, _, admin = web
    state.shared = dataclasses.replace(state.shared, timezone="Europe/Paris")
    assert admin.when("2026-11-19T16:30:05+00:00") == "2026-11-19 17:30 CET"
    assert admin.when("2026-11-19T16:30:05") == "2026-11-19 17:30 CET"  # stored without zone = UTC
    assert admin.when(None) == "" and admin.when("garbage") == "garbage"


def test_the_grey_toolbar_is_shown_only_with_items(web):
    """As CUCM's Find and List Cisco Unified CMs: no empty toolbar under the title bar."""
    client, state, *_ = web
    login(client)
    state.store.add_shared("Fournisseurs")
    for path in ("/ui/n/", "/ui/n/33999999999"):  # Find and List, 404
        assert page(client, path).toolbar == [] and 'id="toolbar' not in client.get(path).text, path
    for path in ("/ui/n/33140000101", "/ui/s/", f"/ui/s/{state.store.shared_labels()[0][0]}", "/ui/s/new"):
        assert page(client, path).toolbar != [], path


def test_the_menus_are_cisco_pdms(web):
    """As in CUCM, a title only opens its menu: the items lead to the pages (the library draws them)."""
    client, *_ = web
    login(client)
    shown = page(client, "/ui/n/")
    assert {title: [word for word, _to in entries] for title, entries in shown.menus.items()} == {
        "System": ["Stalwart Servers", "CUCM Refresh Settings", "Phone Settings", "Directory Sync Jobs"],
        "Directory": ["Line Directory", "Additional Directory"], "Help": ["Contents", "This Page", "About"]}
    assert ("Line Directory", f"{BASE}/n/") in shown.menus["Directory"]
    titles = shown.root.first("ul", id="udm").all(class_="navButton")
    assert len(titles) == 3 and not [t for t in titles if "href" in t.attrs]


def test_a_source_that_is_gone_says_so_and_its_forms_lead_back_to_its_directory(web):
    client, state, _, admin = web
    login(client)
    source = state.store.add_source("+33140000101", "csv", "Clients", contacts=[])
    state.store.remove_source(source)
    shown = page(client, f"/ui/src/{source}")
    assert shown.status_code == 404 and shown.title == "Source Configuration" and texts.gone(str(source)) in shown.root.text

    def post(where, form_token, **extra):
        return client.post(
            f"/ui/src/{source}/{where}",
            data={"csrf": csrf_of(admin), "form": form_token, "dir": "+33140000101", **extra},
            headers=ORIGIN,
        )

    saved = post("save", new_form(admin), name="Autre")  # deleted meanwhile by another admin
    assert saved.status_code == 303 and saved.headers["location"] == BASE + "/n/33140000101"
    assert ("error", views.SOURCE_GONE) in page(client, "/ui/n/33140000101").status
    resent = post("delete", "a-used-token", action="yes")  # the second click of a double click
    assert resent.status_code == 303 and resent.headers["location"] == BASE + "/n/33140000101"
    assert page(client, "/ui/n/33140000101").status == [("info", texts.READY)]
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
    shown = page(client, f"/ui/src/{source.id}")
    assert shown.values["Note"] == "1 line of the file was skipped."
    assert ("info", texts.ADDED) in shown.status and "1 line skipped: " in " ".join(said(shown))


def test_only_a_csv_source_takes_a_file(web):
    client, state, _, admin = web
    login(client)
    other = state.store.add_source("+33140000101", "stalwart", "Carnet",
                                   settings={"v": 1, "server": "lab", "account": "b", "book": "c1", "owner": "o@m.test"})
    response = save_source(client, admin, other, CSV, name="Carnet")
    assert response.status_code == 400 and state.store.source(other).contacts == 0
    assert "is not a CSV file" in read(response).root.text
    assert page(client, f"/ui/src/{other}").root.first("input", type="file") is None


def test_the_shared_menu_has_no_list_of_directories(web):
    """The “Directory” menu leads to the additional directories' Find and List (with “Add New”), not to
    each directory."""
    client, state, *_ = web
    login(client)
    state.store.add_shared("Fournisseurs")
    menus = page(client, "/ui/n/").menus
    assert ("Additional Directory", f"{BASE}/s/") in menus["Directory"] and f"{BASE}/s/new" not in str(menus)
    assert "Fournisseurs" not in str(menus) and "/s/sharedkey" not in str(menus)
