"""The config page (admins only): login through CUCM, sessions, CSRF, directories, CSV uploads."""

import asyncio
import dataclasses
import html
import re

import httpx
import pytest
from starlette.testclient import TestClient

from ciscopdm import config
from ciscopdm.cucm.admins import admins_from_rows
from ciscopdm.cucm.logins import ACCEPTED, NO_ROLE, REFUSED, LoginError, LoginResult
from ciscopdm.cucm.uds import UdsClient, UdsError, UdsNoAccess, UdsUser, basic_auth_header, valid_userid
from ciscopdm.server import create_app
from ciscopdm.web import sessions as sessions_module
from ciscopdm.web.sessions import LoginThrottle, SessionStore
from ciscopdm.web.views import COOKIE, MAX_UPLOAD, AdminViews
from tests.test_phone import EXAMPLE, make_state

BASE = "https://testserver/ui"
ORIGIN = {"Origin": "https://testserver"}
CSV = "Nom;Téléphone\nDupont Jean;01 23 45 67 89\nMartin Paul;06 12 34 56 78\n".encode()


class FakeUds:
    def __init__(self, users=None, error=None):
        self.users = users or {"gbernard": "secret"}
        self.error = error
        self.calls = 0
        self.asked = []
        self.delay = 0.0

    async def authenticate(self, userid, password):
        self.calls += 1
        self.asked.append(userid)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error == "no-access":
            raise UdsNoAccess(userid)
        if self.error == "unreachable":
            raise UdsError("no connection", delivered=False)
        if self.error:
            raise UdsError(self.error)  # e.g. a timeout after the request was sent
        if self.users.get(userid) == password:
            return UdsUser(userid, "Gabriel Bernard")
        return None


class FakeAxlLogin:
    """Checks application users' passwords as CUCM's AXL would."""

    def __init__(self, passwords=None):
        self.passwords = passwords or {"axladmin": "axl-secret"}
        self.calls = []
        self.outcome = None  # force an outcome (e.g. NO_ROLE)
        self.error = None

    async def check(self, userid, password):
        self.calls.append(userid)
        if self.error is not None:
            raise self.error
        if self.outcome is not None:
            return LoginResult(self.outcome)
        return LoginResult(ACCEPTED, "15.0.1") if self.passwords.get(userid) == password else LoginResult(REFUSED)


SUPER = "Standard CCM Super Users"
ADMIN_APP = [{"userid": "axladmin", "groupname": SUPER}]
ADMIN_END = [{"userid": "gbernard", "displayname": "Gabriel Bernard", "groupname": SUPER}]


def set_admins(state, app=ADMIN_APP, end=ADMIN_END):
    """The admin list as Cisco PDM would have read it from CUCM a moment ago."""
    state.admins = admins_from_rows(app, end)


def make_admin(state, uds=None, axl=None):
    slept = []

    async def no_wait(seconds):
        slept.append(seconds)

    admin = AdminViews(state, uds or FakeUds(), axl or FakeAxlLogin(), sleep=no_wait)
    admin.slept = slept
    return admin


@pytest.fixture
def web(tmp_path):
    state = make_state(tmp_path, socket=True)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    set_admins(state)
    uds = FakeUds()
    admin = make_admin(state, uds)
    client = TestClient(
        create_app(state, run_jobs=False, admin=admin),
        base_url="https://testserver",
        headers={"X-Cisco-Pdm-Https": "1"},
        follow_redirects=False,
    )
    yield client, state, uds, admin
    state.store.close()


def login(client, user="gbernard", password="secret"):
    return client.post("/ui/login", data={"username": user, "password": password}, headers=ORIGIN)


def csrf_of(admin):
    (session,) = admin.sessions._sessions.values()
    return session.csrf


IDLE_SCRIPT_TAG = re.compile(r'<script src="https://testserver/ui/static/idle\.js\?v=[0-9a-f]{12}" defer></script>')


def no_inline_script(text):
    """The CSP allows one script, the inactivity box's, by its address (tests/test_inactivity.py):
    a page holds no other script, and nothing inline."""
    return "<script" not in IDLE_SCRIPT_TAG.sub("", text, count=1)


