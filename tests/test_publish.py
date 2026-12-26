"""Publishing an additional directory in CUCM: its IP Phone Service, the admin site's writes to CUCM
(the line services write too: tests/test_lineapply.py, tests/test_linejob.py)."""

import asyncio
import re

import httpx
import pytest
from ciscoapps_client import forms, pages, texts
from ciscoapps_client.reading import read

from ciscopdm.cucm import soap
from ciscopdm.cucm.axl import AxlClient
from ciscopdm.cucm.services import ascii_service_name, build_services, service_name_problem, service_url
from ciscopdm.web import views
from tests.conftest import K1, K2, K3
from tests.test_services import SERVICES, SUBSCRIPTIONS, U1, U3, URL, FakeAxl, service_row, shared_with_services, sub_row
from tests.test_web import (  # noqa: F401 - web: a pytest fixture
    BASE,
    ORIGIN,
    after,
    confirm,
    csrf_of,
    login,
    new_form,
    page,
    web,
)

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


def directory(client, key):
    return page(client, f"/ui/s/{key}")


def said(client, key):
    """The Status box of the directory's page, its lines one after the other."""
    return " ".join(text for _kind, text in directory(client, key).status)


def actions(shown):
    """What the forms of a page do, by the end of their address: "publish", "update"…"""
    return {form.attrs["action"].rsplit("/", 1)[1] for form in shown.root.all("form", method="post")}


