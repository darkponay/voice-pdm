"""Publishing an additional directory in CUCM: its IP Phone Service, the admin site's writes to CUCM
(the line services write too: tests/test_lineapply.py, tests/test_linejob.py)."""

import asyncio
import html
import re

import httpx
import pytest

from ciscopdm.cucm import soap
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.services import ascii_service_name, service_name_problem, service_url
from ciscopdm.web import views as views_module
from tests.conftest import K1, K2
from tests.test_services import SERVICES, SUBSCRIPTIONS, U1, URL, FakeAxl, service_row, shared_with_services, sub_row
from tests.test_web import BASE, ORIGIN, csrf_of, login, new_form, web  # noqa: F401 - pytest fixture

NEW_UUID = "{8A1F0000-1111-2222-3333-444455556666}"


def answer(operation, inner):
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        f'<ns:{operation}Response xmlns:ns="http://www.cisco.com/AXL/API/15.0">{inner}</ns:{operation}Response>'
        "</soapenv:Body></soapenv:Envelope>"
    ).encode()


def recording_client(responses):
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.headers["SOAPAction"], request.content.decode()))
        return responses.pop(0) if responses else httpx.Response(200, content=answer("x", "<return>true</return>"))

    return AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=0), seen


# ----- AXL --------------------------------------------------------------------------


def test_add_sends_the_fields_in_the_schema_order_and_returns_the_uuid():
    axl, seen = recording_client([httpx.Response(200, content=answer("addIpPhoneServices", f"<return>{NEW_UUID}</return>"))])
    url = service_url(URL, K1)
    uuid = asyncio.run(axl.add_phone_service(name="Fournisseurs & <Cie>", ascii_name="Fournisseurs & <Cie>",
                                             description="Cisco PDM: additional directory x", url=url, enterprise=False))
    assert uuid == "8a1f0000-1111-2222-3333-444455556666"
    action, body = seen[0]
    assert action == '"CUCM:DB ver=15.0 addIpPhoneServices"'
    tags = re.findall(r"<(\w+)>", body.split("<ipPhoneServices>")[1])
    assert tags == ["serviceName", "asciiServiceName", "serviceDescription", "serviceUrl", "serviceCategory",
                    "serviceType", "enabled", "enterpriseSubscription"]
    assert "<serviceName>Fournisseurs &amp; &lt;Cie&gt;</serviceName>" in body
    assert f"<serviceUrl>{URL}/phone/dir?d={K1}&amp;name=#DEVICENAME#</serviceUrl>" in body
    assert "<serviceType>Directories</serviceType>" in body and "<serviceCategory>XML Service</serviceCategory>" in body
    assert "<enterpriseSubscription>false</enterpriseSubscription>" in body


def test_update_sends_only_the_changes_in_order_and_remove_names_the_uuid():
    axl, seen = recording_client([])
    asyncio.run(axl.update_phone_service(U1, {"enabled": "false", "newServiceName": "Nouveau", "serviceUrl": "u"}))
    action, body = seen[0]
    assert action == '"CUCM:DB ver=15.0 updateIpPhoneServices"'
    inner = body.split("<ns:updateIpPhoneServices>")[1]
    assert re.findall(r"<(\w+)>", inner) == ["uuid", "newServiceName", "serviceUrl", "enabled"]
    assert f"<uuid>{{{U1}}}</uuid>" in inner
    with pytest.raises(ValueError):
        asyncio.run(axl.update_phone_service(U1, {"enterpriseSubscription": "true"}))  # fixed at creation
    with pytest.raises(ValueError):
        asyncio.run(axl.update_phone_service(U1, {}))
    asyncio.run(axl.remove_phone_service(U1))
    assert seen[-1][0] == '"CUCM:DB ver=15.0 removeIpPhoneServices"' and f"<uuid>{{{U1}}}</uuid>" in seen[-1][1]


