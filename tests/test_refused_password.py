"""A password that CUCM refuses is never sent again at once: each refused attempt
counts toward the account's lockout (the account may also be an admin's login)."""

import asyncio

import httpx
import pytest

from ciscopdm import config
from ciscopdm.cli import cucm_clients
from ciscopdm.cucm import soap
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.risport import RisClient
from ciscopdm.secrets import SecretRefused
from ciscopdm.store import Store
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


def test_cli_and_service_clients_share_one_guard(tmp_path):
    store = Store(tmp_path / "db")
    store.set_settings({}, "test", {"cucm_password": "x"})  # set on the config page
    try:
        axl, ris = cucm_clients(config.load(EXAMPLE, EXAMPLE_SETTINGS), store)
    finally:
        store.close()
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
