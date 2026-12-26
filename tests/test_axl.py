import asyncio
import random
import re
from dataclasses import replace
from xml.etree import ElementTree as ET

import httpx
import pytest

from voicepdm.cucm import soap
from voicepdm.cucm.axl import AxlClient, PhoneEntry, PhoneReadError

SQL_RESPONSE = b"""<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">
 <soapenv:Body>
  <ns:executeSQLQueryResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0">
   <return>
    <row><devicename>SEP00AA00000001</devicename><dnpattern>7115</dnpattern><e164mask>+33199002627</e164mask></row>
    <row><devicename>SEP00AA00000001</devicename><dnpattern>7116</dnpattern><e164mask/></row>
   </return>
  </ns:executeSQLQueryResponse>
 </soapenv:Body>
</soapenv:Envelope>"""

VERSION_RESPONSE = b"""<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>
<ns:getCCMVersionResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0"><return><componentVersion>
<version>15.0.1.13901(2)</version></componentVersion></return></ns:getCCMVersionResponse></soapenv:Body></soapenv:Envelope>"""

FAULT_RESPONSE = b"""<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>
<soapenv:Fault><faultcode>soapenv:Server</faultcode><faultstring>Column (foo) not found</faultstring></soapenv:Fault>
</soapenv:Body></soapenv:Envelope>"""


def client(handler, **kw):
    return AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=0, **kw)


def test_sql_request_and_rows():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["action"] = request.headers["SOAPAction"]
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = request.content.decode()
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            return await axl.sql("SELECT a FROM b WHERE c < 1")

    rows = asyncio.run(go())
    assert seen["url"] == "https://cucm.test:8443/axl/"
    assert seen["action"] == '"CUCM:DB ver=15.0 executeSQLQuery"'
    assert seen["auth"].startswith("Basic ")
    assert "http://www.cisco.com/AXL/API/15.0" in seen["body"]
    assert "<sql>SELECT a FROM b WHERE c &lt; 1</sql>" in seen["body"]  # SQL is XML-escaped
    assert rows == [
        {"devicename": "SEP00AA00000001", "dnpattern": "7115", "e164mask": "+33199002627"},
        {"devicename": "SEP00AA00000001", "dnpattern": "7116", "e164mask": None},
    ]


def test_version():
    async def go():
        async with client(lambda r: httpx.Response(200, content=VERSION_RESPONSE)) as axl:
            return await axl.ccm_version()

    assert asyncio.run(go()) == "15.0.1.13901(2)"


def test_fault_is_reported():
    async def go():
        async with client(lambda r: httpx.Response(500, content=FAULT_RESPONSE)) as axl:
            await axl.sql("SELECT foo FROM device")

    with pytest.raises(soap.CucmError, match="Column \\(foo\\) not found"):
        asyncio.run(go())


@pytest.mark.parametrize("content", [
    pytest.param(b"Bad Gateway", id="not-xml"),
    pytest.param(b'<!DOCTYPE r [<!ENTITY e "x">]><r>&e;</r>', id="entities"),
    pytest.param(b'<?xml version="1.0" encoding="shift_jis"?><r/>', id="multi-byte-encoding"),
    pytest.param(b'<?xml version="1.0" encoding="no-such-encoding"?><r/>', id="unknown-encoding"),
])
def test_an_answer_that_cannot_be_read_as_xml_is_a_cucm_error(content):
    """Never a ValueError (defusedxml's refusals are ValueErrors) or a LookupError: a write's
    caller takes a ValueError for a refusal before anything was sent."""
    async def go():
        async with client(lambda r: httpx.Response(200, content=content)) as axl:
            await axl.update_phone_services(PHONE, [ENTRY])

    with pytest.raises(soap.CucmError, match="^HTTP 200: the response is not XML$"):
        asyncio.run(go())


def test_bad_credentials():
    async def go():
        async with client(lambda r: httpx.Response(401, text="Unauthorized")) as axl:
            await axl.sql("SELECT 1 FROM device")

    with pytest.raises(soap.CucmAuthError):
        asyncio.run(go())


def test_throttling_is_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503)
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            return await axl.sql("SELECT 1 FROM device")

    assert len(asyncio.run(go())) == 2
    assert len(calls) == 3


def sql_rows(n, start=0):
    rows = "".join(f"<row><devicename>SEP{i:012d}</devicename></row>" for i in range(start, start + n))
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        '<ns:executeSQLQueryResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0">'
        f"<return>{rows}</return></ns:executeSQLQueryResponse></soapenv:Body></soapenv:Envelope>"
    ).encode()


def fault(message):
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        f"<soapenv:Fault><faultcode>soapenv:Server</faultcode><faultstring>{message}</faultstring>"
        "</soapenv:Fault></soapenv:Body></soapenv:Envelope>"
    ).encode()