def test_publish_asks_then_creates_the_service(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    state.axl = WritingAxl()
    login(client)
    shown = directory(client, K1)
    assert "publish" in actions(shown) and shown.values["Service Name"] == "Fournisseurs"  # the directory's name
    assert "It can be chosen only when publishing" in shown.groups["Publish to CUCM"].text
    asked = shown.press(client, "Publish to CUCM", headers=ORIGIN, name="Fournisseurs Élec", everywhere="1")
    question = asked.root.text
    assert "You are about to create this phone service in CUCM." in question and "this choice cannot change later" in question
    assert asked.values["ASCII Service Name"] == "Fournisseurs Elec"
    assert asked.values["Enterprise Subscription"] == "Yes: on all phones"
    assert asked.values["Service URL"] == service_url(URL, K1) and asked.toolbar == ["Publish to CUCM", "Cancel"]
    assert state.axl.writes == []  # not yet
    done = confirm(client, asked, "Publish to CUCM")
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/s/{K1}"
    assert state.axl.writes == [("add", "Fournisseurs Élec", "Fournisseurs Elec", f"Cisco PDM: additional directory {K1}",
                                 service_url(URL, K1), True)]
    shown = after(client, done)
    assert shown.status == [("info", texts.ADDED), ("info", "Service “Fournisseurs Élec” created in CUCM. The phones will show "
                                                            "it after Apply Config or a restart.")]
    assert shown.values["Phones"] == "all (Enterprise Subscription)"
    assert "publish" not in actions(shown)  # published: no second one
    # Published meanwhile (another admin, or by hand in CUCM): nothing is written.
    again = post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Autre", confirm="1")
    assert again.status_code == 303 and len(state.axl.writes) == 1
    assert "already published in CUCM (service “Fournisseurs Élec”)" in said(client, K1)


def test_a_bad_service_name_is_refused_before_anything(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    state.axl = WritingAxl()
    login(client)
    for name, error in (("", texts.required("Service Name")), ("x" * 33, texts.too_long("Service Name", 32)),
                        ('A "B"', "straight double quote")):
        response = post(client, admin, f"/ui/s/{K1}/cucm/publish", name=name, confirm="1", everywhere="1")
        shown = read(response)
        assert response.status_code == 400 and error in shown.problems["name"] and shown.focus == "name"
        assert shown.status == [("error", forms.refused({"name": shown.problems["name"]}, [views.SERVICE_NAME], new=True))]
        # What was typed is shown again, in this form only.
        assert shown.values["Service Name"] == name and shown.values["Display Name on Phone"] == "Fournisseurs"
        assert shown.values["On All Phones (Enterprise Subscription)"] == "Yes"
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
        assert text in said(client, K1)


def test_nothing_is_written_when_cucm_cannot_be_read_first(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])

    class Unreadable(WritingAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            raise soap.CucmError("HTTP 500 from CUCM")

    state.axl = Unreadable()
    login(client)
    post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
    assert "Cisco PDM cannot read CUCM (HTTP 500 from CUCM): nothing was written" in said(client, K1)
    assert state.axl.writes == []


def test_update_shows_each_change_then_writes_only_those(web):  # noqa: F811
    client, state, _, admin = web
    old_url = f"http://10.0.0.5/pdm/phone/dir?d={K1}&name=#DEVICENAME#"
    rows = [service_row(U1, "Fournisseurs", old_url, servicetype="0")]
    subs = [sub_row(U1, "SEP000000000001", url=old_url)]
    shared_with_services(state, rows, subs)
    state.axl = WritingAxl(rows, subs)
    login(client)
    shown = directory(client, K1)
    method, address, fields = shown.form("service-0-form")
    fields = dict(fields)
    assert (method, address) == ("post", f"{BASE}/s/{K1}/cucm/update") and "remove" in actions(shown)
    # What the form was built from.
    assert (fields["uuid"], fields["was_name"], fields["was_enabled"]) == (U1, "Fournisseurs", "1")
    asked = shown.press(client, "Update in CUCM", headers=ORIGIN, name="Fournisseurs Paris")
    assert asked.values["Service Name"] == "Fournisseurs → Fournisseurs Paris"
    assert asked.values["Service URL"] == f"{old_url} → {service_url(URL, K1)}"
    assert asked.values["Service Type"] == "other → Directories" and "Enable" not in asked.values  # unchanged
    _question, warning = [text for kind, text in asked.status if kind == "warning"]
    assert "“Update Subscriptions”" in warning  # 1 subscription keeps the old name and URL
    assert dict(asked.form("pageform")[2])["was_name"] == "Fournisseurs"  # carried to the write
    assert state.axl.writes == []  # not yet
    done = confirm(client, asked, "Update in CUCM")
    (write,) = state.axl.writes
    assert write == ("update", U1, {"newServiceName": "Fournisseurs Paris", "asciiServiceName": "Fournisseurs Paris",
                                    "serviceUrl": service_url(URL, K1), "serviceType": "Directories"})
    assert after(client, done).status == [("info", texts.UPDATED), ("info", (
        "Click “Update Subscriptions” on the page of the service “Fournisseurs Paris” in CUCM, for its subscriptions."))]
    # Nothing left to change: said, not written.
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs Paris", enabled="1",
         was_name="Fournisseurs Paris", was_enabled="1")
    assert said(client, K1) == texts.NO_CHANGE and len(state.axl.writes) == 1


def test_update_can_disable_and_refuses_a_service_of_another_directory(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [row.copy() for row in SERVICES], SUBSCRIPTIONS)
    state.axl = WritingAxl([row.copy() for row in SERVICES], SUBSCRIPTIONS)
    login(client)
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs", confirm="1",  # “Enabled” unticked
         was_name="Fournisseurs", was_enabled="1")
    assert state.axl.writes == [("update", U1, {"enabled": "false"})]
    assert directory(client, K1).values["Service"].startswith("Fournisseurs (disabled: on no phone)")
    post(client, admin, f"/ui/s/{K2}/cucm/update", uuid=U1, name="Fournisseurs", enabled="1", confirm="1",
         was_name="Fournisseurs", was_enabled="")
    assert "no longer opens this directory (or no longer exists): nothing was written" in said(client, K2)
    assert len(state.axl.writes) == 1


