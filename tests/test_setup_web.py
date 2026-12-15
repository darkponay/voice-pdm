"""The setup wizard (/ui/setup): a new install set up from the config page, without any secret file.

Setup mode sends every config page to the wizard; a one-time code (store.new_setup_code, as
"cisco-pdm setup-code" prints it) opens a setup session; CUCM's address, account and password
are tested live (fresh AXL and RisPort70 clients, against a fake CUCM behind an httpx
transport), the admin groups read live, the phones' settings checked; “Finish” saves
everything in one call, uses the code up and restarts Cisco PDM. A valid code also opens the
wizard on a configured service (recovery). CUCM's password and the code are never in a page or
a log: every response and log record of these tests is searched for them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import logging
import re
import shutil
import ssl
import subprocess
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest
from defusedxml import ElementTree as ET
from starlette.testclient import TestClient

from ciscopdm import cli
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.risport import RisClient
from ciscopdm.server import State, create_app
from ciscopdm.store import Store
from ciscopdm.web import certs, cucmcheck, setup
from ciscopdm.web.sessions import API_USER_FAILURES, IDLE_SECONDS, SessionStore
from ciscopdm.web.views import COOKIE, AdminViews

BASE = "https://testserver/ui"
ORIGIN = {"Origin": "https://testserver"}
CLIENT_IP = "192.0.2.10"
PUBLISHER = "cucm-pub.example.test"
API_USER = "cisco-pdm-api"
PASSWORD = "Axl-Pa55word!"  # CUCM's password for API_USER: never in a page or a log
OTHER_PASSWORD = "Wr0ng-Pa55word?"
SUPER = "Standard CCM Super Users"
ADMIN_ROWS = [{"mapid": "1", "userid": "axladmin", "groupname": SUPER}]
END_ROWS = [{"mapid": "2", "userid": "gbernard", "displayname": "Gabriel Bernard", "groupname": SUPER}]

# Certificates made for these tests (openssl): a leaf signed by a private CA (certificates only), and
# a self-signed one, as CUCM's Tomcat often is, made with its key by openssl at test time (the fixture
# self_signed): the repository holds no key, even a throwaway one.
CA = """-----BEGIN CERTIFICATE-----
MIIBrTCCAVOgAwIBAgIUJ+n8aCqKO+PcjHgy3tcdSwOg9GMwCgYIKoZIzj0EAwIw
LDEQMA4GA1UECgwHRXhhbXBsZTEYMBYGA1UEAwwPRXhhbXBsZSBSb290IENBMB4X
DTI2MTEyMzAxNDQwOVoXDTQ2MTExODAxNDQwOVowLDEQMA4GA1UECgwHRXhhbXBs
ZTEYMBYGA1UEAwwPRXhhbXBsZSBSb290IENBMFkwEwYHKoZIzj0CAQYIKoZIzj0D
AQcDQgAEr+haH57khKZ9ZwS/tkRuKLPMUWeAwKluYdllGRt27Jx7ySSdtC5kCAdy
QKAtHwx7HtwKAXAV7kdm2n/iqJ/6NaNTMFEwHQYDVR0OBBYEFPaIZSsMK7TolOt/
5Rdjq1fiHSBoMB8GA1UdIwQYMBaAFPaIZSsMK7TolOt/5Rdjq1fiHSBoMA8GA1Ud
EwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIhAINE74tM+36HQST12Tdn4Uh3
EewX3JLZNpweNYfSSsJOAiAIk/I1gR8/Xjz6+XAvzj8NulLomVq5DwhJrJmIMVq6
dg==
-----END CERTIFICATE-----
"""
LEAF = """-----BEGIN CERTIFICATE-----
MIIBvTCCAWOgAwIBAgIUW2wICciQg3Q6TesiVG28A4KnroMwCgYIKoZIzj0EAwIw
LDEQMA4GA1UECgwHRXhhbXBsZTEYMBYGA1UEAwwPRXhhbXBsZSBSb290IENBMB4X
DTI2MTEyMzAxNDQwOVoXDTM2MTEyMDAxNDQwOVowIDEeMBwGA1UEAwwVY3VjbS1z
dWIuZXhhbXBsZS50ZXN0MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEua6CACnH
oo7N9HWxsBazUxdb+T+rGYVppT8HZI89ntLP8xp2Ds0Imz6AcM5py9EyomkZcVNt
G1k+CXHo6Cq+1aNvMG0wIAYDVR0RBBkwF4IVY3VjbS1zdWIuZXhhbXBsZS50ZXN0
MAkGA1UdEwQCMAAwHQYDVR0OBBYEFL3cgabNfEAwM2ZJ3oFPUisaGUaRMB8GA1Ud
IwQYMBaAFPaIZSsMK7TolOt/5Rdjq1fiHSBoMAoGCCqGSM49BAMCA0gAMEUCIQCh
+2iTQJv1FwYYxmShHAZQrmzYr/rg8ysMPIYq42HZ0gIgBtRSMXHOm3AKnbHp2c+Q
0zK4JP8O3ct6Ty0/jOLvtts=
-----END CERTIFICATE-----
"""
LEAF_SHA256 = "D6:58:CF:A0:94:E7:6E:C6:EF:05:13:2D:B4:1D:D1:8A:7E:A1:79:78:45:64:A7:3B:CC:F1:53:E9:B9:8A:C5:73"


def der(pem):
    return ssl.PEM_cert_to_DER_cert(pem)


# The self-signed certificate's subject and names, which the assertions below rely on.
SELF_SIGNED_CONFIG = """[req]
distinguished_name = dn
prompt = no
x509_extensions = v3
[dn]
C = FR
O = Example
OU = Telephonie
CN = cucm-pub.example.test
[v3]
basicConstraints = critical, CA:TRUE
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
subjectAltName = DNS:cucm-pub.example.test, DNS:cucm-pub
"""


@pytest.fixture(scope="module")
def self_signed(tmp_path_factory):
    """A self-signed certificate and its EC P-256 key (cert.pem, key.pem), made by openssl for these
    tests only: (the certificate's PEM, its folder). Skipped without openssl."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("no openssl here")
    folder = tmp_path_factory.mktemp("self-signed")
    (folder / "openssl.cnf").write_text(SELF_SIGNED_CONFIG, encoding="ascii")
    made = subprocess.run([openssl, "req", "-x509", "-config", str(folder / "openssl.cnf"), "-newkey", "ec",
                           "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "3650",
                           "-keyout", str(folder / "key.pem"), "-out", str(folder / "cert.pem")],
                          capture_output=True, text=True, timeout=120)
    if made.returncode != 0:
        pytest.skip(f"openssl cannot make a certificate here: {made.stderr.strip()[:200]}")
    return (folder / "cert.pem").read_text(encoding="ascii"), folder


# ----- a fake CUCM, behind the real AXL and RisPort70 clients ------------------------------


class FakeCucm:
    """CUCM's AXL and RisPort70 as an httpx transport: Basic auth checked, getCCMVersion, the admin
    queries and selectCmDeviceExt. Every request is recorded
    (service, operation, user, host). `fail`: {"axl"|"ris"|"sql": an HTTP status, or an exception}."""

    def __init__(self):
        self.accounts = {API_USER: PASSWORD}
        self.version = "15.0.1.12900(234)"
        self.app, self.end, self.groups = list(ADMIN_ROWS), list(END_ROWS), [SUPER, "Cisco PDM Admins"]
        self.requests = []
        self.queries = []
        self.fail = {}
        self.built = []  # the clients made: (kind, args, kwargs)

    def rows_for(self, query):
        """The admin queries' rows (as tests.test_admins.AdminAxl), for the groups the query names."""
        named = set(re.findall(r"'([^']*)'", query))
        if "FROM applicationuserdirgroupmap" in query:
            return [r for r in self.app if r["groupname"].lower() in named]
        if "FROM enduserdirgroupmap" in query:
            return [r for r in self.end if r["groupname"].lower() in named]
        if "FROM dirgroup" in query:
            return [{"pk": str(i), "groupname": g} for i, g in enumerate(self.groups) if g.lower() in named]
        if "FROM applicationuser" in query:
            return [{"pk": "9", "userid": r["userid"]} for r in self.app if r["userid"].lower() in named]
        if "FROM enduser" in query:
            return [{**r, "pk": "8"} for r in self.end if r["userid"].lower() in named]
        raise AssertionError(query)

    def _user(self, request):
        header = request.headers.get("authorization", "")
        if not header.startswith("Basic "):
            return None, False
        user, _, password = base64.b64decode(header[6:]).decode().partition(":")
        return user, self.accounts.get(user) == password

    def _answer(self, what, body):
        failure = self.fail.get(what)
        if isinstance(failure, Exception):
            raise failure
        if failure == "fault":  # as CUCM answers a request it refuses (HTTP 500)
            return httpx.Response(500, text='<?xml version="1.0"?><soapenv:Envelope xmlns:soapenv='
                                  '"http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body><soapenv:Fault>'
                                  "<faultcode>soapenv:Client</faultcode><faultstring>Refused by the fake CUCM"
                                  "</faultstring></soapenv:Fault></soapenv:Body></soapenv:Envelope>")
        if isinstance(failure, int):
            return httpx.Response(failure, text="refused")
        envelope = ('<?xml version="1.0"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
                    f'xmlns:ns="http://www.cisco.com/AXL/API/15.0"><soapenv:Body>{body}</soapenv:Body></soapenv:Envelope>')
        return httpx.Response(200, text=envelope)

    def handler(self, request):
        user, right = self._user(request)
        content = request.content.decode()
        if request.url.path == "/axl/":
            op = re.search(r"<ns:(\w+)>", content).group(1)
            self.requests.append(("axl", op, user, request.url.host))
            if self.fail.get("axl_auth") or not right:
                return httpx.Response(401, text="Unauthorized")
            if op == "getCCMVersion":
                return self._answer("axl", "<ns:getCCMVersionResponse><return><componentVersion><version>"
                                    f"{self.version}</version></componentVersion></return></ns:getCCMVersionResponse>")
            sql = ET.fromstring(content).find(".//sql").text
            self.queries.append(sql)
            rows = self.rows_for(sql)
            xml = "".join("<row>" + "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in r.items() if v is not None)
                          + "</row>" for r in rows)
            return self._answer("sql", f"<ns:executeSQLQueryResponse><return>{xml}</return></ns:executeSQLQueryResponse>")
        if request.url.path.endswith("/RISService70"):
            self.requests.append(("ris", "selectCmDeviceExt", user, request.url.host))
            if not right:
                return httpx.Response(401, text="Unauthorized")
            return self._answer("ris", "<ns1:selectCmDeviceResponse xmlns:ns1=\"http://schemas.cisco.com/ast/soap\">"
                                "<ns1:selectCmDeviceReturn><ns1:SelectCmDeviceResult><ns1:TotalDevicesFound>0"
                                "</ns1:TotalDevicesFound><ns1:CmNodes></ns1:CmNodes></ns1:SelectCmDeviceResult>"
                                "</ns1:selectCmDeviceReturn></ns1:selectCmDeviceResponse>")
        raise AssertionError(request.url)

    def install(self, monkeypatch):
        """Cisco PDM's live tests build their clients through this transport."""
        transport = httpx.MockTransport(self.handler)

        def axl(*args, **kwargs):
            self.built.append(("axl", args, kwargs))
            return AxlClient(*args, transport=transport, retry_delay=0, **kwargs)

        def ris(*args, **kwargs):
            self.built.append(("ris", args, kwargs))
            return RisClient(*args, transport=transport, **kwargs)

        monkeypatch.setattr(cucmcheck, "AxlClient", axl)
        monkeypatch.setattr(cucmcheck, "RisClient", ris)
        return self

    def sent(self, service=None):
        return [r for r in self.requests if service is None or r[0] == service]


# ----- the service in setup mode, and its config page -----------------------------------------


def bootstrap(tmp_path, cucm=False):
    """The bootstrap file as the installer writes it; with `cucm`, CUCM's address and account set
    on the config page (in the database), else none (setup mode)."""
    path = tmp_path / "config.toml"
    path.write_text(f"""
[web]
admin_base_url = "{BASE}"
listen_socket = "/run/cisco-pdm/http.sock"
[database]
path = "{(tmp_path / 'cisco-pdm.db').as_posix()}"
""", encoding="utf-8")
    if cucm:
        store = Store(tmp_path / "cisco-pdm.db")
        try:
            store.set_settings({"cucm.publisher": PUBLISHER, "cucm.api_user": API_USER}, by="gbernard")
        finally:
            store.close()
    return path


def text_of(response):
    return re.sub(r"\s+", " ", html.unescape(response.text))


def words(response):
    """A page's text as it reads (no tags)."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(response.text)))


def status_box(response):
    text = text_of(response)
    start = text.index("<legend>Status</legend>")
    return text[start:text.index("</fieldset>", start)]


def under_a_field(response, message):
    return re.search(r'<ul class="problems"><li>[^<]*' + re.escape(message), text_of(response)) is not None


def make_service(tmp_path, monkeypatch, caplog, *, setup_mode=True, cucm=False, secrets=()):
    """Cisco PDM started on the bootstrap file (setup mode unless told otherwise), its config page,
    a fake CUCM, and a client that keeps every response (searched for `secrets` at the end)."""
    caplog.set_level(logging.DEBUG)
    path = bootstrap(tmp_path, cucm=cucm)
    cfg = cli.effective_config(path)
    store = Store(cfg.database.path)
    state = State(cfg, store=store, setup_mode=setup_mode)
    restarts = []
    state.on_restart = lambda: restarts.append(True)  # as serve(): stops the server, exits with 75
    slept = []

    async def no_wait(seconds):
        slept.append(seconds)

    admin = AdminViews(state, None, None, sleep=no_wait)
    client = TestClient(create_app(state, run_jobs=False, admin=admin), base_url="https://testserver",
                        headers={"X-Cisco-Pdm-Https": "1", "X-Forwarded-For": CLIENT_IP}, follow_redirects=False)
    seen = []
    real = client.request

    def request(*args, **kwargs):
        response = real(*args, **kwargs)
        seen.append(response)
        return response

    monkeypatch.setattr(client, "request", request)
    cucm_fake = FakeCucm().install(monkeypatch)
    return SimpleNamespace(client=client, state=state, store=store, admin=admin, path=path, cucm=cucm_fake,
                           restarts=restarts, seen=seen, slept=slept, secrets=list(secrets))


def nothing_leaked(t, caplog):
    secrets = [PASSWORD, OTHER_PASSWORD, *t.secrets]
    assert t.seen
    for response in t.seen:
        shown = response.text + "".join(f"{k}: {v}\n" for k, v in response.headers.items())
        for secret in secrets:
            assert secret not in shown, response.request.url
            assert secret.replace("-", "") not in shown or len(secret) < 12, response.request.url
    records = [r for when in ("setup", "call", "teardown") for r in caplog.get_records(when)]
    assert records
    for record in records:
        logged = record.getMessage() + repr(record.args) + (record.exc_text or "")
        assert not any(s in logged for s in secrets), f"a secret in a {record.levelname} of {record.name}"


@pytest.fixture
def fresh(tmp_path, monkeypatch, caplog):
    """A new install in setup mode, with a setup code (never shown again, never logged)."""
    t = make_service(tmp_path, monkeypatch, caplog)
    t.code = t.store.new_setup_code()
    t.secrets.append(t.code)
    yield t
    nothing_leaked(t, caplog)
    t.store.close()


def type_code(t, code=None, ip=CLIENT_IP):
    return t.client.post("/ui/setup", data={"code": t.code if code is None else code},
                         headers={**ORIGIN, "X-Forwarded-For": ip})


def setup_session(t):
    (session,) = t.admin.setup_sessions._sessions.values()
    return session


def post(t, path, **data):
    session = setup_session(t)
    fields = {"csrf": session.csrf, "form": session.new_form(), **data}
    return t.client.post(path, data=fields, headers=ORIGIN)


def cucm_form(**changes):
    return {"cucm-publisher": PUBLISHER, "cucm-api-user": API_USER, "password": PASSWORD, "cucm-axl-version": "15.0",
            "cucm-ca-pem": "", "action": "next", **changes}


def phones_form(**changes):
    return {"web-phone-base-url": "http://testserver/pdm", "general-default-region": "FR",
            "phones-language": "fr", "phones-dial-format": "e164", "phones-outside-prefix": "0",
            "phones-check-subscriptions": "1", **changes}


def through_cucm(t):
    assert type_code(t).status_code == 303
    response = post(t, "/ui/setup/cucm", **cucm_form())
    assert response.status_code == 303 and response.headers["location"] == BASE + "/setup/admins", text_of(response)


def through_admins(t):
    through_cucm(t)
    response = post(t, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "", "action": "next"})
    assert response.status_code == 303 and response.headers["location"] == BASE + "/setup/phones", text_of(response)


def through_phones(t):
    through_admins(t)
    response = post(t, "/ui/setup/phones", **phones_form())
    assert response.status_code == 303 and response.headers["location"] == BASE + "/setup/finish", text_of(response)


# ----- setup mode ----------------------------------------------------------------------------------


def test_setup_mode_sends_every_config_page_to_the_wizard(fresh):
    client = fresh.client
    for path in ("/ui", "/ui/", "/ui/login", "/ui/admins", "/ui/settings/cucm", "/ui/s/", "/ui/stalwart/servers",
                 "/ui/go?to=ccmadmin", "/ui/n/", "/ui/n/33140000101"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == BASE + "/setup", path
    for path in ("/ui/login", "/ui/logout", "/ui/settings/restart", "/ui/settings/cucm/save"):
        response = client.post(path, data={"username": "axladmin", "password": "x"}, headers=ORIGIN)
        assert response.status_code == 303 and response.headers["location"] == BASE + "/setup", path
    assert client.get("/ui/static/cisco-pdm.css").status_code == 200
    assert client.get("/ui/", headers={"X-Cisco-Pdm-Https": ""}).status_code == 403  # HTTPS only, as every page
    page = client.get("/ui/setup")
    assert page.status_code == 200 and 'name="code"' in page.text
    assert '<nav class="menubar"' not in page.text and "Logout" not in page.text  # nobody is logged in
    assert "sudo -u cisco-pdm cisco-pdm setup-code" in text_of(page)
    # The code's note says what the wizard does: valid an hour, the last code only, wrong codes
    # limited per address (never "after 5 wrong codes, it is no longer valid").
    assert ("It works for one hour, until the end of the setup; only the last code printed works. After 3 wrong codes "
            "from one address, wait 30 minutes.") in words(page)
    assert "no longer valid (the command gives a new one)" not in words(page)
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "form-action 'self';" in page.headers["content-security-policy"]  # no CUCM to go to yet
    assert client.get("/ui/setup", headers={"X-Cisco-Pdm-Https": ""}).status_code == 403
    assert fresh.state.health()["setup_mode"] is True


# ----- step “Code” -------------------------------------------------------------------------------


def test_a_right_code_opens_a_setup_session_and_a_wrong_one_does_not(fresh, caplog):
    wrong = type_code(fresh, "abcd-efgh-ijkm-npqr")
    assert wrong.status_code == 401 and setup.CODE_REFUSED in text_of(wrong)
    assert setup.SETUP_COOKIE not in wrong.headers.get("set-cookie", "")
    assert 'value="abcd' not in wrong.text  # the code typed is never shown again
    assert fresh.slept and abs(sum(fresh.slept) - 1.5) < 0.5  # answered as late as a refused login
    right = type_code(fresh, fresh.code.upper().replace("-", " "))  # case, spaces and dashes do not matter
    assert right.status_code == 303 and right.headers["location"] == BASE + "/setup/cucm"
    cookie = right.headers["set-cookie"]
    assert cookie.startswith(f"{setup.SETUP_COOKIE}=") and "Secure" in cookie and "HttpOnly" in cookie
    assert "SameSite=strict" in cookie and "Path=/;" in cookie and COOKIE + "=" not in cookie
    page = fresh.client.get("/ui/setup/cucm")
    assert page.status_code == 200 and 'name="cucm-publisher"' in page.text
    assert "Quit Setup" in text_of(page) and fresh.store.setup_code_valid()  # valid until “Finish”
    assert fresh.client.get("/ui/setup").headers["location"] == BASE + "/setup/cucm"  # where the wizard is
    assert any("setup wizard was opened from 192.0.2.10" in r.getMessage() for r in caplog.records)
    assert fresh.admin.sessions._sessions == {}  # never an admin session


def test_a_code_needs_the_right_origin_and_https(fresh):
    assert fresh.client.post("/ui/setup", data={"code": fresh.code},
                             headers={"Origin": "https://evil.example"}).status_code == 403
    assert fresh.client.post("/ui/setup", data={"code": fresh.code},
                             headers={**ORIGIN, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert fresh.client.post("/ui/setup", data={"code": fresh.code},
                             headers={**ORIGIN, "X-Cisco-Pdm-Https": ""}).status_code == 403
    assert fresh.admin._wizard is None
    assert type_code(fresh, "").status_code == 400


def test_wrong_codes_are_throttled_per_address_and_never_kill_the_code(fresh):
    for _ in range(setup.CODE_FAILURES):
        assert type_code(fresh, "wrong-code").status_code == 401
    blocked = type_code(fresh)  # even the right code: this address waits
    assert blocked.status_code == 429 and "Too many wrong codes from this address" in text_of(blocked)
    assert fresh.store.setup_code_valid()
    assert type_code(fresh, ip="192.0.2.77").status_code == 303  # another address may still use it
    fresh.store.use_setup_code()
    code = fresh.store.new_setup_code()
    fresh.secrets.append(code)
    for n in range(10):  # from many addresses: the code survives (nobody can end it by typing wrong ones)
        assert type_code(fresh, "wrong-code", ip=f"198.51.100.{n}").status_code == 401
    assert fresh.store.setup_code_valid() and type_code(fresh, code, ip="198.51.100.200").status_code == 303


def test_wrong_codes_from_others_never_end_an_open_wizard(fresh):
    """Second security review: wrong codes from 2 addresses used to end the
    admin's wizard in progress (the code's tries were shared by everyone)."""
    assert type_code(fresh).status_code == 303  # the admin's wizard is open
    others = TestClient(fresh.client.app, base_url="https://testserver", follow_redirects=False,
                        headers={"X-Cisco-Pdm-Https": "1"})
    for n in range(6):
        response = others.post("/ui/setup", data={"code": "aaaa-aaaa-aaaa-aaaa"},
                               headers={**ORIGIN, "X-Forwarded-For": f"203.0.113.{n % 2 + 1}"})
        assert response.status_code in (401, 429)
    still = fresh.client.get("/ui/setup/cucm")
    assert still.status_code == 200 and fresh.admin._wizard is not None


def test_an_expired_or_replaced_code_ends_the_setup_session(fresh):
    assert type_code(fresh).status_code == 303
    code = fresh.store.new_setup_code()  # "cisco-pdm setup-code" run again: the old one stops working
    fresh.secrets.append(code)
    ended = fresh.client.get("/ui/setup/cucm")
    assert ended.status_code == 303 and ended.headers["location"] == BASE + "/setup?ended=1"
    assert f'{setup.SETUP_COOKIE}=""' in ended.headers["set-cookie"] and fresh.admin._wizard is None
    page = fresh.client.get("/ui/setup?ended=1")
    assert setup.SETUP_ENDED in text_of(page)
    assert type_code(fresh, code).status_code == 303
    fresh.store.new_setup_code(seconds=-1)
    assert fresh.client.get("/ui/setup/admins").headers["location"] == BASE + "/setup?ended=1"


def test_the_setup_session_ends_after_30_minutes_idle(fresh):
    now = [1000.0]
    fresh.admin.setup_sessions = SessionStore(clock=lambda: now[0])
    assert type_code(fresh).status_code == 303
    now[0] += IDLE_SECONDS - 5
    assert fresh.client.get("/ui/setup/cucm").status_code == 200
    now[0] += IDLE_SECONDS + 1
    assert fresh.client.get("/ui/setup/cucm").headers["location"] == BASE + "/setup?ended=1"


def test_a_code_typed_again_replaces_the_previous_wizard(fresh):
    assert type_code(fresh).status_code == 303
    first = setup_session(fresh)
    other = TestClient(fresh.client.app, base_url="https://testserver",
                       headers={"X-Cisco-Pdm-Https": "1", "X-Forwarded-For": "192.0.2.20"}, follow_redirects=False)
    assert other.post("/ui/setup", data={"code": fresh.code}, headers=ORIGIN).status_code == 303
    assert first.id not in fresh.admin.setup_sessions._sessions  # one wizard at a time
    assert fresh.client.get("/ui/setup/cucm").headers["location"] == BASE + "/setup?ended=1"


def test_wizard_forms_need_their_tokens(fresh):
    assert type_code(fresh).status_code == 303
    session = setup_session(fresh)
    data = cucm_form()
    assert fresh.client.post("/ui/setup/cucm", data={**data, "csrf": "nope", "form": session.new_form()},
                             headers=ORIGIN).status_code == 403
    assert fresh.client.post("/ui/setup/cucm", data={**data, "csrf": session.csrf, "form": session.new_form()},
                             headers={"Origin": "https://evil.example"}).status_code == 403
    resent = fresh.client.post("/ui/setup/cucm", data={**data, "csrf": session.csrf, "form": "used"}, headers=ORIGIN)
    assert resent.status_code == 303 and resent.headers["location"] == BASE + "/setup/cucm"
    assert fresh.cucm.requests == []  # nothing was tested
    forged = TestClient(fresh.client.app, base_url="https://testserver", follow_redirects=False,
                        headers={"X-Cisco-Pdm-Https": "1", "Cookie": f"{setup.SETUP_COOKIE}={session.id}x"})
    assert forged.post("/ui/setup/cucm", data=data, headers=ORIGIN).headers["location"] == BASE + "/setup?ended=1"


def test_steps_cannot_be_skipped(fresh):
    assert type_code(fresh).status_code == 303
    for path in ("/ui/setup/admins", "/ui/setup/phones", "/ui/setup/finish"):
        assert fresh.client.get(path).headers["location"] == BASE + "/setup/cucm", path
    assert fresh.client.get("/ui/setup/admins", follow_redirects=True).status_code == 200
    assert post(fresh, "/ui/setup/finish").headers["location"] == BASE + "/setup/cucm"
    assert fresh.store.settings() == {}


def test_quit_ends_the_wizard_without_saving(fresh):
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/quit")
    assert response.status_code == 303 and fresh.admin._wizard is None
    assert fresh.client.get("/ui/setup/cucm").headers["location"].startswith(BASE + "/setup")
    assert fresh.store.settings() == {} and fresh.store.setup_code_valid()


# ----- step “CUCM” -------------------------------------------------------------------------------


def test_the_cucm_step_refuses_values_that_cannot_work_without_asking_cucm(fresh):
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/cucm", **cucm_form(password=""))  # no password anywhere yet
    assert response.status_code == 400 and under_a_field(response, setup.PASSWORD_MISSING)
    for changes, field, message in (
        ({"cucm-publisher": ""}, "cucm.publisher", "Type the publisher's name (FQDN) or IP address"),
        ({"cucm-publisher": "https://cucm.example.test/"}, "cucm.publisher", "without https://, port or path"),
        ({"cucm-api-user": "phone:dir"}, "cucm.api_user", "Type the user ID of a CUCM application user"),
        ({"cucm-axl-version": "15"}, "cucm.axl_version", "The AXL version is written like 15.0"),
        ({"cucm-ca-pem": "not a certificate"}, "cucm.ca_pem", "Paste one or more certificates in PEM format"),
        ({"cucm-ca-pem": "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"}, "cucm.ca_pem",
         "is not a readable PEM certificate"),
    ):
        response = post(fresh, "/ui/setup/cucm", **cucm_form(**changes))
        assert response.status_code == 400 and under_a_field(response, message), (field, status_box(response))
        assert "Nothing was kept." in status_box(response)
        assert 'type="password"' in response.text and PASSWORD not in response.text
    assert fresh.cucm.requests == [] and fresh.admin._wizard.cucm is None


def test_the_cucm_step_tests_axl_and_risport_live_with_one_guard(fresh, caplog):
    assert type_code(fresh).status_code == 303
    tested = post(fresh, "/ui/setup/cucm", **cucm_form(action="test", **{"cucm-ca-pem": CA}))
    assert tested.status_code == 200, status_box(tested)
    assert f"Connection to CUCM successful: {PUBLISHER} answers AXL (CUCM 15.0.1.12900(234)), and RisPort70 answers" in \
        status_box(tested)
    assert fresh.cucm.sent() == [("axl", "getCCMVersion", API_USER, PUBLISHER),
                                 ("ris", "selectCmDeviceExt", API_USER, PUBLISHER)]
    (_, axl_args, axl_kw), (_, ris_args, ris_kw) = fresh.cucm.built
    assert axl_kw["guard"] is ris_kw["guard"] and axl_kw["version"] == "15.0"  # one AuthGuard for both
    assert isinstance(axl_kw["verify"], ssl.SSLContext)
    assert [c["subject"] for c in axl_kw["verify"].get_ca_certs()] == [((("organizationName", "Example"),),
                                                                        (("commonName", "Example Root CA"),))]
    assert fresh.store.settings() == {} and fresh.store.secret("cucm_password") is None  # nothing saved
    assert fresh.admin._wizard.cucm["cucm.publisher"] == PUBLISHER
    assert any("CUCM test by setup (192.0.2.10)" in r.getMessage() and "ok (CUCM" in r.getMessage()
               for r in caplog.records)
    assert "leave the field empty to use it" in text_of(tested)  # the password typed is kept, never shown
    following = post(fresh, "/ui/setup/cucm", **cucm_form(password="", **{"cucm-ca-pem": CA}))
    assert following.headers["location"] == BASE + "/setup/admins"
    assert len(fresh.cucm.sent("axl")) == 2  # tested again with the kept password
    assert "Connection to CUCM successful" in status_box(fresh.client.get("/ui/setup/admins"))


@pytest.mark.parametrize("fail, field, message", [
    ({"axl": 403}, "cucm.api_user", "give the account the roles “Standard AXL API Users”"),
    ({"ris": 403}, "cucm.api_user", "refuses RisPort70 (HTTP 403)"),
    ({"axl": httpx.ConnectError("[Errno 11001] getaddrinfo failed")}, "cucm.publisher",
     f"Cisco PDM cannot reach {PUBLISHER} on port 8443"),
    ({"axl": httpx.ConnectTimeout("timed out")}, "cucm.publisher", "does not answer on port 8443 (timeout)"),
    ({"axl": httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate "
                                "(_ssl.c:1032)")}, "cucm.ca_pem", "is not recognized (self-signed certificate)"),
    ({"axl": httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname mismatch, "
                                "certificate is not valid for 'cucm-pub.example.test'. (_ssl.c:1032)")},
     "cucm.publisher", "is not issued for this name"),
    ({"axl": "fault"}, "cucm.axl_version", "is the AXL version 15.0 CUCM's"),
    ({"ris": httpx.ConnectError("refused")}, "cucm.risport_nodes", "No RisPort70 node answers"),
])
def test_a_failed_test_keeps_nothing_and_says_why(fresh, fail, field, message):
    assert type_code(fresh).status_code == 303
    fresh.cucm.fail = fail
    response = post(fresh, "/ui/setup/cucm", **cucm_form())
    assert response.status_code == 400 and message in status_box(response), status_box(response)
    assert "Nothing was kept." in status_box(response)
    if field != "cucm.risport_nodes":  # not a field of the wizard
        assert under_a_field(response, message)
    assert fresh.admin._wizard.cucm is None and fresh.store.settings() == {}
    assert fresh.admin.throttle.wait(API_USER, CLIENT_IP, limit=API_USER_FAILURES) == 0  # not a refused password


def test_a_refused_password_is_counted_and_cisco_pdm_stops_before_cucm_locks_the_account(fresh):
    assert type_code(fresh).status_code == 303
    for _ in range(API_USER_FAILURES):
        response = post(fresh, "/ui/setup/cucm", **cucm_form(password=OTHER_PASSWORD))
        assert response.status_code == 400 and "CUCM refuses the account cisco-pdm-api or its password" in \
            status_box(response)
        assert under_a_field(response, "CUCM refuses the account")
    assert len(fresh.cucm.sent()) == API_USER_FAILURES  # one request each: the guard sends nothing more
    assert fresh.admin._wizard.password is None  # a refused password is not kept
    blocked = post(fresh, "/ui/setup/cucm", **cucm_form())  # even the right password
    assert blocked.status_code == 429 and "Too many refused passwords for the account cisco-pdm-api" in \
        status_box(blocked)
    assert len(fresh.cucm.sent()) == API_USER_FAILURES
    assert [r[0] for r in fresh.store.login_failures(0)] == [API_USER]  # kept across a restart, as logins'


def test_the_certificate_presented_by_cucm_is_shown_and_put_in_the_field(fresh, monkeypatch):
    asked = []

    async def presented(host, port=8443, timeout=10):
        asked.append((host, port))
        return [certs.describe(der(LEAF)), certs.describe(der(CA))]

    monkeypatch.setattr(certs, "presented_chain", presented)
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/cucm", **cucm_form(action="fetch"))
    assert response.status_code == 200 and asked == [(PUBLISHER, 8443)]
    text = text_of(response)
    assert LEAF_SHA256 in text and "CN=cucm-sub.example.test" in text and "O=Example, CN=Example Root CA" in text
    assert "Names: cucm-sub.example.test" in text and "(certificate authority)" in text
    assert ("Compare the SHA-256 fingerprint of the first line below with the one Cisco Unified OS "
            "Administration") in text
    field = re.search(r'<textarea id="cucm-ca-pem"[^>]*>(.*?)</textarea>', response.text, re.S).group(1)
    # CUCM's own certificate only (the one compared), in the field: not tested, not saved
    assert field.count("-----BEGIN CERTIFICATE-----") == 1
    assert fresh.cucm.requests == [] and fresh.admin._wizard.cucm is None
    assert "leave the field empty to use it" in text  # the password typed is kept for this account only
    following = post(fresh, "/ui/setup/cucm", **cucm_form(password="", **{"cucm-ca-pem": html.unescape(field)}))
    assert following.headers["location"] == BASE + "/setup/admins"
    verify = fresh.cucm.built[0][2]["verify"]
    # Only CUCM's own certificate is trusted (not the CA it sent): one certificate, and no CA.
    assert verify.cert_store_stats()["x509"] == 1 and verify.get_ca_certs() == []
    assert verify.verify_flags & getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)  # trusted as itself
    # The kept password only goes where it was typed for.
    moved = post(fresh, "/ui/setup/cucm", **cucm_form(password="", **{"cucm-publisher": "cucm-other.example.test"}))
    assert moved.status_code == 400 and under_a_field(moved, setup.PASSWORD_MISSING)
    assert all(r[3] == PUBLISHER for r in fresh.cucm.requests)


def test_a_certificate_that_cannot_be_read_says_why(fresh, monkeypatch):
    async def presented(host, port=8443, timeout=10):
        raise certs.CertError(f"cannot connect to {host}:8443: Connection refused")

    monkeypatch.setattr(certs, "presented_chain", presented)
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/cucm", **cucm_form(action="fetch"))
    assert response.status_code == 502 and "Cisco PDM cannot read the certificate of cucm-pub.example.test" in \
        status_box(response)
    bad = post(fresh, "/ui/setup/cucm", **cucm_form(action="fetch", **{"cucm-publisher": "x/y"}))
    assert bad.status_code == 400 and under_a_field(bad, "without https://, port or path")


def test_a_slow_cucm_does_not_hold_the_page_past_the_proxy(fresh, monkeypatch):
    from ciscopdm.web import views

    monkeypatch.setattr(views, "REFRESH_WAIT_SECONDS", 0.2)

    async def slow(*args, **kwargs):
        await asyncio.sleep(1)
        return cucmcheck.CheckResult(True, "ok", version="15", authenticated=True)

    monkeypatch.setattr(cucmcheck, "run_check", slow)
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/cucm", **cucm_form())
    assert response.status_code == 503 and cucmcheck.CHECK_SLOW in status_box(response)
    assert fresh.admin._wizard.cucm is None


# ----- step “Administrators” --------------------------------------------------------------------


def test_the_admins_step_reads_who_can_log_in_and_refuses_nobody(fresh):
    through_cucm(fresh)
    page = fresh.client.get("/ui/setup/admins")
    assert page.status_code == 200 and SUPER in page.text  # the default group, as Cisco PDM's default
    read = post(fresh, "/ui/setup/admins", **{"web-admin-groups": f"{SUPER}\nNo Such Group", "web-admin-users": "",
                                              "action": "read"})
    assert read.status_code == 200, status_box(read)
    text = text_of(read)
    assert "2 accounts will be able to log in to the configuration site." in text
    assert "axladmin" in text and "Gabriel Bernard" in text and "Application User" in text
    assert "CUCM has no access control group “No Such Group”" in text
    sql = [r for r in fresh.cucm.requests if r[1] == "executeSQLQuery"]
    assert sql and all(r[2] == API_USER for r in sql)  # read with the account just tested
    nobody = post(fresh, "/ui/setup/admins", **{"web-admin-groups": "Empty Group", "web-admin-users": "",
                                                "action": "next"})
    assert nobody.status_code == 400 and setup.NOBODY in status_box(nobody)
    empty = post(fresh, "/ui/setup/admins", **{"web-admin-groups": "", "web-admin-users": "", "action": "next"})
    assert empty.status_code == 400 and under_a_field(empty, "nobody could log in")
    bad = post(fresh, "/ui/setup/admins", **{"web-admin-groups": "it's", "web-admin-users": "", "action": "next"})
    assert bad.status_code == 400 and under_a_field(bad, "without quotation marks")
    fresh.cucm.fail = {"sql": "fault"}
    failed = post(fresh, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "", "action": "next"})
    assert failed.status_code == 400 and "refuses its reading of the groups" in status_box(failed)
    fresh.cucm.fail = {}
    ok = post(fresh, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "gbernard", "action": "next"})
    assert ok.headers["location"] == BASE + "/setup/phones"
    assert fresh.admin._wizard.access == {"web.admin_groups": [SUPER], "web.admin_users": ["gbernard"]}
    assert fresh.store.settings() == {}


def test_another_cucm_account_reads_the_admins_again(fresh):
    through_admins(fresh)
    fresh.cucm.accounts["other-api"] = OTHER_PASSWORD
    changed = post(fresh, "/ui/setup/cucm", **cucm_form(password=OTHER_PASSWORD, **{"cucm-api-user": "other-api"}))
    assert changed.headers["location"] == BASE + "/setup/admins"
    assert fresh.admin._wizard.access is None  # who is an admin is read again with this account
    assert fresh.client.get("/ui/setup/phones").headers["location"] == BASE + "/setup/admins"


# ----- step “Phones” -------------------------------------------------------------------------


def test_the_phones_step_suggests_the_address_and_checks_every_value(fresh):
    through_admins(fresh)
    page = fresh.client.get("/ui/setup/phones")
    assert page.status_code == 200 and 'value="http://testserver/pdm"' in page.text  # from admin_base_url's host
    for changes, message in (
        ({"web-phone-base-url": ""}, "An http:// (or https://) address"),
        ({"web-phone-base-url": "ftp://x"}, "An http:// (or https://) address"),
        ({"general-default-region": "UK"}, "Type a known two-letter country code"),
        ({"phones-language": "it"}, "Choose one of the values offered."),
        ({"phones-outside-prefix": "0a"}, "contains only digits"),
        ({"phones-check-subscriptions": "maybe"}, "Choose Yes or No."),
    ):
        response = post(fresh, "/ui/setup/phones", **phones_form(**changes))
        assert response.status_code == 400 and under_a_field(response, message), (changes, status_box(response))
    assert fresh.admin._wizard.phones is None
    ok = post(fresh, "/ui/setup/phones", **phones_form(**{"phones-language": "en", "general-default-region": "be"}))
    assert ok.headers["location"] == BASE + "/setup/finish"
    assert fresh.admin._wizard.phones["phones.language"] == "en"
    assert fresh.admin._wizard.phones["general.default_region"] == "BE"


# ----- “Finish” --------------------------------------------------------------------------------


def test_finish_saves_everything_at_once_uses_the_code_up_and_restarts(fresh, monkeypatch, caplog):
    through_phones(fresh)
    summary = fresh.client.get("/ui/setup/finish")
    text = words(summary)
    assert summary.status_code == 200 and PUBLISHER in text and "typed during the setup" in text
    assert "axladmin" in text and "http://testserver/pdm" in text and "Check Subscriptions: Yes" in text
    calls = []
    real = fresh.store.set_settings

    def set_settings(values, by=None, secrets=None):
        calls.append((dict(values), by, dict(secrets or {})))
        return real(values, by, secrets)

    monkeypatch.setattr(fresh.store, "set_settings", set_settings)
    done = post(fresh, "/ui/setup/finish")
    assert done.status_code == 200, status_box(done)
    ((values, by, secrets),) = calls  # ONE call: everything, or nothing
    assert by == "setup (192.0.2.10)" and secrets == {"cucm_password": PASSWORD}
    assert values == {
        "cucm.publisher": PUBLISHER, "cucm.api_user": API_USER, "cucm.axl_version": "15.0", "cucm.ca_pem": None,
        "web.admin_groups": [SUPER], "web.admin_users": [], "web.phone_base_url": "http://testserver/pdm",
        "general.default_region": "FR", "phones.language": "fr", "phones.dial_format": "e164",
        "phones.outside_prefix": "0", "phones.check_subscriptions": True,
    }
    assert not fresh.store.setup_code_valid() and fresh.restarts == [True]
    text = text_of(done)
    assert "Cisco PDM restarts to apply them" in text and "log in" in text and SUPER in text
    assert f'{setup.SETUP_COOKIE}=""' in done.headers["set-cookie"] and fresh.admin._wizard is None
    assert fresh.client.get("/ui/setup/cucm").headers["location"] == BASE + "/setup"  # the session is over
    assert type_code(fresh).status_code == 401  # the code is used up
    # Started again by systemd: CUCM is set up (database), out of setup mode.
    cfg = cli.effective_config(fresh.path)
    assert cfg.cucm_set and cfg.origins["cucm.publisher"] == "database"
    assert cli.cucm_password_origin(cfg, fresh.store) == "database" and cfg.web.admin_groups == (SUPER,)
    assert fresh.store.setting_info()["cucm.publisher"][1] == "setup (192.0.2.10)"
    assert any("setup finished from 192.0.2.10" in r.getMessage() for r in caplog.records)


def test_finish_without_a_restart_says_how_to_restart(fresh):
    fresh.state.on_restart = None  # nothing can restart Cisco PDM here
    through_phones(fresh)
    done = post(fresh, "/ui/setup/finish")
    assert done.status_code == 200 and "systemctl restart cisco-pdm" in text_of(done)
    assert fresh.store.settings()["cucm.publisher"] == PUBLISHER


def test_finish_saves_nothing_when_the_database_refuses(fresh, monkeypatch):
    through_phones(fresh)

    def refuse(*args, **kwargs):
        raise sqlite3_error()

    monkeypatch.setattr(fresh.store, "set_settings", refuse)
    response = post(fresh, "/ui/setup/finish")
    assert response.status_code == 500 and "nothing was saved" in status_box(response)
    assert fresh.store.setup_code_valid() and fresh.restarts == []  # “Finish” may be tried again


def sqlite3_error():
    import sqlite3

    return sqlite3.OperationalError("database is locked")


def test_finish_checks_the_whole_configuration_again(fresh):
    through_phones(fresh)
    fresh.store.set_settings({"web.admin_refresh_seconds": 30, "cucm.registration_refresh_seconds": 600,
                              "cucm.registration_max_age_seconds": 700})  # set meanwhile, inconsistent
    response = post(fresh, "/ui/setup/finish")
    assert response.status_code == 400 and "at least twice the registration refresh" in status_box(response)
    assert "cucm.publisher" not in fresh.store.settings() and fresh.store.setup_code_valid()


# ----- recovery: the wizard on a configured service -------------------------------------------------


@pytest.fixture
def configured(tmp_path, monkeypatch, caplog):
    """Cisco PDM, configured (its settings and CUCM's password in the database), whose admins
    cannot log in any more: a setup code opens the wizard, from the current values."""
    path_store = Store(tmp_path / "cisco-pdm.db")
    path_store.set_settings({"web.phone_base_url": "http://svc.example.test/pdm", "phones.language": "en"},
                            by="gbernard", secrets={"cucm_password": PASSWORD})
    path_store.close()
    t = make_service(tmp_path, monkeypatch, caplog, setup_mode=False, cucm=True)
    t.code = t.store.new_setup_code()
    t.secrets.append(t.code)
    yield t
    nothing_leaked(t, caplog)
    t.store.close()


def test_a_code_opens_the_wizard_on_a_configured_service_from_the_current_values(configured):
    t = configured
    assert t.client.get("/ui/n/").headers["location"] == BASE + "/login"  # not setup mode: the pages work
    assert "cisco-pdm setup-code" in text_of(t.client.get("/ui/login"))  # the way back in, said on the login page
    assert type_code(t).status_code == 303
    assert t.client.get("/ui/n/").headers["location"] == BASE + "/login"  # a setup session is no admin session
    page = t.client.get("/ui/setup/cucm")
    assert f'value="{PUBLISHER}"' in page.text and f'value="{API_USER}"' in page.text
    assert "A password is already set in the database for this account and this publisher" in text_of(page)
    kept = post(t, "/ui/setup/cucm", **cucm_form(password=""))  # the stored one, for the same account and host
    assert kept.headers["location"] == BASE + "/setup/admins"
    assert t.cucm.sent()[0] == ("axl", "getCCMVersion", API_USER, PUBLISHER)
    moved = post(t, "/ui/setup/cucm", **cucm_form(password="", **{"cucm-publisher": "cucm-new.example.test"}))
    assert moved.status_code == 400 and under_a_field(moved, "type the password again")
    assert all(r[3] == PUBLISHER for r in t.cucm.requests)  # never sent to the new host
    assert post(t, "/ui/setup/cucm", **cucm_form(password="")).headers["location"] == BASE + "/setup/admins"
    assert post(t, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "", "action": "next"}
                ).headers["location"] == BASE + "/setup/phones"
    phones = t.client.get("/ui/setup/phones")
    assert 'value="http://svc.example.test/pdm"' in phones.text  # the current values
    assert re.search(r'<option value="en" selected>', phones.text)
    assert post(t, "/ui/setup/phones", **phones_form(**{"web-phone-base-url": "http://svc.example.test/pdm"})
                ).headers["location"] == BASE + "/setup/finish"
    assert "the one already set in the database" in text_of(t.client.get("/ui/setup/finish"))
    before = t.store.secret_info("cucm_password")
    done = post(t, "/ui/setup/finish")
    assert done.status_code == 200 and t.restarts == [True]
    assert t.store.secret_info("cucm_password") == before  # not typed: the stored password is not rewritten
    assert t.store.settings()["phones.language"] == "fr" and t.store.settings()["cucm.publisher"] == PUBLISHER


# ----- the certificate chain, read without trusting it --------------------------------------------


def fingerprint(pem: str) -> str:
    """The SHA-256 of a certificate as CUCM's OS Administration page shows it (AB:CD:...)."""
    digest = hashlib.sha256(der(pem)).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def test_certificates_are_described_as_cucms_page_shows_them():
    # Certificates only, no key: run even without openssl (the self-signed one is the next test's).
    leaf = certs.describe(der(LEAF))
    assert leaf.subject == "CN=cucm-sub.example.test" and leaf.issuer == "O=Example, CN=Example Root CA"
    assert leaf.names == ("cucm-sub.example.test",) and not leaf.ca and not leaf.self_signed
    assert leaf.not_before == "2026-11-23T01:44:09+00:00" and leaf.not_after == "2036-11-20T01:44:09+00:00"
    assert leaf.sha256 == LEAF_SHA256 == fingerprint(LEAF) and not leaf.expired
    broken = certs.describe(b"\x30\x03\x02\x01\x01")
    assert not broken.readable and broken.subject == "?" and len(broken.sha256) == 95
    pem = certs.chain_pem([leaf, certs.describe(der(CA))])
    # Only the certificate the admin compared (CUCM's own, the first) is trusted: another one a
    # server sends is not checked to sign it, and could be someone else's.
    assert pem.count("-----BEGIN CERTIFICATE-----") == 1 and pem == leaf.pem.strip() + "\n"
    ssl.create_default_context(cadata=pem)  # loads as the CA certificate of CUCM's settings


def test_a_self_signed_certificate_is_described_as_cucms_page_shows_it(self_signed):
    pem, _folder = self_signed
    own = certs.describe(der(pem))
    assert own.self_signed and own.ca and own.sha256 == fingerprint(pem)
    assert own.subject == "C=FR, O=Example, OU=Telephonie, CN=cucm-pub.example.test"
    assert own.names == ("cucm-pub.example.test", "cucm-pub")


def test_the_chain_is_read_from_a_tls_server_without_trusting_it(self_signed):
    """A local TLS server (127.0.0.1) with a self-signed certificate: Cisco PDM reads it, untrusted."""
    pem, folder = self_signed
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "cert.pem", folder / "key.pem")

    async def go():
        async def serve(reader, writer):
            try:
                await reader.read(100)
            except (ConnectionError, ssl.SSLError):
                pass
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
        port = server.sockets[0].getsockname()[1]
        try:
            chain = await certs.presented_chain("127.0.0.1", port, timeout=5)
            with pytest.raises(certs.CertError, match="cannot connect"):
                await certs.presented_chain("127.0.0.1", 1, timeout=5)
        finally:
            server.close()
        return chain

    (cert,) = asyncio.run(go())
    assert cert.sha256 == fingerprint(pem) and cert.self_signed