def test_sql_all_pages_until_a_short_page():
    import re

    queries = []

    def handler(request):
        sql = re.search(r"<sql>(.*)</sql>", request.content.decode()).group(1)
        queries.append(sql)
        skip, first = map(int, re.search(r"SKIP (\d+) FIRST (\d+)", sql).groups())
        total = 5
        return httpx.Response(200, content=sql_rows(max(0, min(first, total - skip)), skip))

    async def go():
        async with client(handler) as axl:
            return await axl.sql_all("SELECT {paging} d.name AS devicename FROM device d ORDER BY d.name", page_size=2)

    rows = asyncio.run(go())
    assert [r["devicename"] for r in rows] == [f"SEP{i:012d}" for i in range(5)]
    assert [q.split(" d.name")[0] for q in queries] == [
        "SELECT SKIP 0 FIRST 2",
        "SELECT SKIP 2 FIRST 2",
        "SELECT SKIP 4 FIRST 2",
    ]


def _changing_table(table, change):
    """A CUCM whose rows (`table`, mapid values) change after the requests `change` names (index -> fn)."""
    import re

    asked = []

    def handler(request):
        sql = re.search(r"<sql>(.*)</sql>", request.content.decode()).group(1)
        skip, first = map(int, re.search(r"SKIP (\d+) FIRST (\d+)", sql).groups())
        asked.append(skip)
        page = table[skip:skip + first]
        change(len(asked), table)
        rows = "".join(f"<row><mapid>{m}</mapid></row>" for m in page)
        return httpx.Response(200, content=(
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
            '<ns:executeSQLQueryResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0">'
            f"<return>{rows}</return></ns:executeSQLQueryResponse></soapenv:Body></soapenv:Envelope>").encode())

    return handler, asked


def _read(handler, **kw):
    async def go():
        async with client(handler) as axl:
            return await axl.sql_all("SELECT {paging} m.pkid AS mapid FROM m ORDER BY m.pkid", page_size=2, **kw)

    return [r["mapid"] for r in asyncio.run(go())]


def test_sql_all_with_a_key_reads_again_when_rows_change_between_pages():
    """Pages are separate requests: a row removed before the next page's start shifts it, and a row
    still there (m2) would be skipped. With a key, pages overlap by one row and must follow each other."""
    def remove_m0_after_the_first_page(n, table):
        if n == 1:
            table.remove("m0")

    handler, asked = _changing_table([f"m{i}" for i in range(5)], remove_m0_after_the_first_page)
    assert _read(handler) == ["m0", "m1", "m3", "m4"]  # without a key: m2 lost
    handler, asked = _changing_table([f"m{i}" for i in range(5)], remove_m0_after_the_first_page)
    assert _read(handler, key="mapid") == ["m1", "m2", "m3", "m4"]
    assert asked == [0, 1, 0, 1, 2, 3]  # the second page did not follow: read again, pages overlapping


def test_sql_all_with_a_key_gives_up_when_the_rows_keep_changing():
    def remove_one_each_time(n, table):
        table.pop(0)

    handler, asked = _changing_table([f"m{i:02d}" for i in range(40)], remove_one_each_time)
    with pytest.raises(soap.CucmError, match="kept changing"):
        _read(handler, key="mapid")
    assert len(asked) == 2 * 3  # three reads, each stopped at its second page


def test_sql_all_shrinks_pages_when_axl_says_too_large():
    import re

    sizes = []

    def handler(request):
        first = int(re.search(r"FIRST (\d+)", request.content.decode()).group(1))
        sizes.append(first)
        if first > 300:
            return httpx.Response(
                500,
                content=fault("Query request too large. Total rows matched: 2816 rows. Suggestive Row Fetch: less than 300 rows"),
            )
        return httpx.Response(200, content=sql_rows(10))

    async def go():
        async with client(handler) as axl:
            return await axl.sql_all("SELECT {paging} x FROM device ORDER BY x", page_size=2000)

    assert len(asyncio.run(go())) == 10
    assert sizes == [2000, 300]


def test_axl_memory_fault_is_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(500, content=fault("Maximum AXL Memory Allocation Consumed. Please retry once requests in progress have completed"))
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            return await axl.sql("SELECT 1 FROM device")

    assert len(asyncio.run(go())) == 2 and len(calls) == 2


def test_expired_session_drops_cookies_and_retries():
    calls = []

    def handler(request):
        calls.append(request.headers.get("Cookie"))
        if len(calls) == 1:
            return httpx.Response(200, content=SQL_RESPONSE, headers={"Set-Cookie": "JSESSIONIDSSO=abc; Path=/"})
        if len(calls) == 2:
            return httpx.Response(404)
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            await axl.sql("SELECT 1 FROM device")
            await axl.sql("SELECT 1 FROM device")

    asyncio.run(go())
    assert calls[1] == "JSESSIONIDSSO=abc"  # cookie reused
    assert calls[2] is None  # cookie dropped after the 404


# One-attempt writes, and reads that never sleep (step 9).

U1 = "0a1b2c3d-4e5f-4a6b-8c7d-0123456789ab"

WRITE_RESPONSE = (
    '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
    '<ns:addIpPhoneServicesResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0">'
    f"<return>{{{U1.upper()}}}</return></ns:addIpPhoneServicesResponse></soapenv:Body></soapenv:Envelope>"
).encode()

