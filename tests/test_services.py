"""The CUCM IP Phone Services of additional directories, and their subscriptions (read-only)."""

import asyncio
import itertools
import uuid

from ciscoapps_client import pages, texts

from ciscopdm.cucm import services as services_module
from ciscopdm.cucm.services import build_services, directory_key, load_services, normalize_uuid, service_url
from tests.conftest import K1, K2, K3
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

URL = "http://svc.example.net/pdm"
U1 = "b0000000-0000-4000-8000-000000000001"
U2 = "0b000000-0000-4000-8000-000000000003"
U3 = "6c000000-0000-4000-8000-000000000004"
U4 = "a0eed443-c705-4232-86d4-957295dd339c"
_pkids = itertools.count(1)


def service_row(pkid, name, url, *, enterprise="f", enabled="t", servicetype="1", category="0", secure=None):
    return {
        "pkid": pkid, "name": name, "asciiname": None, "url": url, "secureurl": secure, "enabled": enabled,
        "enterprise": enterprise, "servicetype": servicetype, "category": category,
    }


def device_pkid(device):
    """A device's pkid as CUCM's SQL gives it (lower case, no braces), the same in every query."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, device.upper()))


def sub_row(service, device, *, tkclass="1", pool="DP_HQ", button="0", url=None, model="Cisco 8845"):
    return {
        "pkid": f"sub-{next(_pkids)}", "service": service, "devicepkid": device_pkid(device), "devicename": device,
        "tkclass": tkclass, "devdesc": f"Poste {device}", "modelname": model, "poolname": pool, "button": button,
        "subname": "Fournisseurs", "suburl": url,
    }


SERVICES = [
    service_row(U1, "Fournisseurs", service_url(URL, K1)),
    service_row(U2, "Répertoires", f"{URL}/phone/menu?name=#DEVICENAME#"),  # not an additional directory
    service_row(U3, "Urgences", f"http://10.0.0.5/pdm/phone/dir?d={K2}&name=#DEVICENAME#", enterprise="t"),
]
SUBSCRIPTIONS = [
    sub_row(U1, "SEP000000000002", url=service_url(URL, K1)),
    sub_row(U1, "SEP000000000001", url="http://old/pdm/phone/dir?d=" + K1, button="2"),  # older host
    sub_row(U1, "UDP_dlee", tkclass="254", pool=None, url=service_url(URL, K1)),
    sub_row(U2, "SEP000000000003", url=f"{URL}/phone/menu?name=#DEVICENAME#"),  # Répertoires: not Cisco PDM's affair
]


def test_a_service_opens_the_directory_its_url_names():
    assert directory_key(service_url(URL, K1)) == K1
    assert directory_key(f"http://10.0.0.5/x/phone/dir?name=#DEVICENAME#&d={K1}") == K1  # any host, any order
    for url in (
        None, "", "Application:Cisco/MissedCalls", f"{URL}/phone/menu?name=#DEVICENAME#",
        f"{URL}/phone/dir?d=+33140000101&name=#DEVICENAME#",  # a number: phones' own line directories
        f"{URL}/phone/dir?d={K1}&d={K2}",  # which one?
        f"{URL}/phone/dir?d=s1",  # an old key
        f"{URL}/phone/directory?d={K1}",
        "http://[bad/phone/dir?d=" + K1,
    ):
        assert directory_key(url) is None, url


def test_services_are_found_by_url_with_their_subscribers():
    found = build_services(SERVICES, SUBSCRIPTIONS, now=0)
    assert set(found.by_key) == {K1, K2}
    (fournisseurs,) = found.services(K1)
    assert (fournisseurs.name, fournisseurs.enterprise, fournisseurs.directories, fournisseurs.xml) == (
        "Fournisseurs", False, True, True,
    )
    assert fournisseurs.url_ok(service_url(URL, K1))
    (urgences,) = found.services(K2)
    assert urgences.enterprise and not urgences.url_ok(service_url(URL, K2))  # an address instead of Cisco PDM's name
    assert found.everywhere(K2) and not found.everywhere(K1)
    assert found.services(K3) == ()
    subs = found.subscribers(K1)
    assert [s.device for s in subs] == ["SEP000000000001", "SEP000000000002", "UDP_dlee"]
    assert [s.profile for s in subs] == [False, False, True]
    assert subs[0].button == 2 and not fournisseurs.current(subs[0]) and fournisseurs.current(subs[1])
    assert found.visible_devices(K1) == ["SEP000000000001", "SEP000000000002", "UDP_dlee"]
    assert found.subscribers(K2) == () and found.visible_devices(K2) == []  # Enterprise Subscription: no rows
    assert found.service("{B0000000-0000-4000-8000-000000000001}") is fournisseurs  # AXL's spelling of a uuid
    assert found.service(U2).key is None  # every service is known, even one that opens no additional directory


def test_a_subscription_counts_for_the_directory_its_own_url_copy_opens():
    """The service was changed in CUCM to open K2, without “Update Subscriptions”:
    its subscribed phones still open K1, the URL their subscription holds."""
    services = [service_row(U1, "Fournisseurs", service_url(URL, K2))]
    subs = [sub_row(U1, "SEP000000000001", url=service_url(URL, K1)), sub_row(U1, "SEP000000000002")]
    found = build_services(services, subs, now=0)
    assert [s.device for s in found.subscribers(K1)] == ["SEP000000000001"]  # through its older copy
    assert [s.device for s in found.subscribers(K2)] == ["SEP000000000002"]  # no copy: the service's URL
    assert [s.device for s in found.pending(K2)] == ["SEP000000000001"]  # K2 once updated
    assert [s.name for s in found.related(K1)] == ["Fournisseurs"]  # what to fix in CUCM with K1
    assert found.services(K1) == () and found.visible_devices(K1) == ["SEP000000000001"]
    # Copies that open no additional directory are no one's subscribers.
    moved = build_services(services, [sub_row(U1, "SEP000000000003", url="http://elsewhere/app")], now=0)
    assert moved.subscribers(K2) == () and [s.device for s in moved.pending(K2)] == ["SEP000000000003"]


def test_only_enabled_services_make_a_device_list_it_and_each_device_counts_once():
    services = [service_row(U1, "Fournisseurs", service_url(URL, K1), enabled="f"),
                service_row(U4, "Fournisseurs bis", service_url(URL, K1))]
    subs = [sub_row(U1, "SEP000000000001"), sub_row(U1, "SEP000000000002"),
            sub_row(U4, "SEP000000000003"), sub_row(U4, "SEP000000000003", button="1")]
    found = build_services(services, subs, now=0)
    assert found.visible_devices(K1) == ["SEP000000000003"]
    assert found.visible_devices(K1, U1) == [] and found.visible_devices(K1, U4) == ["SEP000000000003"]


def test_appended_service_parameters_are_not_an_older_url():
    (s,) = build_services([service_row(U1, "F", service_url(URL, K1))], [], now=0).services(K1)
    sub = build_services(
        [service_row(U1, "F", service_url(URL, K1))], [sub_row(U1, "SEP1", url=service_url(URL, K1) + "&lang=fr")], now=0
    ).subscribers(K1)[0]
    assert s.current(sub)


def test_wrong_type_or_category_and_a_secure_url_are_reported():
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1), servicetype="0", category="3",
                        secure="https://svc.example.net/pdm/phone/dir?d=" + K1)]
    (s,) = build_services(rows, [], now=0).services(K1)
    assert not s.directories and not s.xml and not s.url_ok(service_url(URL, K1))
    (only_secure,) = build_services([service_row(U1, "F", None, secure=service_url(URL, K1))], [], now=0).services(K1)
    assert only_secure.key == K1


def test_bad_pkids_are_ignored():
    rows = [service_row("'; DROP TABLE x; --", "F", service_url(URL, K1))]
    assert build_services(rows, [], now=0).by_key == {}
    assert normalize_uuid("{B0000000-0000-4000-8000-000000000001}") == U1


def test_a_device_pkid_is_kept_only_in_the_form_sql_text_can_take():
    """The line services select devices by pkid in SQL text: anything but a pkid is None (held)."""
    assert services_module.checked_pkid(" {B0000000-0000-4000-8000-000000000001} ") == U1
    for bad in (None, "", "{}", U1 + "'", U1[:-1], U1 + U1, U1.replace("-", ""), "x' OR '1'='1"):
        assert services_module.checked_pkid(bad) is None, bad
    braces = sub_row(U1, "SEP000000000001") | {"devicepkid": "{" + U1.upper() + "}"}
    (sub,) = build_services([service_row(U1, "F", service_url(URL, K1))], [braces], now=0).subscribers(K1)
    assert sub.device_pkid == U1


class FakeAxl:
    """Answers as CUCM would: the copies query returns the rows whose own URL copy is a
    directory URL; a chunk query, every row of the listed services."""

    def __init__(self, services=SERVICES, subscriptions=SUBSCRIPTIONS):
        self.services, self.subscriptions = services, subscriptions
        self.queries, self.keys, self.returned = [], [], 0

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.queries.append(query)
        self.keys.append(key)
        if "FROM telecastersubscribedservice" in query:
            copies = [r for r in self.subscriptions if "/phone/dir?" in (r["suburl"] or "")]
            if "fktelecasterservice IN (" in query:
                assert services_module.COPY_FILTER not in query
                found = [r for r in self.subscriptions if f"'{r['service']}'" in query]
            else:
                assert services_module.COPY_FILTER in query
                found = copies
            self.returned += len(found)
            return found
        return self.services


def test_the_subscriptions_read_are_those_of_directory_services_and_directory_urls():
    axl = FakeAxl()
    found = asyncio.run(load_services(axl))
    # The services, the copies that open a directory, then the directory services' other rows.
    assert len(axl.queries) == 3 and "IN (" not in axl.queries[1]
    assert f"'{U1}'" in axl.queries[2] and f"'{U2}'" not in axl.queries[2]
    assert axl.keys == ["pkid", "pkid", "pkid"]  # every read checks its pages
    assert len(found.subscribers(K1)) == 3
    # No service opens a directory any more, but a copy still does: read by its URL alone.
    moved = FakeAxl(services=[service_row(U1, "Fournisseurs", "http://elsewhere/app")],
                    subscriptions=[sub_row(U1, "SEP000000000001", url=service_url(URL, K1))])
    found = asyncio.run(load_services(moved))
    assert len(moved.queries) == 2 and "IN (" not in moved.queries[1]
    assert [s.device for s in found.subscribers(K1)] == ["SEP000000000001"]


def test_many_services_are_read_in_chunks_and_rows_read_twice_kept_once(monkeypatch):
    monkeypatch.setattr(services_module, "IN_LIST_MAX", 1)
    pending = sub_row(U1, "SEP000000000005", url="http://elsewhere/app")  # an older copy: not a directory URL
    axl = FakeAxl(subscriptions=[*SUBSCRIPTIONS, pending])
    found = asyncio.run(load_services(axl))
    assert len(axl.queries) == 4  # services, the copies, then one chunk per directory service
    assert len(found.subscribers(K1)) == 3 and len(found.rows(K1)) == 4
    assert axl.returned == 3 + 4  # the 3 copies, then U1's 4 rows (U3 has none)


def test_a_copy_rewritten_between_the_two_reads_is_still_read():
    """“Update Subscriptions” in CUCM between the copies query and the chunk: the row's copy
    was not a directory URL for the first, it is one for the second."""
    row = sub_row(U1, "SEP000000000001", url="http://old.example.net/x")

    class Rewriting(FakeAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            found = await super().sql_all(query, page_size, key=key)
            if "FROM telecastersubscribedservice" in query and "IN (" not in query:
                assert found == []  # the copies query: not a directory URL yet
                row["suburl"] = service_url(URL, K1)  # rewritten right after it
            return found

    found = asyncio.run(load_services(Rewriting(subscriptions=[row])))
    assert [s.device for s in found.subscribers(K1)] == ["SEP000000000001"]


def test_line_services_and_their_subscriptions_are_read_once_each(monkeypatch):
    """Hundreds of line services: the copies are read once, not once per chunk."""
    rows = [service_row(f"{i:08x}-0000-0000-0000-000000000000", f"+3314000{i:04d}",
                        f"{URL}/phone/dir?d=3314000{i:04d}&name=#DEVICENAME#") for i in range(450)]
    subs = [sub_row(r["pkid"], f"SEP{i:012d}", url=r["url"]) for i, r in enumerate(rows)]
    axl = FakeAxl(services=rows, subscriptions=subs)
    found = asyncio.run(load_services(axl))
    assert len(found.by_number) == 450 and axl.returned == 2 * 450  # each once by its copy, once by its service
    assert len(axl.queries) == 1 + 1 + 3  # services, copies, ceil(450 / 200) chunks


# ----- the state ----------------------------------------------------------------


def test_refresh_reads_again_at_most_every_10_seconds(web):  # noqa: F811
    _, state, *_ = web
    state.axl = FakeAxl()
    assert asyncio.run(state.reload_services()) is None and state.services is not None
    state.axl.services = []
    assert asyncio.run(state.reload_services()) is None
    assert set(state.services.by_key) == {K1, K2}  # not read again so soon
    state._services_tried_at -= 11
    asyncio.run(state.reload_services())
    assert state.services.by_key == {}


class Down:
    async def sql_all(self, query, page_size=2000, *, key=None):
        raise RuntimeError("CUCM down")


def test_a_failed_read_keeps_the_last_services_and_is_reported_to_later_clicks(web):  # noqa: F811
    _, state, *_ = web
    state.services = build_services(SERVICES, SUBSCRIPTIONS)
    state.axl = Down()
    error = asyncio.run(state.reload_services())
    assert str(error) == "CUCM down" and set(state.services.by_key) == {K1, K2}
    assert str(asyncio.run(state.reload_services())) == "CUCM down"  # a second click within 10 s: same answer


def test_a_failed_job_read_is_reported_to_a_click(web):  # noqa: F811
    _, state, *_ = web
    state.axl = Down()
    try:
        asyncio.run(state.load_services())
    except RuntimeError:
        pass
    assert str(asyncio.run(state.reload_services())) == "CUCM down"  # within 10 s of the job's read
    state.axl = FakeAxl()
    state._services_tried_at -= 11
    assert asyncio.run(state.reload_services()) is None and asyncio.run(state.reload_services()) is None


# ----- the pages ----------------------------------------------------------------


def shared_with_services(state, services=SERVICES, subscriptions=SUBSCRIPTIONS):
    assert [state.store.add_shared("Fournisseurs"), state.store.add_shared("Urgences"), state.store.add_shared("Clients")] == [K1, K2, K3]
    state.services = build_services(services, subscriptions)


def subscriptions(shown):
    """The rows of “Subscriptions in CUCM”."""
    return [[td.text for td in tr.all("td")] for tr in shown.groups["Subscriptions in CUCM"].all("tr") if tr.all("td")]


def published(client):
    """The list's “CUCM Service” column: {display name: where it is published}"""
    shown = page(client, "/ui/s/")
    assert shown.headings == ["Display Name", "ID", "Sources", "Contacts", "CUCM Service"]
    return {row[0]: row[-1] for row in shown.rows}


