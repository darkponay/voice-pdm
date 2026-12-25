"""A password that CUCM refuses is never sent again at once: each refused attempt
counts toward the account's lockout (the account may also be an admin's login)."""

import asyncio
import logging

import httpx
import pytest

from ciscopdm import config
from ciscopdm.cli import cucm_clients
from ciscopdm.cucm import soap
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.risport import RisClient
from ciscopdm.secrets import SecretRefused
from tests.conftest import SHARED
from tests.test_cli import EXAMPLE_SETTINGS
from tests.test_phone import EXAMPLE, make_state


def cucm_pair(handler):
    guard = soap.AuthGuard()
    transport = httpx.MockTransport(handler)
    axl = AxlClient("cucm.test", "u", "p", transport=transport, retry_delay=0, guard=guard)
    ris = RisClient(["cucm.test"], "u", "p", transport=transport, guard=guard)
    return axl, ris


def test_cucm_refusal_stops_axl_and_risport():
    calls = []

    def handler(request: httpx.Request):
        calls.append(request.url.path)
        return httpx.Response(401)

    async def go():
        axl, ris = cucm_pair(handler)
        try:
            with pytest.raises(soap.CucmAuthError):
                await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmAuthError, match="not sent again"):
                await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmAuthError, match="not sent again"):
                await ris.select(["SEP000000000001"])
        finally:
            await axl.aclose()
            await ris.aclose()

    asyncio.run(go())
    assert calls == ["/axl/"]  # one refused request in all


def test_requests_running_together_send_one_refused_password():
    calls = []

    async def handler(request: httpx.Request):
        calls.append(request.url.path)
        await asyncio.sleep(0.1)  # all requests are started before the first answer
        return httpx.Response(401)

    async def go():
        axl, ris = cucm_pair(handler)
        try:
            results = await asyncio.gather(
                axl.sql("SELECT 1 FROM device"),
                ris.select(["SEP000000000001"]),
                ris.select(["SEP000000000002"]),
                return_exceptions=True,
            )
        finally:
            await axl.aclose()
            await ris.aclose()
        return results

    results = asyncio.run(go())
    assert all(isinstance(r, soap.CucmAuthError) for r in results)
    assert len(calls) == 1


def test_missing_role_is_not_a_refused_password():
    calls = []

    def handler(request: httpx.Request):
        calls.append(1)
        return httpx.Response(403)

    async def go():
        axl, ris = cucm_pair(handler)
        try:
            for _ in range(2):
                with pytest.raises(soap.CucmForbidden) as info:
                    await axl.sql("SELECT 1 FROM device")
                assert not isinstance(info.value, SecretRefused)
        finally:
            await axl.aclose()
            await ris.aclose()

    asyncio.run(go())
    assert len(calls) == 2  # retried: the password was accepted


def test_cli_and_service_clients_share_one_guard():
    axl, ris = cucm_clients(config.load(EXAMPLE, EXAMPLE_SETTINGS), SHARED)
    try:
        assert axl._guard is ris._guard
    finally:
        asyncio.run(axl.aclose())
        asyncio.run(ris.aclose())


def test_job_stops_on_refused_password_and_health_says_so(tmp_path):
    state = make_state(tmp_path)
    runs = []

    class Refused(SecretRefused):  # a refusal with no safe time to try again
        pass

    async def job():
        runs.append(1)
        raise Refused("the server refused the password of x")

    assert state.health()["ready"] is True
    asyncio.run(asyncio.wait_for(state._every("x", 0.01, job), timeout=2))  # returns instead of looping
    assert runs == [1]
    assert state.jobs["x"]["stopped"] is True and "refused" in state.jobs["x"]["error"]
    health = state.health()
    assert health["ready"] is False and health["stopped (password refused, restart needed)"] == ["x"]
    state.store.close()


# ----- CUCM's account: paused, then retried ----------------------------


def _axl(handler, clock):
    guard = soap.AuthGuard(retry_seconds=35 * 60, clock=lambda: clock[0])
    return AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=0, guard=guard)