WRITES = {
    "add": lambda axl, **kw: axl.add_phone_service(
        name="Test", ascii_name="Test", description="Test service", url="http://pdm.test/x", enterprise=False, **kw
    ),
    "update": lambda axl, **kw: axl.update_phone_service(U1, {"serviceUrl": "http://pdm.test/y"}, **kw),
    "remove": lambda axl, **kw: axl.remove_phone_service(U1, **kw),
}

RATE_FAULT = "Maximum AXL Memory Allocation Consumed. Please retry once requests in progress have completed"


def _timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


def _connect_error(request):
    raise httpx.ConnectError("connection refused", request=request)


FAILURES = [
    pytest.param(lambda request: httpx.Response(404), soap.CucmSessionExpired, id="404"),
    pytest.param(lambda request: httpx.Response(503), soap.CucmRateLimited, id="503"),
    pytest.param(lambda request: httpx.Response(500, content=fault(RATE_FAULT)), soap.CucmRateLimited, id="rate-fault"),
    pytest.param(lambda request: httpx.Response(500, content=fault("Item not valid")), soap.CucmFault, id="soap-fault"),
    pytest.param(_timeout, httpx.ReadTimeout, id="time-out"),
    pytest.param(_connect_error, httpx.ConnectError, id="httpx-error"),
    pytest.param(lambda request: httpx.Response(502, text="Bad Gateway"), soap.CucmError, id="not-xml"),
    pytest.param(lambda request: httpx.Response(401), soap.CucmAuthError, id="401"),
    pytest.param(lambda request: httpx.Response(403), soap.CucmForbidden, id="403"),
]


@pytest.fixture
def slept(monkeypatch):
    """The back-off sleeps _call asked for (none is really slept)."""
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return delays


@pytest.mark.parametrize("failure, error", FAILURES)
@pytest.mark.parametrize("write", sorted(WRITES))
def test_one_attempt_write_is_never_resent(write, failure, error, slept):
    """resend=False: whatever happens once the request went out, it may have been done, so nothing
    is sent again and nothing is slept while the AXL lock is held."""
    calls = []

    def handler(request):
        calls.append(request.headers["SOAPAction"])
        return failure(request) if len(calls) == 1 else httpx.Response(200, content=WRITE_RESPONSE)

    async def go():
        async with client(handler) as axl:
            await WRITES[write](axl, resend=False)

    with pytest.raises(error):
        asyncio.run(go())
    assert len(calls) == 1
    assert slept == []


@pytest.mark.parametrize("write", sorted(WRITES))
def test_one_attempt_write_sends_once_when_it_succeeds(write):
    calls = []

    def handler(request):
        calls.append(request.headers["SOAPAction"])
        return httpx.Response(200, content=WRITE_RESPONSE)

    async def go():
        async with client(handler) as axl:
            return await WRITES[write](axl, resend=False)

    result = asyncio.run(go())
    assert result == (U1 if write == "add" else None)
    operation = {"add": "addIpPhoneServices", "update": "updateIpPhoneServices", "remove": "removeIpPhoneServices"}
    assert calls == [f'"CUCM:DB ver=15.0 {operation[write]}"']


def test_one_attempt_404_drops_the_cookie():
    """The 404 is raised, but the expired session is not kept: the next request logs in again."""
    cookies = []

    def handler(request):
        cookies.append(request.headers.get("Cookie"))
        if len(cookies) == 1:
            return httpx.Response(200, content=SQL_RESPONSE, headers={"Set-Cookie": "JSESSIONIDSSO=abc; Path=/"})
        if len(cookies) == 2:
            return httpx.Response(404)
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmSessionExpired):
                await axl.remove_phone_service(U1, resend=False)
            await axl.sql("SELECT 1 FROM device")  # the AXL lock was let go

    asyncio.run(go())
    assert cookies == [None, "JSESSIONIDSSO=abc", None]


@pytest.mark.parametrize("write", sorted(WRITES))
def test_writes_resend_by_default(write, slept):
    """The admin site's Publish, Update and Remove keep their behaviour: a 404 and a throttle are resent."""
    responses = [httpx.Response(404), httpx.Response(503)]
    calls = []

    def handler(request):
        calls.append(1)
        return responses.pop(0) if responses else httpx.Response(200, content=WRITE_RESPONSE)

    async def go():
        async with AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=5) as axl:
            return await WRITES[write](axl)

    assert asyncio.run(go()) == (U1 if write == "add" else None)
    assert len(calls) == 3
    assert slept == [10]  # one back-off, after the 503 only (the 2nd attempt: twice retry_delay)


def test_read_that_keeps_getting_404_gives_up_without_sleeping(slept):
    """Three 404s: each resend logs in again at once, then the read gives up and lets the lock go."""
    cookies = []

    def handler(request):
        cookies.append(request.headers.get("Cookie"))
        if len(cookies) == 1:
            return httpx.Response(200, content=SQL_RESPONSE, headers={"Set-Cookie": "JSESSIONIDSSO=abc; Path=/"})
        if len(cookies) <= 4:
            return httpx.Response(404)
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmError, match="keeps answering HTTP 404"):
                await axl.sql("SELECT 1 FROM device")
            await axl.sql("SELECT 1 FROM device")

    asyncio.run(go())
    assert cookies == [None, "JSESSIONIDSSO=abc", None, None, None]
    assert slept == []