def test_names_cucm_accepts():
    assert service_name_problem("Fournisseurs") is None
    assert [service_name_problem(n) for n in ("", "  ", "x" * 33, 'Le "bon" répertoire')] == ["empty", "empty", "long", "quote"]
    assert ascii_service_name("Cœur d’Élec – « 5 € »") == "Coeur d'Elec - 5 EUR"
    assert len(ascii_service_name("é" * 40)) == 32


# ----- the pages ----------------------------------------------------------------------


class WritingAxl(FakeAxl):
    """FakeAxl that also takes writes, as CUCM would (or refuses them with `error`)."""

    def __init__(self, services=(), subscriptions=(), error=None):
        super().__init__(list(services), list(subscriptions))
        self.writes = []
        self.error = error

    async def add_phone_service(self, *, name, ascii_name, description, url, enterprise):
        self.writes.append(("add", name, ascii_name, description, url, enterprise))
        if self.error:
            raise self.error
        self.services.append(service_row("8a1f0000-1111-2222-3333-444455556666", name, url,
                                         enterprise="t" if enterprise else "f"))
        return "8a1f0000-1111-2222-3333-444455556666"

    async def update_phone_service(self, uuid, changes):
        self.writes.append(("update", uuid, dict(changes)))
        if self.error:
            raise self.error
        for row in self.services:
            if row["pkid"] == uuid:
                row.update({"name": changes.get("newServiceName", row["name"]),
                            "asciiname": changes.get("asciiServiceName", row["asciiname"]),
                            "servicetype": "1" if "serviceType" in changes else row["servicetype"],
                            "url": changes.get("serviceUrl", row["url"]),
                            "enabled": {"true": "t", "false": "f"}.get(changes.get("enabled"), row["enabled"])})

    async def remove_phone_service(self, uuid):
        self.writes.append(("remove", uuid))
        if self.error:
            raise self.error
        self.services = [r for r in self.services if r["pkid"] != uuid]
        self.subscriptions = [r for r in self.subscriptions if r["service"] != uuid]


def post(client, admin, path, **data):
    return client.post(path, data={"csrf": csrf_of(admin), "form": new_form(admin), **data}, headers=ORIGIN)


def page(client, key):
    return html.unescape(client.get(f"/ui/s/{key}").text)