def test_a_refused_api_password_is_tried_again_once_after_the_pause():
    """Cisco PDM adds at most one failure per 35 minutes: CUCM (5 in 30 min) never locks the account."""
    clock = [1000.0]
    answers = [401, 401, 200]
    calls = []

    ok = (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        "<ns:executeSQLQueryResponse xmlns:ns=\"http://www.cisco.com/AXL/API/15.0\"><return/>"
        "</ns:executeSQLQueryResponse></soapenv:Body></soapenv:Envelope>"
    )

    def handler(request):
        calls.append(1)
        status = answers.pop(0)
        return httpx.Response(status, text=ok if status == 200 else "")

    async def go():
        axl = _axl(handler, clock)
        try:
            with pytest.raises(soap.CucmAuthError) as exc:
                await axl.sql("SELECT 1 FROM device")
            assert exc.value.retry_in == 35 * 60
            clock[0] += 34 * 60
            with pytest.raises(soap.CucmAuthError, match="not sent again for 1 minute"):
                await axl.sql("SELECT 1 FROM device")
            assert len(calls) == 1
            clock[0] += 61
            with pytest.raises(soap.CucmAuthError):  # the one try: refused again, a new pause
                await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmAuthError, match="not sent again"):
                await axl.sql("SELECT 1 FROM device")
            clock[0] += 35 * 60
            await axl.sql("SELECT 1 FROM device")  # the lock ended: accepted, back to normal
            assert axl._guard.refused is None
        finally:
            await axl.aclose()

    asyncio.run(go())
    assert len(calls) == 3


def test_jobs_pause_on_a_refused_cucm_password_and_resume(tmp_path):
    state = make_state(tmp_path)
    runs = []

    async def job():
        runs.append(1)
        if len(runs) == 1:
            raise soap.CucmAuthError("HTTP 401: CUCM refused the API user", retry_in=0.01)
        raise asyncio.CancelledError  # stop the loop after the retry

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(state._every("inventory", 0.01, job))
    assert runs == [1, 1]  # paused, then tried again (no restart needed)
    assert state.jobs["inventory"]["paused"] is True and "stopped" not in state.jobs["inventory"]
    health = state.health()
    assert health["ready"] is False
    assert health["paused (CUCM refused the password, retried every 35 minutes)"] == ["inventory"]
    state.store.close()


def test_paused_is_cleared_once_cucm_no_longer_refuses(tmp_path):
    state = make_state(tmp_path)
    runs = []

    async def job():
        runs.append(1)
        if len(runs) == 1:
            raise soap.CucmAuthError("HTTP 401", retry_in=0.01)
        if len(runs) == 2:
            raise soap.CucmRateLimited("HTTP 503: throttling")  # the retry: not a refusal any more
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(state._every("inventory", 0.01, job))
    assert "paused" not in state.jobs["inventory"] and "throttling" in state.jobs["inventory"]["error"]
    assert state.health()["paused (CUCM refused the password, retried every 35 minutes)"] == []
    state.store.close()


def test_a_403_after_a_refusal_means_cucm_accepts_the_password_again(caplog):
    clock = [1000.0]
    answers = [401, 403]

    def handler(request):
        return httpx.Response(answers.pop(0))

    async def go():
        axl = _axl(handler, clock)
        try:
            with pytest.raises(soap.CucmAuthError):
                await axl.sql("SELECT 1 FROM device")
            clock[0] += 35 * 60 + 1
            with pytest.raises(soap.CucmForbidden):
                await axl.sql("SELECT 1 FROM device")
            assert axl._guard.refused is None and axl.auth_retry_in() is None
        finally:
            await axl.aclose()

    caplog.set_level(logging.INFO, logger="ciscopdm.cucm.soap")
    asyncio.run(go())
    logged = [r.getMessage() for r in caplog.records]
    assert any("nothing is sent before" in m for m in logged)  # the refusal, with the next try
    assert any("accepts the API user's password again" in m for m in logged)