def test_read_without_sleep_resends_a_404_at_once_with_a_new_session(slept):
    cookies = []

    def handler(request):
        cookies.append(request.headers.get("Cookie"))
        if len(cookies) == 1:
            return httpx.Response(200, content=SQL_RESPONSE, headers={"Set-Cookie": "JSESSIONIDSSO=abc; Path=/"})
        if len(cookies) == 2:
            return httpx.Response(404)
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            await axl.sql("SELECT 1 FROM device")
            return await axl._call("executeSQLQuery", "<sql>SELECT 1 FROM device</sql>", sleep=False)

    assert soap.find(asyncio.run(go()), "return") is not None
    assert cookies == [None, "JSESSIONIDSSO=abc", None]
    assert slept == []


@pytest.mark.parametrize("throttle", [
    pytest.param(lambda: httpx.Response(503), id="503"),
    pytest.param(lambda: httpx.Response(500, content=fault(RATE_FAULT)), id="rate-fault"),
])
def test_read_without_sleep_raises_a_throttle_at_once(throttle, slept):
    """A read made under the line services' write lock does not sleep 5-15 s with the locks held."""
    calls = []

    def handler(request):
        calls.append(1)
        return throttle() if len(calls) == 1 else httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            await axl._call("executeSQLQuery", "<sql>SELECT 1 FROM device</sql>", sleep=False)

    with pytest.raises(soap.CucmRateLimited):
        asyncio.run(go())
    assert len(calls) == 1
    assert slept == []


def test_read_without_sleep_raises_a_throttle_after_a_404_at_once(slept):
    """The 404 is resent with a new session; the throttle that answers it is raised, not slept off."""
    responses = [httpx.Response(404), httpx.Response(503)]
    calls = []

    def handler(request):
        calls.append(1)
        return responses.pop(0) if responses else httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=5) as axl:
            await axl._call("executeSQLQuery", "<sql>SELECT 1 FROM device</sql>", sleep=False)

    with pytest.raises(soap.CucmRateLimited):
        asyncio.run(go())
    assert len(calls) == 2
    assert slept == []


def test_sql_without_sleep_raises_a_throttle_at_once_and_resends_a_404(slept):
    """sql(sleep=False): the SQL reads the line services make under their write lock."""
    responses = [httpx.Response(404), httpx.Response(200, content=SQL_RESPONSE), httpx.Response(503)]
    calls = []

    def handler(request):
        calls.append(1)
        return responses.pop(0) if responses else httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=5) as axl:
            rows = await axl.sql("SELECT 1 FROM device", sleep=False)
            with pytest.raises(soap.CucmRateLimited):
                await axl.sql("SELECT 1 FROM device", sleep=False)
            return rows

    assert len(asyncio.run(go())) == 2
    assert len(calls) == 3 and slept == []


@pytest.mark.parametrize("throttles, rows", [(2, 2), (3, None)])
def test_reads_still_back_off_and_resend(throttles, rows, slept):
    """The default read is unchanged: 3 attempts, sleeping retry_delay then twice that between them,
    then the throttle is raised."""
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) <= throttles:
            return httpx.Response(503) if len(calls) % 2 else httpx.Response(500, content=fault(RATE_FAULT))
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=5) as axl:
            return await axl.sql("SELECT 1 FROM device")

    if rows is None:
        with pytest.raises(soap.CucmRateLimited):
            asyncio.run(go())
    else:
        assert len(asyncio.run(go())) == rows
    assert len(calls) == 3
    assert slept == [5, 10]


# A phone's services: getPhone and updatePhone (step 9).

PHONE = "SEP700000000001"
ANNUAIRES = "b0000000-0000-4000-8000-000000000001"
TEST_COMMUN = "f0000000-0000-4000-8000-000000000002"
LINE = "803576ce-4b1d-4e2f-9a3b-5c6d7e8f9a0b"
MENU_URL = "http://pdm.test/pdm/phone/menu?name=#DEVICENAME#"
SHARED_URL = "http://pdm.test/pdm/phone/dir?d=h3n8p5v2wx7c&name=#DEVICENAME#"
LINE_URL = "http://pdm.test/pdm/phone/dir?d=33199001899&name=#DEVICENAME#"

ENTRY = PhoneEntry(ANNUAIRES, "Annuaires", "Annuaires", MENU_URL, 0)


def answer(operation, inner):
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        f'<ns:{operation}Response xmlns:ns="http://www.cisco.com/AXL/API/15.0">{inner}</ns:{operation}Response>'
        "</soapenv:Body></soapenv:Envelope>"
    ).encode()


UPDATED = answer("updatePhone", "<return>{0D3F0000-1111-2222-3333-444455556666}</return>")


def phone_answer(services):
    """A getPhone answer; `services` is the XML inside <services>."""
    return answer("getPhone", f'<return><phone uuid="{{0D3F0000-1111-2222-3333-444455556666}}"><name>{PHONE}</name>'
                              f"<services>{services}</services></phone></return>")