def test_the_page_shows_the_service_and_its_subscribers(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    login(client)
    shown = page(client, f"/ui/s/{K1}")
    service = shown.groups["Phone Service “Fournisseurs”"].text
    assert shown.values["Service"] == "Fournisseurs" and shown.values["Phones"] == "those subscribed to it (3)"
    assert shown.values["Visible On"] == "3 devices subscribed in CUCM"
    rows = {row[0]: row[1:] for row in subscriptions(shown)}
    assert rows["SEP000000000002"] == ["Poste SEP000000000002", "Cisco 8845", "DP_HQ", "Phone", ""]
    assert rows["UDP_dlee"][3] == "Extension Mobility Profile"
    assert rows["SEP000000000001"][4] == ("subscription to an old URL (http://old/pdm/phone/dir?d=" + K1 + "): “Update "
                                          "Subscriptions” in CUCM; Service URL button 2")
    assert shown.root.text.count("old URL") == 1  # 1 of 3 is stale
    assert "is not Cisco PDM's" not in service and "Read from CUCM" in shown.values
    assert ("post", f"{BASE}/s/{K1}/cucm/refresh") in [
        (f.attrs["method"], f.attrs["action"]) for f in shown.root.all("form")]

    urgences = page(client, f"/ui/s/{K2}")
    assert urgences.values["Phones"] == "all (Enterprise Subscription)"
    assert urgences.values["Visible On"] == "all phones (Enterprise Subscription)"
    assert "Its URL is not Cisco PDM's: http://10.0.0.5/pdm/phone/dir?d=" in urgences.groups["Phone Service “Urgences”"].text
    assert "CUCM has no subscriptions to list" in urgences.groups["Subscriptions in CUCM"].text

    clients = page(client, f"/ui/s/{K3}")
    assert "no CUCM phone service opens this directory" in clients.values["Service"]
    assert "Subscriptions in CUCM" not in clients.groups
    assert clients.values["Visible On"] == "no phone: no CUCM service opens it"


def test_a_service_moved_to_another_directory_is_shown_where_its_phones_still_go(web):  # noqa: F811
    client, state, _, admin = web
    services = [service_row(U1, "Fournisseurs", service_url(URL, K2))]
    subs = [sub_row(U1, "SEP000000000001", url=service_url(URL, K1))]
    shared_with_services(state, services, subs)
    login(client)
    shown = page(client, f"/ui/s/{K1}")
    assert shown.values["Visible On"] == "1 device subscribed in CUCM"
    assert "Its URL no longer opens this directory" in shown.groups["Phone Service “Fournisseurs”"].text
    assert "its service now opens another URL: shows it until “Update Subscriptions”" in subscriptions(shown)[0][-1]
    k2 = page(client, f"/ui/s/{K2}")
    assert "no device is subscribed to its service" in k2.values["Visible On"]
    assert "will show it only after “Update Subscriptions”" in subscriptions(k2)[0][-1]
    assert published(client) == {"Fournisseurs": "1 device", "Urgences": "0 devices", "Clients": "Not Published"}
    asked = page(client, f"/ui/s/{K1}/delete")
    assert asked.values["CUCM Services"] == "“Fournisseurs”: now opens another URL, but subscriptions keep the old one"
    assert "click “Update Subscriptions” in CUCM" in " ".join(text for _, text in asked.status)
    assert asked.root.first("input", id="cucm") is None  # not deleted with K1: it opens K2


def test_before_cucm_is_read_the_page_says_so(web):  # noqa: F811
    client, state, _, admin = web
    key = state.store.add_shared("Fournisseurs")
    login(client)
    shown = page(client, f"/ui/s/{key}")
    assert shown.values["Service"] == "Cisco PDM has not read CUCM's services yet"
    assert shown.values["Read from CUCM"].startswith("not yet")
    assert published(client) == {"Fournisseurs": "?"}


def test_a_disabled_service_and_a_wrong_type_are_flagged(web):  # noqa: F811
    client, state, _, admin = web
    rows = [service_row(U1, "Fournisseurs", service_url(URL, K1), enabled="f", servicetype="0")]
    shared_with_services(state, rows, [sub_row(U1, "SEP000000000001"), sub_row(U1, "SEP000000000002")])
    login(client)
    shown = page(client, f"/ui/s/{K1}")
    assert shown.values["Service"] == "Fournisseurs (disabled: on no phone)"
    assert "is not “Directories”" in shown.groups["Phone Service “Fournisseurs”"].text
    assert shown.values["Visible On"] == "no phone: its service is disabled in CUCM"
    assert shown.values["Phones"] == "none (service disabled)"
    assert [row[-1] for row in subscriptions(shown)] == [
        "service disabled: does not show it; subscription to an old URL (empty): “Update Subscriptions” in CUCM"] * 2
    assert published(client)["Fournisseurs"] == "Disabled"


def test_the_list_shows_where_each_directory_is_published(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    login(client)
    assert published(client) == {"Clients": "Not Published", "Fournisseurs": "3 devices", "Urgences": "All Phones"}
    assert page(client, "/ui/s/").link("CUCM Service").startswith(f"{BASE}/s/?")  # it sorts by it


def test_refresh_reads_cucm_again(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    state.axl = FakeAxl(subscriptions=SUBSCRIPTIONS[:1])
    login(client)
    done = client.post(f"/ui/s/{K1}/cucm/refresh", data={"csrf": csrf_of(admin), "form": new_form(admin)}, headers=ORIGIN)
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/s/{K1}"
    assert len(state.services.subscribers(K1)) == 1
    refused = client.post(f"/ui/s/{K1}/cucm/refresh", data={"csrf": "nope", "form": new_form(admin)}, headers=ORIGIN)
    assert refused.status_code == 403


def test_a_failed_refresh_says_why(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    state.axl = Down()
    login(client)
    client.post(f"/ui/s/{K1}/cucm/refresh", data={"csrf": csrf_of(admin), "form": new_form(admin)}, headers=ORIGIN)
    shown = page(client, f"/ui/s/{K1}")
    assert shown.status == [("error", "Reading CUCM's services failed: CUCM down")]
    assert shown.values["Phones"] == "those subscribed to it (3)"  # the last good data


def test_a_slow_refresh_answers_before_the_proxy_gives_up(web, monkeypatch):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    monkeypatch.setattr(pages, "WAIT_SECONDS", 0.05)

    class Slow:
        async def sql_all(self, query, page_size=2000, *, key=None):
            await asyncio.sleep(0.5)
            return []

    state.axl = Slow()
    login(client)
    done = client.post(f"/ui/s/{K1}/cucm/refresh", data={"csrf": csrf_of(admin), "form": new_form(admin)}, headers=ORIGIN)
    assert done.status_code == 303
    assert "CUCM is not answering yet" in after(client, done).status[0][1]


def test_deleting_names_the_service_left_in_cucm(web):  # noqa: F811
    client, state, _, admin = web
    shared_with_services(state)
    state.axl = FakeAxl()  # Cisco PDM can write: it offers to delete the service too
    login(client)
    asked = page(client, f"/ui/s/{K1}/delete")
    assert asked.values["CUCM Services"] == "“Fournisseurs” (3 subscriptions)"
    assert asked.values["Also delete these services from CUCM, with their subscriptions"] == "Yes"  # ticked
    assert "CUCM restarts the phones that are subscribed" in " ".join(text for _, text in asked.status)
    # Left unticked: the directory goes, its service stays in CUCM.
    listed = after(client, confirm(client, asked, cucm="0"))
    (warning,) = [text for kind, text in listed.status if kind == "warning"]
    assert warning.startswith("Delete “Fournisseurs” in CUCM too (Device > Device Settings > Phone Services)")
    assert ("info", texts.DELETED) in listed.status and not state.axl.queries
    asked = page(client, f"/ui/s/{K3}/delete")
    assert asked.values["CUCM Services"] == "none" and asked.root.first("input", id="cucm") is None  # nothing to delete there
    assert after(client, confirm(client, asked)).status == [("info", texts.DELETED)]