def test_publish_asks_then_creates_the_service(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    state.axl = WritingAxl()
    login(client)
    shown = page(client, K1)
    assert f'action="{BASE}/s/{K1}/cucm/publish"' in shown and 'name="name" type="text" value="Fournisseurs"' in shown
    asked = html.unescape(post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs Élec", everywhere="1").text)
    assert "Cisco PDM is going to create this phone service in CUCM" in asked and "this choice cannot change later" in asked
    assert "ASCII Service Name:</th><td>Fournisseurs Elec" in asked and "Yes: on all phones" in asked
    assert f"Service URL:</th><td>{service_url(URL, K1)}" in asked
    assert state.axl.writes == []  # not yet
    done = post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs Élec", everywhere="1", confirm="1")
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/s/{K1}"
    assert state.axl.writes == [("add", "Fournisseurs Élec", "Fournisseurs Elec", f"Cisco PDM: additional directory {K1}",
                                 service_url(URL, K1), True)]
    after = page(client, K1)
    assert "Service “Fournisseurs Élec” created in CUCM" in after and "all (Enterprise Subscription)" in after
    assert "/cucm/publish" not in after  # published: no second one
    # Published meanwhile (another admin, or by hand in CUCM): nothing is written.
    again = post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Autre", confirm="1")
    assert again.status_code == 303 and len(state.axl.writes) == 1
    assert "already published in CUCM (service “Fournisseurs Élec”)" in page(client, K1)


def test_a_bad_service_name_is_refused_before_anything(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    state.axl = WritingAxl()
    login(client)
    for name, error in (("", "Give the CUCM service a name"), ("x" * 33, "32 characters at most"), ('A "B"', "straight double quote")):
        post(client, admin, f"/ui/s/{K1}/cucm/publish", name=name, confirm="1")
        assert error in page(client, K1)
    assert state.axl.writes == []


def test_cucm_refusing_a_write_is_said_and_nothing_else_happens(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    login(client)
    for error, text in (
        (soap.CucmForbidden("403"), "it needs the role “Standard AXL API Access”"),
        (soap.CucmFault("SOAP fault: Could not insert new row - duplicate value"), "CUCM refused: SOAP fault"),
        (httpx.ReadTimeout("timed out"), "check below whether the service was published"),
    ):
        state.axl = WritingAxl(error=error)
        post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
        assert text in page(client, K1)


def test_nothing_is_written_when_cucm_cannot_be_read_first(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])

    class Unreadable(WritingAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            raise soap.CucmError("HTTP 500 from CUCM")

    state.axl = Unreadable()
    login(client)
    post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
    assert "Cisco PDM cannot read CUCM (HTTP 500 from CUCM): nothing was written" in page(client, K1)
    assert state.axl.writes == []


def test_update_shows_each_change_then_writes_only_those(web):  # noqa: F811
    client, state, _, admin = web
    old_url = f"http://10.0.0.5/pdm/phone/dir?d={K1}&name=#DEVICENAME#"
    rows = [service_row(U1, "Fournisseurs", old_url, servicetype="0")]
    subs = [sub_row(U1, "SEP000000000001", url=old_url)]
    shared_with_services(state, rows, subs)
    state.axl = WritingAxl(rows, subs)
    login(client)
    shown = page(client, K1)
    assert f'action="{BASE}/s/{K1}/cucm/update"' in shown and f'name="uuid" value="{U1}"' in shown
    assert f'formaction="{BASE}/s/{K1}/cucm/remove"' in shown
    seen = {"was_name": "Fournisseurs", "was_enabled": "1"}  # what the form was built from
    assert 'name="was_name" value="Fournisseurs"' in shown and 'name="was_enabled" value="1"' in shown
    asked = html.unescape(post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs Paris",
                               enabled="1", **seen).text)
    assert "Service Name:</th><td>Fournisseurs → Fournisseurs Paris" in asked
    assert f"Service URL:</th><td>{old_url} → {service_url(URL, K1)}" in asked
    assert "Service Type:</th><td>other → Directories" in asked and "Enable:" not in asked  # unchanged
    assert "“Update Subscriptions”" in asked  # 1 subscription keeps the old name and URL
    assert 'name="was_name" value="Fournisseurs"' in asked  # carried to the write
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs Paris", enabled="1", confirm="1",
         **seen)
    (write,) = state.axl.writes
    assert write == ("update", U1, {"newServiceName": "Fournisseurs Paris", "asciiServiceName": "Fournisseurs Paris",
                                    "serviceUrl": service_url(URL, K1), "serviceType": "Directories"})
    after = page(client, K1)
    assert "Service “Fournisseurs Paris” updated in CUCM. Click “Update Subscriptions”" in after
    # Nothing left to change: said, not written.
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs Paris", enabled="1",
         was_name="Fournisseurs Paris", was_enabled="1")
    assert "Nothing changed in CUCM." in page(client, K1) and len(state.axl.writes) == 1


def test_update_can_disable_and_refuses_a_service_of_another_directory(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [row.copy() for row in SERVICES], SUBSCRIPTIONS)
    state.axl = WritingAxl([row.copy() for row in SERVICES], SUBSCRIPTIONS)
    login(client)
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs", confirm="1",  # “Enabled” unticked
         was_name="Fournisseurs", was_enabled="1")
    assert state.axl.writes == [("update", U1, {"enabled": "false"})]
    assert "(disabled: on no phone)" in page(client, K1)
    post(client, admin, f"/ui/s/{K2}/cucm/update", uuid=U1, name="Fournisseurs", enabled="1", confirm="1",
         was_name="Fournisseurs", was_enabled="")
    assert "no longer opens this directory (or no longer exists): nothing was written" in page(client, K2)
    assert len(state.axl.writes) == 1