def service_xml(uuid="{B0000000-0000-4000-8000-000000000001}", service="Annuaires", name="Annuaires",
                url=MENU_URL, button="0", label="", ascii=""):
    """A <service> as getPhone gives it: the read-only extras included, empty fields as <x/>."""
    def el(tag, text):
        return f"<{tag}>{text}</{tag}>" if text else f"<{tag}/>"

    attribute = "" if uuid is None else f' uuid="{uuid}"'
    return (f"<service><telecasterServiceName{attribute}>{service}</telecasterServiceName>"
            f"{el('name', name)}{el('url', url.replace('&', '&amp;'))}{el('urlButtonIndex', button)}"
            f"{el('urlLabel', label)}{el('serviceNameAscii', ascii)}"
            '<phoneService uuid="{B0000000-0000-4000-8000-000000000001}">Annuaires</phoneService>'
            "<phoneServiceCategory>XML Service</phoneServiceCategory><vendor/><version/><priority>50</priority>"
            "</service>")


def recording(responses=()):
    """An AxlClient on MockTransport that records each (SOAPAction, body), as test_publish.recording_client
    does. It answers with `responses` in turn (a Response, or a function of the request), then as
    updatePhone does."""
    seen = []
    waiting = list(responses)

    def handler(request):
        seen.append((request.headers["SOAPAction"], request.content.decode()))
        if waiting:
            response = waiting.pop(0)
            return response(request) if callable(response) else response
        return httpx.Response(200, content=UPDATED)

    return AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=5), seen


def inner_of(body):
    """What a request sends inside <soapenv:Body>."""
    return body.split("<soapenv:Body>")[1].split("</soapenv:Body>")[0]


def read(responses, **kw):
    axl, seen = recording(responses)

    async def go():
        async with axl:
            return await axl.get_phone_services(PHONE, **kw)

    return asyncio.run(go()), seen


def test_get_phone_services_asks_for_the_services_only_and_drops_the_extras():
    services = (service_xml()
                + service_xml("{F0000000-0000-4000-8000-000000000002}", "Test commun", "Test commun", SHARED_URL,
                              ascii="Test commun"))
    entries, seen = read([httpx.Response(200, content=phone_answer(services))])
    action, body = seen[0]
    assert action == '"CUCM:DB ver=15.0 getPhone"'
    assert inner_of(body) == (
        f"<ns:getPhone><name>{PHONE}</name><returnedTags><services><service><telecasterServiceName/><name/><url/>"
        "<urlButtonIndex/><urlLabel/><serviceNameAscii/></service></services></returnedTags></ns:getPhone>"
    )
    assert entries == (
        PhoneEntry(ANNUAIRES, "Annuaires", "Annuaires", MENU_URL, 0, "", ""),
        PhoneEntry(TEST_COMMUN, "Test commun", "Test commun", SHARED_URL, 0, "", "Test commun"),
    )


def test_get_phone_services_reads_only_return_phone_services_service():
    """A `service` element anywhere else in the answer is not an entry of the phone's list."""
    decoy = service_xml("{F0000000-0000-4000-8000-000000000002}", "Decoy", "Decoy", SHARED_URL)
    content = answer("getPhone", (
        f"<return><phone><name>{PHONE}</name><lines><line><service>{decoy}</service></line></lines>"
        f"<services>{service_xml()}</services><vendorConfig><services>{decoy}</services></vendorConfig></phone>"
        f"{decoy}</return>{decoy}"
    ))
    entries, _ = read([httpx.Response(200, content=content)])
    assert entries == (ENTRY,)


def test_get_phone_services_never_raises_over_an_entry():
    """What the line services must hold a phone for comes back as a value: no uuid (None), a
    button that is not a whole number (None), a Service URL button, a label, empty texts."""
    services = "".join([
        service_xml(uuid=None),
        service_xml(uuid="{NOT-A-UUID}"),
        "<service><name>Bare</name><url>http://x.test/</url></service>",
        service_xml(button="abc"),
        service_xml(button="-1"),
        service_xml(button="²"),
        service_xml(button="1234567890"),
        service_xml(button="3", label="Dir"),
        service_xml(name="", url=""),
    ])
    entries, _ = read([httpx.Response(200, content=phone_answer(services))])
    assert [(e.uuid, e.button) for e in entries] == [
        (None, 0), (None, 0), (None, None), (ANNUAIRES, None), (ANNUAIRES, None), (ANNUAIRES, None),
        (ANNUAIRES, None), (ANNUAIRES, 3), (ANNUAIRES, 0),
    ]
    assert entries[2] == PhoneEntry(None, "", "Bare", "http://x.test/", None, "", "")
    assert entries[7].label == "Dir"
    assert (entries[8].name, entries[8].url) == ("", "")