def test_remove_asks_with_the_subscriptions_then_deletes_the_service_only(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    state.axl = WritingAxl(SERVICES, SUBSCRIPTIONS)
    login(client)
    shown = directory(client, K1)
    # A name that is not finished does not keep one from deleting the service: it is not of that form.
    asked = shown.press(client, "Delete from CUCM", headers=ORIGIN)
    assert dict(asked.form("pageform")[2])["count"] == "3" and asked.toolbar == ["Delete from CUCM", "Cancel"]
    assert texts.delete_one("IP Phone Service") in asked.root.text
    assert (asked.values["Service Name"], asked.values["Subscriptions"]) == ("Fournisseurs", "3")
    _question, warning = [text for kind, text in asked.status if kind == "warning"]
    assert warning.startswith("Its 3 subscriptions are deleted too: CUCM restarts those phones at once")
    assert "The directory stays in Cisco PDM" in warning and state.axl.writes == []
    shown = after(client, confirm(client, asked, "Delete from CUCM"))
    assert state.axl.writes == [("remove", U1)]
    assert shown.status == [("info", texts.DELETED), ("info", views.SUBSCRIBED_RESTART)] and "publish" in actions(shown)
    assert K1 in state.store.labels()  # the directory stays


def test_deleting_the_directory_deletes_its_service_first(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    state.axl = WritingAxl(SERVICES, SUBSCRIPTIONS, error=soap.CucmFault("SOAP fault: busy"))
    login(client)
    kept = confirm(client, page(client, f"/ui/s/{K1}/delete"))
    assert kept.headers["location"] == f"{BASE}/s/{K1}" and K1 in state.store.labels()  # CUCM refused: nothing deleted
    assert "The directory “Fournisseurs” was not deleted." in said(client, K1)
    state.axl.error = None
    done = confirm(client, page(client, f"/ui/s/{K1}/delete"))
    assert done.headers["location"] == f"{BASE}/s/" and K1 not in state.store.labels()
    assert state.axl.writes[-1] == ("remove", U1)
    assert after(client, done).status == [("info", texts.DELETED), ("info", views.SUBSCRIBED_RESTART)]


def test_a_service_published_since_the_question_is_not_deleted_with_the_directory(web):  # noqa: F811
    client, state, _, _admin = web
    shared_with_services(state, [], [])
    state.axl = WritingAxl([], [])
    login(client)
    alone = page(client, f"/ui/s/{K1}/delete")
    assert alone.values["CUCM Services"] == "none"
    listed = page(client, "/ui/s/")
    keys = [n.attrs["value"] for n in listed.root.all("input", name="selected")]
    several = listed.press(client, "Delete Selected", headers=ORIGIN, tick=[k for k in keys if k.startswith(K1)])
    published = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    state.services = build_services(published, [])  # another admin, and Cisco PDM read it
    state.axl.services = list(published)
    again = alone.press(client, "Delete", headers=ORIGIN)
    assert again.status_code == 409 and views.CHANGED_SINCE.format(record="Fournisseurs") in again.root.text
    assert "“Fournisseurs” (0 subscriptions)" in again.values["CUCM Services"]  # asked again, with the service
    assert several.press(client, "Delete", headers=ORIGIN).status_code == 303
    assert views.CHANGED_SINCE.format(record=K1) in " ".join(text for _, text in page(client, "/ui/s/").status)
    # Not read by Cisco PDM yet: CUCM is asked right before the deletion.
    state.axl.services.append(service_row(U3, "Urgences", service_url(URL, K1)))
    kept = again.press(client, "Delete", headers=ORIGIN)
    assert kept.status_code == 303 and K1 in state.store.labels() and state.axl.writes == []
    assert "another service that opens “Fournisseurs”, which the question did not name: “Urgences”" in said(client, K1)


def test_a_directory_goes_with_no_subscription_that_the_question_did_not_count(web):  # noqa: F811
    client, state, *_ = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    many = [sub_row(U1, f"SEP00000000000{i}", url=service_url(URL, K1)) for i in range(5)]
    shared_with_services(state, rows, many[:1])
    state.axl = WritingAxl(rows, many[:1])
    login(client)
    alone, listed = page(client, f"/ui/s/{K1}/delete"), page(client, "/ui/s/")
    several = listed.press(client, "Delete Selected", headers=ORIGIN, tick=ticked(listed, K1))
    # BAT, since the question; not read by Cisco PDM yet: CUCM is asked right before the deletion.
    state.axl.subscriptions = list(many)
    kept = after(client, confirm(client, alone))
    assert kept.status == [("error", "More devices are subscribed to “Fournisseurs” than the question said. Try again."),
                           ("error", "The directory “Fournisseurs” was not deleted.")]
    assert state.axl.writes == [] and K1 in state.store.labels()
    # Read since: both questions are asked again, with the right number.
    again = page(client, f"/ui/s/{K1}/delete")
    assert "“Fournisseurs” (5 subscriptions)" in again.values["CUCM Services"]
    assert confirm(client, several).status_code == 303 and state.axl.writes == []
    assert views.CHANGED_SINCE.format(record=K1) in " ".join(text for _, text in page(client, "/ui/s/").status)
    done = after(client, confirm(client, again))
    assert state.axl.writes == [("remove", U1)] and done.status == [("info", texts.DELETED), ("info", views.SUBSCRIBED_RESTART)]


def test_a_directory_goes_with_no_service_renamed_since_the_question(web):  # noqa: F811
    client, state, *_ = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])
    state.axl = WritingAxl(rows, [])
    login(client)
    asked = page(client, f"/ui/s/{K1}/delete")
    state.axl.services = [service_row(U1, "Urgences", service_url(URL, K1))]  # in CUCM Administration, since
    kept = after(client, confirm(client, asked))
    assert "which the question did not name: “Urgences”" in kept.status[0][1] and state.axl.writes == []
    assert K1 in state.store.labels()
    confirm(client, page(client, f"/ui/s/{K1}/delete"))  # the new question names it
    assert state.axl.writes == [("remove", U1)] and K1 not in state.store.labels()