def new_form(admin):
    """A single-use form token, as a rendered page would carry."""
    (session,) = admin.sessions._sessions.values()
    return session.new_form()


def test_plain_http_is_refused(web):
    client, *_ = web
    assert client.get("/ui/login", headers={"X-Cisco-Pdm-Https": ""}).status_code == 403


def test_https_header_is_trusted_only_from_the_socket_or_a_proxy(tmp_path):
    state = make_state(tmp_path, socket=False)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    app = create_app(state, run_jobs=False, admin=AdminViews(state, FakeUds()))
    headers = {"X-Cisco-Pdm-Https": "1"}
    outsider = TestClient(app, base_url="https://testserver", client=("192.0.2.9", 5000))
    assert outsider.get("/ui/login", headers=headers).status_code == 403
    proxy = TestClient(app, base_url="https://testserver", client=("127.0.0.1", 5000))
    assert proxy.get("/ui/login", headers=headers).status_code == 200
    state.store.close()


def test_login_and_session_cookie(web):
    client, _, uds, _ = web
    page = client.get("/ui/login")
    assert page.status_code == 200 and 'name="password"' in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"

    refused = login(client, password="wrong")
    assert refused.status_code == 401 and "Wrong username or password" in refused.text
    assert COOKIE not in refused.cookies

    ok = login(client)
    assert ok.status_code == 303 and ok.headers["location"] == BASE + "/about"  # CUCM's home page
    cookie = ok.headers["set-cookie"]
    assert COOKIE in cookie and "Secure" in cookie and "HttpOnly" in cookie
    assert "SameSite=strict" in cookie and "Path=/;" in cookie and cookie.startswith("__Host-cisco-pdm=")

    home = client.get("/ui/n/")
    assert home.status_code == 200
    for number in ("+33140000101", "+33199009101", "+33140000900", "+33140000102"):
        assert number in home.text  # an admin sees every line's directory, dlee's too
    assert uds.calls == 2