def test_names_only_typed_on_the_login_page_never_block_the_wizards_test(configured):
    """Second security review: two wrong logins typed as the API account's name
    (nothing sent to CUCM) used to block the recovery wizard's live test for 30 minutes."""
    from ciscopdm.cucm.admins import Admins

    t = configured
    t.state.admins = Admins({})  # recovery: CUCM readable, nobody useful in the admin list
    outsider = TestClient(t.client.app, base_url="https://testserver", follow_redirects=False,
                          headers={"X-Cisco-Pdm-Https": "1", "X-Forwarded-For": "203.0.113.9"})
    for _ in range(3):
        assert outsider.post("/ui/login", data={"username": API_USER, "password": "x"},
                             headers=ORIGIN).status_code in (401, 429)
    assert t.cucm.requests == []  # nothing reached CUCM
    assert type_code(t).status_code == 303
    tested = post(t, "/ui/setup/cucm", **cucm_form())
    assert tested.status_code == 303 and t.cucm.requests  # tested live: not blocked


def test_a_newly_typed_password_is_tested_again_before_finish_can_save_it(fresh):
    """Second security review: a password typed after a good test, with a
    certificate fetch or a form error, could reach “Finish” untested."""
    assert type_code(fresh).status_code == 303
    assert post(fresh, "/ui/setup/cucm", **cucm_form()).status_code == 303  # tested: on to “Administrators”
    assert fresh.admin._wizard.cucm is not None
    # Back on “CUCM”: another password, with a field in error (nothing tested this time).
    post(fresh, "/ui/setup/cucm", **cucm_form(password="another-password", **{"cucm-axl-version": "x"}))
    assert fresh.admin._wizard.cucm is None  # the next steps need a live test with it again
    assert fresh.client.get("/ui/setup/admins").headers.get("location", "").endswith("/setup/cucm")