def test_get_phone_services_keeps_each_text_exactly_as_cucm_gives_it():
    """A copy named "  Météo " (leading spaces sort it first) goes back as it was: stripped, it
    would change on the phone, and no check after the write could see it. Only the uuid and the
    button are read without their edge whitespace."""
    services = (service_xml(uuid=" {B0000000-0000-4000-8000-000000000001} ", service=" Annuaires", name="  Météo ",
                            url=MENU_URL + " ", button=" 0 ", ascii="Meteo ")
                + service_xml(label=" ", ascii=" "))
    entries, _ = read([httpx.Response(200, content=phone_answer(services))])
    assert entries == (
        PhoneEntry(ANNUAIRES, " Annuaires", "  Météo ", MENU_URL + " ", 0, "", "Meteo "),
        PhoneEntry(ANNUAIRES, "Annuaires", "Annuaires", MENU_URL, 0, " ", " "),
    )


@pytest.mark.parametrize("inner", [
    pytest.param(f"<return><phone><name>{PHONE}</name></phone></return>", id="no-services"),
    pytest.param(f"<return><phone><name>{PHONE}</name><lines/></phone><services>{service_xml()}</services></return>",
                 id="services-outside-the-phone"),
    pytest.param(f"<return><phone><services>{service_xml()}</services><services/></phone></return>",
                 id="two-services"),
    pytest.param(f"<return><phone><services>{service_xml()}</services></phone><phone><services/></phone></return>",
                 id="two-phones"),
    pytest.param(f"<return><phone><services>{service_xml()}</services></phone></return><return/>",
                 id="two-returns"),
    pytest.param("<return></return>", id="no-phone"),
    pytest.param("", id="no-return"),
])
def test_a_missing_services_element_is_a_read_error(inner):
    """Taken for an empty list, it would be written back as the phone's whole list."""
    with pytest.raises(PhoneReadError):
        read([httpx.Response(200, content=answer("getPhone", inner))])
    assert issubclass(PhoneReadError, soap.CucmError)  # the callers' read failures


TWO_RESPONSES = (
    '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
    + 2 * ('<ns:getPhoneResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0">'
           f"<return><phone><services>{service_xml()}</services></phone></return></ns:getPhoneResponse>")
    + "</soapenv:Body></soapenv:Envelope>"
).encode()


@pytest.mark.parametrize("content", [
    pytest.param(answer("getLine", f"<return><phone><services>{service_xml()}</services></phone></return>"),
                 id="another-response"),
    pytest.param(TWO_RESPONSES, id="two-responses"),
])
def test_a_missing_get_phone_response_is_a_read_error(content):
    with pytest.raises(PhoneReadError):
        read([httpx.Response(200, content=content)])


@pytest.mark.parametrize("services", ["", " \n "])
def test_an_empty_services_element_is_an_empty_list(services):
    entries, _ = read([httpx.Response(200, content=phone_answer(services))])
    assert entries == ()


def test_get_phone_services_is_a_resending_read(slept):
    ok = httpx.Response(200, content=phone_answer(service_xml()))
    entries, seen = read([httpx.Response(503), ok])
    assert entries == (ENTRY,) and len(seen) == 2 and slept == [5]


def test_get_phone_services_without_sleep_raises_a_throttle_at_once(slept):
    with pytest.raises(soap.CucmRateLimited):
        read([httpx.Response(503), httpx.Response(200, content=phone_answer(service_xml()))], sleep=False)
    assert slept == []


def test_get_phone_services_without_sleep_resends_a_404_at_once(slept):
    entries, seen = read([httpx.Response(404), httpx.Response(200, content=phone_answer(service_xml()))], sleep=False)
    assert entries == (ENTRY,) and len(seen) == 2 and slept == []


def _update(device, entries, responses=()):
    """update_phone_services on a recording client: (the exception raised or None, what was sent)."""
    axl, seen = recording(responses)

    async def go():
        async with axl:
            await axl.update_phone_services(device, entries)

    try:
        asyncio.run(go())
    except Exception as exc:  # noqa: BLE001 - returned for the test to check
        return exc, seen
    return None, seen


def test_update_phone_services_sends_the_kit_body_once():
    """The form CUCM accepted, as measured: telecasterServiceName uuid="{UPPER}", name, url, urlButtonIndex, then
    serviceNameAscii only when not empty; no urlLabel, no read-only field, nothing else."""
    entries = [
        ENTRY,
        PhoneEntry(TEST_COMMUN, "Test commun", "Test commun", SHARED_URL, 0, "", "Test commun"),
        PhoneEntry(LINE, "+33199001899", 'Bureau & "Cie" <1>', LINE_URL, 0, "", "Bureau & 'Cie'"),
    ]
    error, seen = _update(PHONE, entries)
    assert error is None and len(seen) == 1
    action, body = seen[0]
    assert action == '"CUCM:DB ver=15.0 updatePhone"'
    assert inner_of(body) == (
        f"<ns:updatePhone><name>{PHONE}</name><services>"
        '<service><telecasterServiceName uuid="{B0000000-0000-4000-8000-000000000001}">Annuaires'
        "</telecasterServiceName><name>Annuaires</name>"
        "<url>http://pdm.test/pdm/phone/menu?name=#DEVICENAME#</url><urlButtonIndex>0</urlButtonIndex></service>"
        '<service><telecasterServiceName uuid="{F0000000-0000-4000-8000-000000000002}">Test commun'
        "</telecasterServiceName><name>Test commun</name>"
        "<url>http://pdm.test/pdm/phone/dir?d=h3n8p5v2wx7c&amp;name=#DEVICENAME#</url>"
        "<urlButtonIndex>0</urlButtonIndex><serviceNameAscii>Test commun</serviceNameAscii></service>"
        '<service><telecasterServiceName uuid="{803576CE-4B1D-4E2F-9A3B-5C6D7E8F9A0B}">+33199001899'
        '</telecasterServiceName><name>Bureau &amp; "Cie" &lt;1&gt;</name>'
        "<url>http://pdm.test/pdm/phone/dir?d=33199001899&amp;name=#DEVICENAME#</url>"
        "<urlButtonIndex>0</urlButtonIndex><serviceNameAscii>Bureau &amp; 'Cie'</serviceNameAscii></service>"
        "</services></ns:updatePhone>"
    )