def test_login_from_another_site_is_refused(web):
    client, _, uds, _ = web
    response = client.post(
        "/ui/login", data={"username": "gbernard", "password": "secret"}, headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403 and uds.calls == 0


def test_failed_logins_are_throttled_before_ad_lockout(web):
    client, _, uds, _ = web
    for _ in range(sessions_module.USER_FAILURES):
        assert login(client, password="wrong").status_code == 401
    blocked = login(client)  # even the right password: CUCM is not asked again
    assert blocked.status_code == 429
    assert uds.calls == sessions_module.USER_FAILURES


def test_the_login_name_is_the_full_cucm_user_id(web):
    """As on Cisco Unified CM Administration: no domain is added to a name typed without "@", and
    the login page names none (users of several domains log in alike)."""
    client, state, uds, _ = web
    set_admins(state, end=[{"userid": "gbernard@example.net", "groupname": SUPER}])
    uds.users = {"gbernard@example.net": "secret"}
    page = client.get("/ui/login").text
    assert "the same as for Cisco Unified CM Administration.</p>" in page and "username@" not in page
    assert login(client).status_code == 401 and uds.asked == []
    assert login(client, user="GBernard@Example.net").status_code == 303
    assert uds.asked == ["gbernard@example.net"]


def test_cucm_unreachable_is_not_counted_as_a_failure(web):
    client, _, uds, admin = web
    uds.error = "unreachable"
    for _ in range(5):
        assert login(client).status_code == 503
    assert admin.throttle.wait("gbernard", "testclient") == 0


def test_cucm_timeout_counts_as_a_failure(web):
    """The password reached CUCM, which may still check it against AD."""
    client, _, uds, _ = web
    uds.error = "read timeout"
    for _ in range(sessions_module.USER_FAILURES):
        assert login(client).status_code == 503
    assert login(client).status_code == 429
    assert uds.calls == sessions_module.USER_FAILURES


def test_pages_need_a_session(web):
    client, *_ = web
    response = client.get("/ui/n/33140000101")
    assert response.status_code == 303 and response.headers["location"] == BASE + "/login"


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


def test_logout_ends_the_session(web):
    client, _, _, admin = web
    login(client)
    csrf = csrf_of(admin)
    assert client.post("/ui/logout", data={"csrf": csrf}, headers=ORIGIN).status_code == 303
    assert client.get("/ui/n/").status_code == 303
    assert admin.sessions._sessions == {}


def test_css_is_served(web):
    client, *_ = web
    response = client.get("/ui/static/cisco-pdm.css")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/css")
    # Pages name the stylesheet with its version: a new one is not hidden by the browser's copy.
    page = client.get("/ui/login").text
    href = page.split('rel="stylesheet" href="', 1)[1].split('"', 1)[0]
    assert href.startswith(f"{BASE}/static/cisco-pdm.css?v=") and len(href.rsplit("=", 1)[1]) == 12
    assert client.get(href.removeprefix("https://testserver")).content == response.content
    # CUCM's favicon, at the address where Apache serves cisco-apps' copy of CUCM's images.
    assert f'<link rel="icon" href="{BASE}/static/cucm/favicon.ico">' in page


def test_sessions_expire():
    now = [0.0]
    store = SessionStore(clock=lambda: now[0])
    session = store.create("gbernard", "G")
    now[0] += sessions_module.IDLE_SECONDS - 1
    assert store.get(session.id) is session
    now[0] += sessions_module.IDLE_SECONDS + 1
    assert store.get(session.id) is None


def test_throttle_counts_like_ad():
    """Failures add up until QUIET_SECONDS pass without one, as AD's counter does,
    so slow guessing (one try every 5 minutes) cannot keep adding failures."""
    now = [0.0]
    throttle = LoginThrottle(clock=lambda: now[0])
    tried = 0
    for _ in range(8):  # one attempt every 5 minutes, from minute 0 to minute 35
        if throttle.wait("dupont", "10.0.0.1") == 0:
            throttle.failed("Dupont", "10.0.0.1")
            tried += 1
        now[0] += 5 * 60
    assert tried == sessions_module.USER_FAILURES  # minutes 0, 5 and 10; then blocked until minute 40
    last = 10 * 60  # the third failure
    assert throttle.wait("dupont", "10.0.0.9") == pytest.approx(last + sessions_module.QUIET_SECONDS - now[0])
    now[0] = last + sessions_module.QUIET_SECONDS + 1
    assert throttle.wait("dupont", "10.0.0.9") == 0
    throttle.failed("dupont", "10.0.0.9")  # the count started again
    assert throttle.wait("dupont", "10.0.0.9") == 0


def test_address_limit_counts_checks_in_progress():
    throttle = LoginThrottle(clock=lambda: 0.0)
    for i in range(sessions_module.IP_FAILURES - 1):
        throttle.failed(f"user{i}", "10.0.0.1")
    assert throttle.wait("someone", "10.0.0.1") == 0
    throttle.start("10.0.0.1")
    assert throttle.wait("someone", "10.0.0.1") > 0
    throttle.finish("10.0.0.1")
    assert throttle.wait("someone", "10.0.0.1") == 0


def test_admin_url_must_be_https(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[web]\nadmin_base_url = "http://h/pdm"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="https"):
        config.load(path)
    assert config.load(EXAMPLE).web.admin_base_url == "https://svc.example.net/pdm"


# ----- the UDS client ---------------------------------------------------------

USER_XML = b"""<?xml version="1.0" encoding="UTF-8"?><user uri="x" version="15.0.1"><id>1</id>
<userName>{name}</userName><firstName>Gabriel</firstName><lastName>Bernard</lastName></user>"""


def uds_with(handler):
    return UdsClient("cucm.test", transport=httpx.MockTransport(handler))


def test_uds_accepts_and_refuses():
    seen = []

    def handler(request):
        seen.append((request.url.raw_path, request.headers.get("authorization", ""), request.headers.get("cookie")))
        if request.headers["authorization"] == basic_auth_header("g@example.net", "pw"):
            return httpx.Response(
                200, content=USER_XML.replace(b"{name}", b"g@example.net"), headers={"Set-Cookie": "JSESSIONID=abc"}
            )
        return httpx.Response(401)

    uds = uds_with(handler)
    user = asyncio.run(uds.authenticate("g@example.net", "pw"))
    assert user == UdsUser("g@example.net", "Gabriel Bernard")
    assert asyncio.run(uds.authenticate("g@example.net", "bad")) is None
    assert seen[0][0] == b"/cucm-uds/user/g@example.net"  # "@" as is
    assert seen[1][2] is None  # the first login's session cookie is never sent again
    assert asyncio.run(uds.authenticate("", "pw")) is None and len(seen) == 2


def test_uds_answer_for_another_user_or_error():
    other = uds_with(lambda r: httpx.Response(200, content=USER_XML.replace(b"{name}", b"someone.else")))
    with pytest.raises(UdsError, match="different user"):
        asyncio.run(other.authenticate("g@example.net", "pw"))
    broken = uds_with(lambda r: httpx.Response(500))
    with pytest.raises(UdsError):
        asyncio.run(broken.authenticate("g@example.net", "pw"))


def test_forms_need_an_origin(web):
    client, _, uds, _ = web
    no_origin = client.post("/ui/login", data={"username": "gbernard", "password": "secret"})
    assert no_origin.status_code == 403
    cross = client.post(
        "/ui/login",
        data={"username": "gbernard", "password": "secret"},
        headers={**ORIGIN, "Sec-Fetch-Site": "cross-site"},
    )
    assert cross.status_code == 403 and uds.calls == 0
    same = client.post(
        "/ui/login",
        data={"username": "gbernard", "password": "secret"},
        headers={**ORIGIN, "Sec-Fetch-Site": "same-origin"},
    )
    assert same.status_code == 303


def test_user_id_is_sent_in_cucm_spelling(web):
    client, _, uds, _ = web
    assert login(client, user="GBernard").status_code == 303
    assert uds.asked == ["gbernard"]  # the owner's spelling in CUCM


def test_missing_role_is_refused_like_a_wrong_password_and_counted(web):
    """Only "accepted" opens a session; the page does not say why (it would tell who is an admin)."""
    client, _, uds, admin = web
    uds.error = "no-access"
    for _ in range(sessions_module.USER_FAILURES):
        response = login(client)
        assert response.status_code == 401 and "Wrong username or password, or account not authorized" in html.unescape(response.text)
    assert login(client).status_code == 429 and uds.calls == sessions_module.USER_FAILURES


def test_user_ids_uds_cannot_take():
    assert valid_userid("g@example.net")
    for bad in ("", "a/b", "a:b", "a\\b", "a\nb", "x" * 300):
        assert not valid_userid(bad)


def test_basic_auth_is_latin1_when_possible():
    import base64

    assert base64.b64decode(basic_auth_header("léa", "été")[6:]) == "léa:été".encode("iso-8859-1")
    assert base64.b64decode(basic_auth_header("léa", "€uro")[6:]) == "léa:€uro".encode("utf-8")


def test_uds_403_means_no_access():
    uds = uds_with(lambda r: httpx.Response(403))
    with pytest.raises(UdsNoAccess):
        asyncio.run(uds.authenticate("g@example.net", "pw"))


def test_parallel_logins_from_one_address_are_limited(web):
    """Many logins at once from one address (user IDs that are not admins): none reaches CUCM,
    and the address is throttled after IP_FAILURES."""
    _, state, uds, admin = web
    uds.delay = 0.05
    app = create_app(state, run_jobs=False, admin=admin)

    async def burst():
        transport = httpx.ASGITransport(app=app, client=("203.0.113.7", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            return await asyncio.gather(
                *(
                    client.post(
                        "/ui/login",
                        data={"username": f"user{i}", "password": "Not-A-Real-Pw1!"},
                        headers={**ORIGIN, "X-Cisco-Pdm-Https": "1", "X-Forwarded-For": "203.0.113.7"},
                    )
                    for i in range(40)
                )
            )

    responses = asyncio.run(burst())
    assert uds.calls == 0 and admin.axl_login.calls == []
    assert sum(r.status_code == 401 for r in responses) == sessions_module.IP_FAILURES
    assert sum(r.status_code == 429 for r in responses) == 40 - sessions_module.IP_FAILURES


def test_parallel_admin_logins_from_one_address_are_limited(web):
    """Two admins' checks at most in progress per address."""
    _, state, uds, admin = web
    set_admins(state, end=[{"userid": f"user{i}", "groupname": SUPER} for i in range(10)])
    uds.delay = 0.05
    app = create_app(state, run_jobs=False, admin=admin)

    async def burst():
        transport = httpx.ASGITransport(app=app, client=("203.0.113.7", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            return await asyncio.gather(
                *(
                    client.post(
                        "/ui/login",
                        data={"username": f"user{i}", "password": "Not-A-Real-Pw1!"},
                        headers={**ORIGIN, "X-Cisco-Pdm-Https": "1", "X-Forwarded-For": "203.0.113.7"},
                    )
                    for i in range(10)
                )
            )

    responses = asyncio.run(burst())
    assert uds.calls <= sessions_module.MAX_PENDING_PER_IP
    assert sum(r.status_code == 429 for r in responses) >= 10 - sessions_module.MAX_PENDING_PER_IP


def test_double_click_gets_a_wait_message_not_a_lockout(web):
    _, state, uds, admin = web
    uds.delay = 0.1
    app = create_app(state, run_jobs=False, admin=admin)

    async def twice():
        transport = httpx.ASGITransport(app=app, client=("10.9.9.9", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            post = lambda: client.post(  # noqa: E731
                "/ui/login",
                data={"username": "gbernard", "password": "secret"},
                headers={**ORIGIN, "X-Cisco-Pdm-Https": "1", "X-Forwarded-For": "10.9.9.9"},
            )
            return await asyncio.gather(post(), post())

    first, second = asyncio.run(twice())
    assert first.status_code == 303
    assert second.status_code == 429 and "already in progress" in second.text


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


def test_origin_is_normalized():
    from ciscopdm.web.views import public_origin

    assert public_origin("https://Directories.Example.NET:443/x") == "https://directories.example.net"
    assert public_origin("https://svc.example.net:8443") == "https://svc.example.net:8443"


def test_no_trailing_slash_redirects(web):
    client, *_ = web
    response = client.get("/ui/login/")
    assert response.status_code == 404  # never a redirect to the backend's own address


def test_logout_does_not_clear_the_whole_domain(web):
    client, _, _, admin = web
    login(client)
    response = client.post("/ui/logout", data={"csrf": csrf_of(admin)}, headers=ORIGIN)
    assert "clear-site-data" not in response.headers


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


def test_ipv6_clients_count_per_64(tmp_path):
    state = make_state(tmp_path, socket=True)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    admin = AdminViews(state, FakeUds())

    class R:
        client = None

        def __init__(self, ip):
            from starlette.datastructures import Headers

            self.headers = Headers({"x-forwarded-for": ip})

    assert admin._ip(R("2001:db8:a:b::1")) == admin._ip(R("2001:db8:a:b:ffff::9")) == "2001:db8:a:b::/64"
    assert admin._ip(R("192.0.2.7")) == "192.0.2.7"
    state.store.close()


def test_a_check_sent_before_the_quiet_period_ends_continues_the_streak():
    now = [0.0]
    throttle = LoginThrottle(clock=lambda: now[0])
    throttle.failed("dupont", "10.0.0.1")
    throttle.failed("dupont", "10.0.0.1")
    now[0] = sessions_module.QUIET_SECONDS - 0.1
    started = throttle.now()  # sent just before the end of the quiet period...
    now[0] = sessions_module.QUIET_SECONDS + 0.3  # ...answered just after
    throttle.failed("dupont", "10.0.0.1", started=started)
    assert throttle.wait("dupont", "10.0.0.2") > 0  # 3 failures in one streak, as AD counted them


def test_overall_limit_on_checks_in_progress():
    throttle = LoginThrottle(clock=lambda: 0.0)
    for i in range(sessions_module.MAX_PENDING_TOTAL):
        throttle.start(f"10.0.0.{i}")
    assert throttle.busy("10.9.9.9")
    throttle.finish("10.0.0.0")
    assert not throttle.busy("10.9.9.9")


def test_admin_url_checks():
    from ciscopdm.config import ConfigError, _admin_url

    _admin_url("https://svc.example.net/pdm")
    _admin_url("https://svc.example.net:8443")
    for bad in ("https://host:99999/x", "https://host:abc", "https://exemple-é.fr", "https://user@host/x"):
        with pytest.raises(ConfigError):
            _admin_url(bad)


# ----- Cisco PDM's address, CUCM's images, navigation, Find and List, multi-select ------------------


def test_cisco_pdms_address_opens_the_login_page_then_about(web):
    """web.admin_base_url (/pdm/ -> /ui/) is Cisco PDM's login page, as CUCM's administration's address
    leads to its home page through its login page; the host's root page, https://<host>/, is cisco-apps'."""
    client, *_ = web
    for path in ("/ui/", "/ui"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == f"{BASE}/login", path
        assert response.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert client.get("/ui/login").status_code == 200
    login(client)
    assert client.get("/ui/").headers["location"] == f"{BASE}/login"
    assert client.get("/ui/login").headers["location"] == f"{BASE}/about"  # logged in: the home page
    assert client.get("/ui/n").headers["location"] == f"{BASE}/n/"  # the line directories, where they were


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


def test_navigation_go_has_fixed_targets(web):
    client, state, *_ = web
    ccmadmin = client.get("/ui/go?to=ccmadmin")
    assert ccmadmin.status_code == 303
    assert ccmadmin.headers["location"] == f"https://{state.cfg.cucm.publisher}:8443/ccmadmin/"
    # Browsers check the menu's form redirect against form-action: CUCM's origin, and only it, is allowed.
    csp = ccmadmin.headers["content-security-policy"]
    assert f"form-action 'self' https://{state.cfg.cucm.publisher}:8443;" in csp
    assert client.get("/ui/go?to=lines").headers["location"] == f"{BASE}/n/"  # the line directories' Find and List
    # "Navigation" > Cisco Phone Directories Manager > Go: the home page, as CUCM's; anything else too.
    for target in ("home", "about", "selfcare", "https://evil.example", "//evil.example", ""):
        assert client.get("/ui/go", params={"to": target}).headers["location"] == f"{BASE}/about"
    assert client.get("/ui/go?to=admins").headers["location"] == f"{BASE}/admins"
    assert client.get("/ui/go?to=ccmadmin", headers={"X-Cisco-Pdm-Https": ""}).status_code == 403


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
    script only, the inactivity box's, by its address (tests/test_inactivity.py)."""
    client, state, *_ = web
    page = client.get("/ui/login").text
    assert " style=" not in page and "<script" not in page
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
    import datetime as dt

    _, _, _, admin = web
    admin._tz = dt.timezone(dt.timedelta(hours=1), "CET")
    assert admin._when("2026-11-19T16:30:05+00:00") == "2026-11-19 17:30 CET"
    assert admin._when("2026-11-19T16:30:05") == "2026-11-19 17:30 CET"  # stored without zone = UTC
    assert admin._when(None) == "" and admin._when("garbage") == "garbage"


def test_timezone_setting_is_checked(tmp_path):
    from ciscopdm.config import ConfigError, load

    path = tmp_path / "c.toml"
    path.write_text("", encoding="utf-8")
    with pytest.raises(ConfigError, match="web.timezone"):
        load(path, {"web.timezone": "Mars/Olympus"})


def test_the_grey_toolbar_is_shown_only_with_items(web):
    """As CUCM's Find and List Cisco Unified CMs: no empty toolbar under the title bar."""
    client, state, *_ = web
    login(client)
    state.store.add_shared("Fournisseurs")
    for path in ("/ui/n/", "/ui/admins", "/ui/n/33999999999"):  # Find and List, Administrateurs, 404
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