def test_a_directory_changed_while_cucm_answers_is_not_deleted(web):  # noqa: F811
    client, state, *_ = web
    shared_with_services(state)
    store = state.store

    class Meanwhile(WritingAxl):
        async def remove_phone_service(self, uuid):
            if uuid == U1:  # another administrator, while the first directory goes
                store.add_source(K2, "manual", "Autre", owner="jdoe")
            await super().remove_phone_service(uuid)

    state.axl = Meanwhile(SERVICES, SUBSCRIPTIONS)
    login(client)
    shown = page(client, "/ui/s/")
    done = after(client, confirm(client, shown.press(client, "Delete Selected", headers=ORIGIN, tick=ticked(shown, K1, K2))))
    assert state.axl.writes == [("remove", U1)] and K1 not in store.labels() and len(store.sources(K2)) == 1
    assert ("error", views.CHANGED_SINCE.format(record="Urgences")) in done.status
    assert ("info", texts.records_deleted(1)) in done.status


def test_the_restart_is_said_for_what_was_deleted(web):  # noqa: F811
    client, state, *_ = web
    url = service_url(URL, K1)
    rows = [service_row(U1, "Fournisseurs", url), service_row(U3, "Fournisseurs 2", url)]
    subscribed = [sub_row(U1, "SEP000000000001", url=url)]
    shared_with_services(state, rows, subscribed)

    class SecondFails(WritingAxl):
        async def remove_phone_service(self, uuid):
            if uuid == U3:
                raise soap.CucmFault("SOAP fault: busy")
            await super().remove_phone_service(uuid)

    state.axl = SecondFails(rows, subscribed)
    login(client)
    partly = after(client, confirm(client, page(client, f"/ui/s/{K1}/delete")))
    assert state.axl.writes == [("remove", U1)] and ("info", views.SUBSCRIBED_RESTART) in partly.status
    # The other one, which nobody is subscribed to, is deleted in CUCM since the question: nothing restarts.
    asked = page(client, f"/ui/s/{K1}/delete")
    state.axl.services = []
    done = after(client, confirm(client, asked))
    assert done.status == [("info", texts.DELETED)] and K1 not in state.store.labels()


def test_a_disabled_service_is_not_said_to_be_on_all_phones(web):  # noqa: F811
    client, state, *_ = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1), enterprise="t", enabled="f")]
    shared_with_services(state, rows, [])
    state.axl = WritingAxl(rows, [])
    login(client)
    assert page(client, f"/ui/s/{K1}/delete").values["CUCM Services"] == "“Fournisseurs” (disabled)"
    asked = directory(client, K1).press(client, "Delete from CUCM", headers=ORIGIN)
    assert "No phone is subscribed to it." in " ".join(text for _, text in asked.status)