@pytest.mark.parametrize("failure, error", FAILURES)
def test_update_phone_services_is_always_one_attempt(failure, error, slept):
    """Each updatePhone restarts the phone: whatever happens once it went out, it is never sent again."""
    raised, seen = _update(PHONE, [ENTRY], [failure, httpx.Response(200, content=UPDATED)])
    assert isinstance(raised, error)
    assert len(seen) == 1
    assert slept == []


COPY = "Copy of Ms Example"  # a copy name: never in a refusal's message

REFUSED = [
    pytest.param(PHONE, [], "an empty list", id="empty-list"),
    pytest.param("", [ENTRY], "no device name", id="no-device"),
    pytest.param(PHONE, [replace(ENTRY, uuid=None)], "entry 1 has no service uuid", id="no-uuid"),
    pytest.param(PHONE, [replace(ENTRY, uuid="")], "entry 1 has no service uuid", id="empty-uuid"),
    pytest.param(PHONE, [replace(ENTRY, uuid="b0000000")], "not a pkid", id="uuid-not-a-pkid"),
    pytest.param(PHONE, [replace(ENTRY, service_name="")], "empty service name", id="empty-service-name"),
    pytest.param(PHONE, [replace(ENTRY, name="")], "empty name", id="empty-name"),
    pytest.param(PHONE, [replace(ENTRY, name=" \t ")], "empty name", id="blank-name"),
    pytest.param(PHONE, [replace(ENTRY, url="")], "empty URL", id="empty-url"),
    pytest.param(PHONE, [replace(ENTRY, button=1)], "Service URL button", id="button-above-0"),
    pytest.param(PHONE, [replace(ENTRY, button=None)], "Service URL button", id="unknown-button"),
    pytest.param(PHONE, [replace(ENTRY, label="Directory")], "Service URL button", id="url-label"),
    pytest.param(PHONE, [replace(ENTRY, ascii=" ")], "blank ASCII name", id="blank-ascii"),
    pytest.param(PHONE, [ENTRY, replace(ENTRY, name=COPY + ' xsi:nil="true"')], "xsi:nil", id="xsi-nil"),
    pytest.param(PHONE, [replace(ENTRY, name=COPY), replace(ENTRY, uuid=TEST_COMMUN, name=COPY, url="")],
                 "entry 2 has an empty URL", id="second-entry"),
]


@pytest.mark.parametrize("device, entries, why", REFUSED)
def test_update_phone_services_refuses_before_any_post(device, entries, why):
    raised, seen = _update(device, entries)
    assert isinstance(raised, ValueError) and why in str(raised)
    assert seen == []
    assert "nothing sent" in str(raised) and COPY not in str(raised)


@pytest.mark.parametrize("built", [
    "<service><name/></service>",
    "<service><name></name></service>",
    "<service><name> \n </name></service>",
    '<service><telecasterServiceName uuid="{B0000000-0000-4000-8000-000000000001}"></telecasterServiceName>'
    "</service>",
    '<service><urlLabel xsi:nil="true">x</urlLabel></service>',
])
def test_the_check_over_the_whole_body_refuses_what_the_entry_checks_let_through(built, monkeypatch):
    """That check is the last one before CUCM: an entry builder that slips still sends nothing
    with an empty element or xsi:nil in it."""
    monkeypatch.setattr("voicepdm.cucm.axl._service_xml", lambda device, place, entry: built)
    raised, seen = _update(PHONE, [ENTRY])
    assert isinstance(raised, ValueError) and "an empty element or xsi:nil" in str(raised)
    assert seen == []


class FakePhone:
    """getPhone and updatePhone on one phone's list, kept as the XML CUCM was last sent."""

    def __init__(self, services):
        self.services = services
        self.bodies = []

    def handler(self, request):
        body = request.content.decode()
        if "updatePhone" in request.headers["SOAPAction"]:
            self.bodies.append(body)
            self.services = re.search(r"<services>(.*)</services>", body, re.S).group(1)
            return httpx.Response(200, content=UPDATED)
        return httpx.Response(200, content=phone_answer(self.services))