def test_remove_asks_with_the_subscriptions_then_deletes_the_service_only(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    state.axl = WritingAxl(SERVICES, SUBSCRIPTIONS)
    login(client)
    asked = html.unescape(post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1).text)
    assert 'name="count" value="3"' in asked
    assert ("is going to delete the service “Fournisseurs” from CUCM, with its 3 subscriptions: CUCM restarts those "
            "phones at once") in asked
    assert "The directory stays in Cisco PDM" in asked and state.axl.writes == []
    post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1, confirm="1", count="3")
    assert state.axl.writes == [("remove", U1)]
    after = page(client, K1)
    assert "Service “Fournisseurs” deleted from CUCM" in after and f'action="{BASE}/s/{K1}/cucm/publish"' in after
    assert K1 in state.store.labels()  # the directory stays


def test_deleting_the_directory_deletes_its_service_first(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    state.axl = WritingAxl(SERVICES, SUBSCRIPTIONS, error=soap.CucmFault("SOAP fault: busy"))
    login(client)
    kept = post(client, admin, f"/ui/s/{K1}/delete", confirm="1", cucm="1")
    assert kept.headers["location"] == f"{BASE}/s/{K1}" and K1 in state.store.labels()  # CUCM refused: nothing deleted
    assert "The directory was not deleted" in page(client, K1)
    state.axl.error = None
    done = post(client, admin, f"/ui/s/{K1}/delete", confirm="1", cucm="1")
    assert done.headers["location"] == f"{BASE}/s/" and K1 not in state.store.labels()
    assert state.axl.writes[-1] == ("remove", U1)
    listed = html.unescape(client.get("/ui/s/").text)
    assert ("Additional directory “Fournisseurs” and its CUCM service deleted. CUCM restarts the phones that were "
            "subscribed to it, which then no longer list it.") in listed


def test_without_phone_url_or_axl_nothing_can_be_published(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    login(client)
    assert "/cucm/publish" not in page(client, K1)  # no AXL client in this state
    state.axl = WritingAxl()
    post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
    assert len(state.axl.writes) == 1
    import dataclasses

    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, phone_base_url=""))
    post(client, admin, f"/ui/s/{K2}/cucm/publish", name="Urgences", confirm="1")
    assert "web.phone_base_url is not set" in page(client, K2) and len(state.axl.writes) == 1


def test_a_slow_write_answers_before_the_proxy_gives_up_and_finishes(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    monkeypatch.setattr(views_module, "REFRESH_WAIT_SECONDS", 0.05)

    class Slow(WritingAxl):
        async def add_phone_service(self, **kw):
            await asyncio.sleep(0.3)
            return await super().add_phone_service(**kw)

    state.axl = Slow()
    login(client)
    done = post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
    assert done.status_code == 303 and "the operation goes on" in page(client, K1)


def test_nothing_unseen_is_written_when_cucm_changed_since_the_page(web):  # noqa: F811
    """Cisco PDM read the service enabled; someone disabled it in CUCM since. Renaming it
    from the stale page must not quietly enable it again."""
    client, state, _, admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])
    state.axl = WritingAxl([dict(rows[0], enabled="f")], [])
    login(client)
    seen = {"was_name": "Fournisseurs", "was_enabled": "1"}
    # At the question: CUCM is read first, and the page's view of it is out of date.
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs 2", enabled="1", **seen)
    assert "This service changed in CUCM since the page was shown" in page(client, K1)
    # A confirmation sent anyway (from an older question): the same check before writing.
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs 2", enabled="1", confirm="1", **seen)
    assert "This service changed in CUCM" in page(client, K1) and state.axl.writes == []
    # The page now shows CUCM as it is: renaming from it writes the name only.
    assert 'name="was_enabled" value=""' in page(client, K1)
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs 2", confirm="1",
         was_name="Fournisseurs", was_enabled="")
    assert state.axl.writes == [("update", U1, {"newServiceName": "Fournisseurs 2", "asciiServiceName": "Fournisseurs 2"})]