def test_the_services_that_the_administrator_keeps_stay(web):  # noqa: F811
    client, state, *_ = web
    shared_with_services(state)
    state.axl = WritingAxl(SERVICES, SUBSCRIPTIONS)
    login(client)
    box = "Also delete these services from CUCM, with their subscriptions"
    asked = page(client, f"/ui/s/{K1}/delete")
    assert asked.values[box] == "Yes"
    state.store.set_label(K1, "Fournisseurs 2")  # another administrator: the question is asked again
    again = asked.press(client, "Delete", headers=ORIGIN, cucm="0")
    assert again.status_code == 409 and again.values[box] == "No"
    assert again.press(client, "Delete", headers=ORIGIN).status_code == 303
    done = page(client, "/ui/s/")
    assert state.axl.writes == [] and K1 not in state.store.labels()
    warning, deleted = done.status
    assert deleted == ("info", texts.DELETED) and "Delete “Fournisseurs” in CUCM too" in warning[1]


def test_no_restart_is_said_when_no_device_was_subscribed(web):  # noqa: F811
    client, state, *_ = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])
    state.axl = WritingAxl(rows, [])
    login(client)
    done = after(client, confirm(client, page(client, f"/ui/s/{K1}/delete")))
    assert state.axl.writes == [("remove", U1)] and done.status == [("info", texts.DELETED)]


def test_a_directory_deleted_meanwhile_leads_to_the_list(web, monkeypatch):  # noqa: F811
    client, state, *_ = web
    shared_with_services(state, [], [])
    state.axl = WritingAxl()
    login(client)
    asked = page(client, f"/ui/s/{K1}/delete")
    remove = state.store.remove_shared
    monkeypatch.setattr(state.store, "remove_shared", lambda key: (remove(key), False)[1])  # another one, a moment before
    done = confirm(client, asked)
    assert done.headers["location"] == f"{BASE}/s/"
    assert after(client, done).status == [("error", texts.gone("Fournisseurs"))]


def test_without_axl_the_question_says_that_the_services_stay(web):  # noqa: F811
    client, state, *_ = web
    shared_with_services(state)
    login(client)
    asked = page(client, f"/ui/s/{K1}/delete")
    assert "The CUCM services stay in CUCM: delete them there too" in " ".join(text for _, text in asked.status)
    assert "Also delete these services" not in asked.root.text
    assert "stay in CUCM" not in " ".join(text for _, text in page(client, f"/ui/s/{K3}/delete").status)  # it has none


def test_without_phone_url_or_axl_nothing_can_be_published(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    login(client)
    assert "publish" not in actions(directory(client, K1))  # no AXL client in this state
    state.axl = WritingAxl()
    post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
    assert len(state.axl.writes) == 1
    import dataclasses

    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, phone_base_url=""))
    post(client, admin, f"/ui/s/{K2}/cucm/publish", name="Urgences", confirm="1")
    assert "web.phone_base_url is not set" in said(client, K2) and len(state.axl.writes) == 1


def test_a_slow_write_answers_before_the_proxy_gives_up_and_finishes(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    monkeypatch.setattr(pages, "WAIT_SECONDS", 0.05)

    class Slow(WritingAxl):
        async def add_phone_service(self, **kw):
            await asyncio.sleep(0.3)
            return await super().add_phone_service(**kw)

    state.axl = Slow()
    login(client)
    done = post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
    assert done.status_code == 303 and "the operation goes on" in said(client, K1)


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
    assert "This service changed in CUCM since the page was shown" in said(client, K1)
    # A confirmation sent anyway (from an older question): the same check before writing.
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs 2", enabled="1", confirm="1", **seen)
    assert "This service changed in CUCM" in said(client, K1) and state.axl.writes == []
    # The page now shows CUCM as it is: renaming from it writes the name only.
    assert dict(directory(client, K1).form("service-0-form")[2])["was_enabled"] == ""
    post(client, admin, f"/ui/s/{K1}/cucm/update", uuid=U1, name="Fournisseurs 2", confirm="1",
         was_name="Fournisseurs", was_enabled="")
    assert state.axl.writes == [("update", U1, {"newServiceName": "Fournisseurs 2", "asciiServiceName": "Fournisseurs 2"})]


def test_a_refused_name_does_not_hide_that_the_service_changed(web):  # noqa: F811
    """The page shown again with the name to correct is still about the service as it was first shown."""
    client, state, *_ = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])
    state.axl = WritingAxl([dict(rows[0], enabled="f")], [])
    login(client)
    shown = directory(client, K1)
    state.services = build_services(state.axl.services, [])  # disabled in CUCM since, and Cisco PDM read it
    refused = shown.press(client, "Update in CUCM", headers=ORIGIN, name='Un "autre"', enabled="1")
    assert refused.status_code == 400 and dict(refused.form("service-0-form")[2])["was_enabled"] == "1"
    refused.press(client, "Update in CUCM", headers=ORIGIN, name="Un autre", enabled="1")
    assert views.CUCM_CHANGED in said(client, K1) and state.axl.writes == []