def test_a_round_trip_sends_every_entry_back_value_for_value():
    """Foreign services, additional directories, accents and ASCII names come back as they were read."""
    phone = FakePhone("".join([
        service_xml(),
        service_xml("{F0000000-0000-4000-8000-000000000002}", "Test commun", "Vérif abonnement", SHARED_URL,
                    ascii="Bis abonnement"),
        service_xml("{1A2B3C4D-0000-4000-8000-00000000000A}", "Intercom Calls", "Intercom &amp; Co",
                    "http://cucm.test/intercom?a=1&b=2"),
    ]))

    async def go():
        async with AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(phone.handler)) as axl:
            before = await axl.get_phone_services(PHONE)
            await axl.update_phone_services(PHONE, before)
            return before, await axl.get_phone_services(PHONE)

    before, after = asyncio.run(go())
    assert after == before and len(before) == 3 and len(phone.bodies) == 1
    assert before[1] == PhoneEntry(TEST_COMMUN, "Test commun", "Vérif abonnement", SHARED_URL, 0, "", "Bis abonnement")
    assert before[2].name == "Intercom & Co" and before[2].url == "http://cucm.test/intercom?a=1&b=2"
    sent = inner_of(phone.bodies[0])
    for tag in ("urlLabel", "phoneService", "phoneServiceCategory", "vendor", "version", "priority"):
        assert f"<{tag}" not in sent  # read (getPhone gave them all), never sent back
    assert sent.count("<serviceNameAscii>") == 1  # only Test commun has one


def _acceptable(entry):
    """The builder's rules, written apart: what update_phone_services must send, and only that."""
    uuid = (entry.uuid or "").strip().strip("{}").lower()
    texts = (entry.service_name, entry.name, entry.url, entry.ascii)
    return bool(
        re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", uuid)
        and all(t.strip() for t in texts[:3])
        and entry.button == 0 and entry.label == ""
        and (entry.ascii == "" or entry.ascii.strip())
        and not any("xsi:nil" in t for t in texts)
    )


def test_seeded_random_lists_never_send_an_empty_element_or_xsi_nil():
    """Over many entry lists, good and bad values mixed: a list is either refused with nothing sent,
    or sent as one POST whose body has no empty element and no xsi:nil, and that reads back as sent."""
    chance = random.Random(29)
    blank = ["", " ", " \t ", "xsi:nil", 'a xsi:nil="true"']
    pools = {
        "uuid": ([ANNUAIRES, TEST_COMMUN, LINE, LINE.upper(), "{" + TEST_COMMUN.upper() + "}"],
                 [None, "", "803576ce", "{}", "not-a-uuid"]),
        "service_name": (["Annuaires", "+33199001899", "Intercom Calls", "Bureau & Cie", " padded "], blank),
        "name": (["Annuaires", 'Le "bon" <répertoire>', "Vérif abonnement", "x" * 32, "a&b", " padded "], blank),
        "url": ([MENU_URL, SHARED_URL, LINE_URL + "&t=1", "http://vm.test/vvm?a=1&b=<2>"], blank),
        "button": ([0], [1, 2, 6, None]),
        "label": ([""], ["Directory", " ", "xsi:nil"]),
        "ascii": (["", "", "Test commun", "Bureau & Cie", " padded "], [" ", "\t", "xsi:nil"]),
    }

    def pick(field):
        good, bad = pools[field]
        return chance.choice(good if chance.random() < 0.93 else bad)

    phone = FakePhone(service_xml())
    counts = {"sent": 0, "refused": 0}

    async def go():
        async with AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(phone.handler)) as axl:
            for _ in range(800):
                entries = [PhoneEntry(**{f: pick(f) for f in pools}) for _ in range(chance.randint(0, 4))]
                expected = bool(entries) and all(_acceptable(e) for e in entries)
                posts = len(phone.bodies)
                try:
                    await axl.update_phone_services(PHONE, entries)
                except ValueError:
                    assert not expected, entries
                    assert len(phone.bodies) == posts  # nothing sent
                    counts["refused"] += 1
                    continue
                assert expected, entries
                assert len(phone.bodies) == posts + 1
                body = phone.bodies[-1]
                assert "xsi:nil" not in body
                tree = ET.fromstring(body.encode()).find(f"{{{soap.SOAP_ENV}}}Body")
                for el in tree.iter():
                    assert len(el) or (el.text or "").strip(), f"empty <{el.tag}> in {body}"
                    assert not any("nil" in name for name in el.attrib)
                for service, entry in zip(tree.iter("service"), entries, strict=True):
                    tags = ["telecasterServiceName", "name", "url", "urlButtonIndex"]
                    assert [c.tag for c in service] == tags + (["serviceNameAscii"] if entry.ascii else [])
                back = await axl.get_phone_services(PHONE)  # value for value, edge spaces included
                assert back == tuple(
                    PhoneEntry((e.uuid or "").strip("{}").lower(), e.service_name, e.name, e.url, 0, "", e.ascii)
                    for e in entries
                )
                counts["sent"] += 1

    asyncio.run(go())
    assert counts["sent"] > 100 and counts["refused"] > 100  # both sides were exercised