def test_remove_deletes_no_subscription_it_did_not_count(web):  # noqa: F811
    client, state, _, admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])
    state.axl = WritingAxl(rows, [])
    login(client)
    asked = html.unescape(post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1).text)
    assert "from CUCM; no phone is subscribed to it" in asked
    state.axl.subscriptions = [sub_row(U1, f"SEP00000000000{i}", url=service_url(URL, K1)) for i in range(5)]  # BAT
    post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1, confirm="1", count="0")
    assert "This service now has 5 subscriptions, not 0: nothing was deleted" in page(client, K1)
    assert state.axl.writes == []


def test_the_question_counts_the_subscriptions_cucm_has_now(web):  # noqa: F811
    client, state, _, admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])  # Cisco PDM's last read: none
    state.axl = WritingAxl(rows, [sub_row(U1, "SEP000000000001", url=service_url(URL, K1))])
    login(client)
    asked = html.unescape(post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1).text)
    assert "with its 1 subscription" in asked and 'name="count" value="1"' in asked


def test_no_service_is_published_for_a_directory_deleted_meanwhile(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    state.axl = WritingAxl()
    login(client)

    async def deleted(key):  # another admin deleted it while this publish waited for CUCM
        return False

    monkeypatch.setattr(admin, "_directory_exists", deleted)
    post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
    assert "was deleted meanwhile: nothing was written to CUCM" in page(client, K1)
    assert state.axl.writes == []


def test_a_directory_whose_old_service_moved_can_still_be_published(web):  # noqa: F811
    client, state, _, admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K2))]  # now opens K2...
    subs = [sub_row(U1, "SEP000000000001", url=service_url(URL, K1))]  # ...but a copy still opens K1
    shared_with_services(state, rows, subs)
    state.axl = WritingAxl(rows, subs)
    login(client)
    shown = page(client, K1)
    assert "Its URL no longer opens this directory" in shown and f'action="{BASE}/s/{K1}/cucm/publish"' in shown
    assert f'action="{BASE}/s/{K1}/cucm/update"' not in shown  # that service belongs to K2 now


def test_a_partial_removal_says_what_already_went(web):  # noqa: F811
    client, state, _, admin = web
    U5 = "c0ffee00-0000-0000-0000-000000000005"
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1)), service_row(U5, "Fournisseurs bis", service_url(URL, K1))]
    shared_with_services(state, rows, [])

    class SecondFails(WritingAxl):
        async def remove_phone_service(self, uuid):
            if uuid == U5:  # the second, in name order
                raise soap.CucmFault("SOAP fault: busy")
            await super().remove_phone_service(uuid)

    state.axl = SecondFails(rows, [])
    login(client)
    post(client, admin, f"/ui/s/{K1}/delete", confirm="1", cucm="1")
    shown = page(client, K1)
    assert "Already deleted from CUCM: “Fournisseurs”." in shown and "The directory was not deleted" in shown
    assert K1 in state.store.labels()


def test_a_slow_deletion_says_it_goes_on(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    monkeypatch.setattr(views_module, "REFRESH_WAIT_SECONDS", 0.05)

    class Slow(WritingAxl):
        async def remove_phone_service(self, uuid):
            await asyncio.sleep(0.3)
            await super().remove_phone_service(uuid)

    state.axl = Slow(SERVICES, SUBSCRIPTIONS)
    login(client)
    done = post(client, admin, f"/ui/s/{K1}/delete", confirm="1", cucm="1")
    assert done.headers["location"] == f"{BASE}/s/"
    assert "the deletion goes on (its CUCM service, then the directory)" in html.unescape(client.get("/ui/s/").text)