def test_the_question_says_who_loses_a_service_of_all_phones(web):  # noqa: F811
    client, state, *_ = web
    shared_with_services(state)
    state.axl = WritingAxl(SERVICES, SUBSCRIPTIONS)
    login(client)
    asked = directory(client, K2).press(client, "Delete from CUCM", headers=ORIGIN)
    assert ("warning", views.ON_ALL_PHONES) in asked.status and "No phone is subscribed" not in asked.root.text


def test_remove_deletes_no_subscription_it_did_not_count(web):  # noqa: F811
    client, state, _, admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])
    state.axl = WritingAxl(rows, [])
    login(client)
    seen = {"was_name": "Fournisseurs", "was_enabled": "1"}
    asked = read(post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1))
    assert "No phone is subscribed to it." in " ".join(text for _, text in asked.status)
    state.axl.subscriptions = [sub_row(U1, f"SEP00000000000{i}", url=service_url(URL, K1)) for i in range(5)]  # BAT
    post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1, confirm="1", count="0", **seen)
    assert "This service now has 5 subscriptions, not 0: nothing was deleted" in said(client, K1)
    post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1, confirm="1", count="9" * 30, **seen)  # not a number of this page
    assert "This service now has 5 subscriptions, not 0: nothing was deleted" in said(client, K1)
    assert state.axl.writes == []


def test_a_service_renamed_since_the_question_is_not_deleted(web):  # noqa: F811
    client, state, _, _admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])
    state.axl = WritingAxl(rows, [])
    login(client)
    asked = directory(client, K1).press(client, "Delete from CUCM", headers=ORIGIN)
    state.axl.services = [service_row(U1, "Urgences", service_url(URL, K1))]  # in CUCM Administration, since
    confirm(client, asked, "Delete from CUCM")
    assert views.CUCM_CHANGED in said(client, K1) and state.axl.writes == []
    confirm(client, directory(client, K1).press(client, "Delete from CUCM", headers=ORIGIN), "Delete from CUCM")
    assert [w[0] for w in state.axl.writes] == ["remove"]


def test_the_question_counts_the_subscriptions_cucm_has_now(web):  # noqa: F811
    client, state, _, admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1))]
    shared_with_services(state, rows, [])  # Cisco PDM's last read: none
    state.axl = WritingAxl(rows, [sub_row(U1, "SEP000000000001", url=service_url(URL, K1))])
    login(client)
    asked = read(post(client, admin, f"/ui/s/{K1}/cucm/remove", uuid=U1))
    assert asked.values["Subscriptions"] == "1" and dict(asked.form("pageform")[2])["count"] == "1"


def test_no_service_is_published_for_a_directory_deleted_meanwhile(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state, [], [])
    state.axl = WritingAxl()
    login(client)

    async def deleted(key):  # another admin deleted it while this publish waited for CUCM
        return False

    monkeypatch.setattr(admin, "_directory_exists", deleted)
    post(client, admin, f"/ui/s/{K1}/cucm/publish", name="Fournisseurs", confirm="1")
    assert "was deleted meanwhile: nothing was written to CUCM" in said(client, K1)
    assert state.axl.writes == []


def test_a_directory_whose_old_service_moved_can_still_be_published(web):  # noqa: F811
    client, state, _, admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K2))]  # now opens K2...
    subs = [sub_row(U1, "SEP000000000001", url=service_url(URL, K1))]  # ...but a copy still opens K1
    shared_with_services(state, rows, subs)
    state.axl = WritingAxl(rows, subs)
    login(client)
    shown = directory(client, K1)
    assert "Its URL no longer opens this directory" in shown.groups["Phone Service “Fournisseurs”"].text
    assert "publish" in actions(shown) and not {"update", "remove"} & actions(shown)  # that service belongs to K2 now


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
    done = confirm(client, page(client, f"/ui/s/{K1}/delete"))
    shown = " ".join(text for _, text in after(client, done).status)
    assert "Already deleted from CUCM: “Fournisseurs”." in shown and "The directory “Fournisseurs” was not deleted." in shown
    assert K1 in state.store.labels()


def test_a_slow_deletion_says_it_goes_on(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    monkeypatch.setattr(pages, "WAIT_SECONDS", 0.05)

    class Slow(WritingAxl):
        async def remove_phone_service(self, uuid):
            await asyncio.sleep(0.3)
            await super().remove_phone_service(uuid)

    state.axl = Slow(SERVICES, SUBSCRIPTIONS)
    login(client)
    done = confirm(client, page(client, f"/ui/s/{K1}/delete"))
    assert done.headers["location"] == f"{BASE}/s/"
    (line,) = after(client, done).status
    assert line[0] == "warning" and "the deletion goes on (the CUCM services, then the directory)" in line[1]


def ticked(shown, *keys):
    """The check boxes of these additional directories, on their list."""
    from ciscoapps_client.lists import split_key

    boxes = {split_key(n.attrs["value"])[0]: n.attrs["value"] for n in shown.root.all("input", name="selected")}
    return [boxes[key] for key in keys]


def test_delete_selected_deletes_the_services_then_the_directories(web):  # noqa: F811
    client, state, *_ = web
    shared_with_services(state)
    state.axl = WritingAxl(SERVICES, SUBSCRIPTIONS)
    login(client)
    shown = page(client, "/ui/s/")
    asked = shown.press(client, "Delete Selected", headers=ORIGIN, tick=ticked(shown, K3, K1, K2))
    rows = [[td.text for td in tr.all("td")] for tr in asked.groups["Additional Directories to Delete"].all("tr")]
    assert [(r[0], r[2]) for r in rows if len(r) == 5] == [
        ("Clients", "none"), ("Fournisseurs", "“Fournisseurs” (3 subscriptions)"), ("Urgences", "“Urgences” (all phones)")]
    assert asked.values["Also delete these services from CUCM, with their subscriptions"] == "Yes"
    assert state.axl.writes == [] and len(state.store.labels()) == 3  # not yet
    listed = after(client, confirm(client, asked))
    assert {w[:2] for w in state.axl.writes} == {("remove", U1), ("remove", U3)} and state.store.labels() == {}
    assert listed.status == [("info", texts.records_deleted(3)), ("info", views.SUBSCRIBED_RESTART)]


def test_delete_selected_stops_at_the_first_refusal_of_cucm(web):  # noqa: F811
    client, state, *_ = web
    shared_with_services(state)

    class SecondFails(WritingAxl):
        async def remove_phone_service(self, uuid):
            if uuid == U1:  # “Fournisseurs”, after “Clients”, before “Urgences”
                raise soap.CucmFault("SOAP fault: busy")
            await super().remove_phone_service(uuid)

    state.axl = SecondFails(SERVICES, SUBSCRIPTIONS)
    login(client)
    shown = page(client, "/ui/s/")
    asked = shown.press(client, "Delete Selected", headers=ORIGIN, tick=ticked(shown, K3, K1, K2))
    listed = after(client, confirm(client, asked))
    assert set(state.store.labels()) == {K1, K2} and state.axl.writes == []  # the first went, the third was not touched
    assert listed.status == [
        ("error", "CUCM refused: SOAP fault: busy. Its service was not deleted."),
        ("error", "The directory “Fournisseurs” was not deleted."),
        ("error", "Nothing was done for the next ones: “Urgences”."),
        ("info", texts.records_deleted(1))]
