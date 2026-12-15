"""Step 13: an additional directory opens only on the phones CUCM shows its IP Phone Service on."""

import asyncio
import dataclasses
import html
import logging
import time

from ciscopdm import cli
from ciscopdm.cucm.services import build_services, line_service_url, service_url
from tests.conftest import K1, K2
from tests.test_access import CONTROLLED_ROWS, ROWS
from tests.test_inventory import build_inventory, em_row
from tests.test_phone import get, state  # noqa: F401 - pytest fixture
from tests.test_services import U1, U2, U3, URL, service_row, sub_row

PHONE = "SEP000000000001"  # registered from 10.1.1.1 in the phone tests


def rows(key, *devices, enterprise=False, enabled=True, profiles=(), uuid=U1, url=None):
    url = url or service_url(URL, key)
    services = [service_row(uuid, "Répertoire", url, enterprise="t" if enterprise else "f",
                            enabled="t" if enabled else "f")]
    subs = [sub_row(uuid, d, url=url) for d in devices] + [sub_row(uuid, p, tkclass="254", url=url) for p in profiles]
    return services, subs


def publish(state, key, *devices, now=None, **kw):
    """CUCM's services and subscriptions, as Cisco PDM last read them."""
    state.services = build_services(*rows(key, *devices, **kw), now=now)
    return state.services


def shared(state, label="Urgences"):
    key = state.store.add_shared(label)
    from ciscopdm.contacts import Contact

    state.store.add_source(key, "manual", "Liste", contacts=[Contact("SAMU", "15", False)])
    state.index = state._build_index()
    return key


def title(state, key, name=PHONE, **kw):
    return get(state, f"/phone/dir?d={key}&name={name}", **kw).find("Title").text


# ----- the rule ------------------------------------------------------------------------------


def test_who_may_open_a_directory():
    found = build_services(*rows(K1, "SEP000000000002", profiles=["UDP_dlee"]), now=0)
    assert found.allows(K1, "SEP000000000002") and found.allows(K1, "sep000000000002")
    assert found.allows(K1, "UDP_dlee") and not found.allows(K1, PHONE) and not found.allows(K2, "SEP000000000002")
    assert build_services(*rows(K1, enterprise=True), now=0).allows(K1, "SEPANYTHING")
    assert not build_services(*rows(K1, "SEP000000000002", enabled=False), now=0).allows(K1, "SEP000000000002")
    # a subscription keeps its own URL copy: one that opens another directory gives that one
    services, _ = rows(K1)
    stale = [sub_row(U1, "SEP000000000002", url=service_url(URL, K2))]
    found = build_services(services, stale, now=0)
    assert found.allows(K2, "SEP000000000002") and not found.allows(K1, "SEP000000000002")


# ----- on the phone ----------------------------------------------------------------------------


def test_only_subscribed_phones_open_a_shared_directory(state, caplog):  # noqa: F811
    key = shared(state)
    publish(state, key, "SEP000000000002")
    with caplog.at_level(logging.WARNING):
        assert title(state, key) == "Accès refusé"
    assert any(f"{PHONE} refused for {key}: not subscribed in CUCM" in r.getMessage() for r in caplog.records)
    publish(state, key, PHONE)
    assert title(state, key) == "Urgences"
    assert get(state, f"/phone/search?name={PHONE}&d={key}").tag == "CiscoIPPhoneInput"
    publish(state, key, enterprise=True)
    assert title(state, key) == "Urgences"
    publish(state, key, PHONE, enabled=False)
    assert title(state, key) == "Accès refusé"


def test_during_an_extension_mobility_login_the_profile_counts(state, caplog):  # noqa: F811
    key = shared(state)
    em = [em_row(PHONE, "dlee", 1, "2102", "+33140000102", profile="UDP_dlee")]
    state.inventory = build_inventory(ROWS, CONTROLLED_ROWS, "FR", em, now=0)
    publish(state, key, PHONE)  # the phone's own subscription: not its services while someone is logged in
    with caplog.at_level(logging.WARNING):
        assert title(state, key) == "Accès refusé"
    assert any("Extension Mobility profile UDP_dlee not subscribed" in r.getMessage() for r in caplog.records)
    publish(state, key, profiles=["UDP_dlee"])
    assert title(state, key) == "Urgences"


def test_unread_or_stale_subscriptions_open_nothing(state):  # noqa: F811
    key = shared(state)
    assert state.services is None
    root = get(state, f"/phone/dir?d={key}&name={PHONE}")
    assert root.find("Title").text == "Service indisponible" and "démarre" in root.find("Text").text
    publish(state, key, PHONE, now=time.monotonic() - state.cfg.cucm.registration_max_age_seconds - 1)
    root = get(state, f"/phone/dir?d={key}&name={PHONE}")
    assert root.find("Title").text == "Service indisponible" and "ne peut pas joindre CUCM" in root.find("Text").text
    publish(state, key, PHONE, now=time.monotonic() - 60)
    assert title(state, key) == "Urgences"


def test_with_the_check_off_any_registered_phone_opens_it(state):  # noqa: F811
    key = shared(state)
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, check_subscriptions=False))
    assert title(state, key) == "Urgences"  # no services read at all
    assert title(state, key, ip="10.9.9.9") == "Accès refusé"  # still from the phone's own address


def test_line_directories_do_not_depend_on_subscriptions(state):  # noqa: F811
    assert state.services is None
    assert get(state, f"/phone/dir?name={PHONE}&d=33140000101").tag == "CiscoIPPhoneDirectory"


class SubscriptionsAxl:
    """CUCM, where the phone gets subscribed after Cisco PDM's last read."""

    def __init__(self, key):
        self.key, self.subscribed, self.profiles, self.reads = key, (), (), 0
        self.logins: list | Exception = []  # Extension Mobility logins now

    async def sql_all(self, query, page_size=2000, *, key=None):
        services, subs = rows(self.key, *self.subscribed, profiles=self.profiles)
        if "extensionmobilitydynamic" in query:
            if isinstance(self.logins, Exception):
                raise self.logins
            return [{"pkid": f"em{i}", "devicename": d, "profilename": p} for i, (d, p) in enumerate(self.logins)]
        if "telecastersubscribedservice" in query:
            if "fktelecasterservice IN (" not in query:  # one read of the services' subscriptions
                self.reads += 1
            return subs  # both queries (rows read twice are kept once)
        if "telecasterservice" in query:
            return services
        return []


def test_a_refused_phone_makes_cisco_pdm_read_the_subscriptions_again(state):  # noqa: F811
    key = shared(state)
    state.axl = SubscriptionsAxl(key)
    publish(state, key)  # read before the CUCM admin subscribed the phone
    state.axl.subscribed = (PHONE,)
    assert title(state, key) == "Urgences" and state.axl.reads == 1  # read again at once: allowed
    state.axl.subscribed = ()  # unsubscribed in CUCM: still allowed until the next read
    assert title(state, key) == "Urgences" and state.axl.reads == 1
    state.registrations.allowed.add(("SEP000000000002", "10.1.1.2"))
    assert title(state, key, name="SEP000000000002", ip="10.1.1.2") == "Accès refusé"
    assert state.axl.reads == 1  # at most one re-read a minute, whoever is refused
    state._recheck_at -= 61
    state._services_tried_at -= 61
    assert title(state, key, name="SEP000000000002", ip="10.1.1.2") == "Accès refusé" and state.axl.reads == 2


def test_a_login_or_logout_since_the_inventory_is_read_again_on_a_refusal(state):  # noqa: F811
    from ciscopdm.cucm import soap

    key = shared(state)
    em = [em_row(PHONE, "dlee", 1, "2102", "+33140000102", profile="UDP_dlee")]

    def fresh(inventory_em, inventory_at, *, phone=(), profiles=(), logins=(), newer=False):
        state.inventory = build_inventory(ROWS, CONTROLLED_ROWS, "FR", inventory_em, now=inventory_at)
        if newer:  # a read of the inventory that begins after the re-read below
            state._inventory_epoch = 10**9
        state.axl = SubscriptionsAxl(key)
        state.axl.subscribed, state.axl.profiles, state.axl.logins = phone, profiles, logins
        publish(state, key, *phone, profiles=list(profiles))
        state._em_logins, state._recheck_at, state._services_tried_at = None, -float("inf"), -float("inf")

    # logged in after the inventory was read: the profile's subscription counts at once
    fresh((), time.time() - 100, profiles=("UDP_dlee",), logins=[(PHONE, "UDP_dlee")])
    assert title(state, key) == "Urgences"
    # logged out after it: the phone's own subscription counts
    fresh(em, time.time() - 100, phone=(PHONE,), logins=[])
    assert title(state, key) == "Urgences"
    # an inventory newer than the re-read wins: still logged in, and the profile is not subscribed
    fresh(em, time.time() + 60, phone=(PHONE,), logins=[], newer=True)
    assert title(state, key) == "Accès refusé"
    # logins that cannot be read: the inventory's still count
    fresh((), 0, profiles=("UDP_dlee",), logins=soap.CucmFault("no right"))
    assert title(state, key) == "Accès refusé" and state._em_logins is None


def test_a_slow_cucm_does_not_hold_the_phone(state, monkeypatch):  # noqa: F811
    from ciscopdm import server

    key = shared(state)
    publish(state, key)

    class Slow:
        async def sql_all(self, query, page_size=2000, *, key=None):
            await asyncio.sleep(1)
            return []

    state.axl = Slow()
    monkeypatch.setattr(server, "RECHECK_WAIT_SECONDS", 0.05)
    started = time.monotonic()
    assert title(state, key) == "Accès refusé" and time.monotonic() - started < 0.9


# ----- the pages and the command line --------------------------------------------------------


def test_the_directory_page_says_who_may_open_it(tmp_path):
    from tests.test_web import login, make_admin, set_admins, FakeUds, BASE
    from ciscopdm.server import create_app
    from starlette.testclient import TestClient
    from tests.test_phone import make_state

    state = make_state(tmp_path, socket=True)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    set_admins(state)
    admin = make_admin(state, FakeUds())
    client = TestClient(create_app(state, run_jobs=False, admin=admin), base_url="https://testserver",
                        headers={"X-Cisco-Pdm-Https": "1"}, follow_redirects=False)
    key = shared(state)
    publish(state, key, PHONE)
    login(client)
    page = html.unescape(client.get(f"/ui/s/{key}").text)
    assert "Opened By:</th><td>these phones only: Cisco PDM refuses the others" in page
    assert "read again every 10 minutes, and when a phone is refused, at most once a minute" in page
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, check_subscriptions=False))
    page = html.unescape(client.get(f"/ui/s/{key}").text)
    assert "the subscription check is disabled" in page
    state.store.close()


def test_cli_phone_says_which_shared_directories_it_may_open(tmp_path, capsys, monkeypatch):
    from tests.test_cli import make, run

    cfg, ctx = make(tmp_path)
    allowed = ctx.store.add_shared("Urgences")
    other = ctx.store.add_shared("Fournisseurs")
    service_rows, subs = rows(allowed, profiles=["UDP_x"])  # UDP_x: logged in on PHONE in these fakes
    service_rows += [service_row(U2, "Fournisseurs", service_url(URL, other))]
    subs += [sub_row(U2, PHONE, url=service_url(URL, other))]  # the phone's own: not while UDP_x is logged in
    line_url = line_service_url(URL, "+33140000102")  # the line UDP_x gives the phone
    service_rows += [service_row(U3, "Poste 2102", line_url)]
    subs += [sub_row(U3, "UDP_x", tkclass="254", url=line_url)]

    async def fake_load(axl):
        return build_services(service_rows, subs, now=0)

    monkeypatch.setattr(cli, "load_services", fake_load)
    assert run(cli.cmd_phone, cfg, ctx, name=PHONE) == 0
    out = capsys.readouterr().out
    assert "(through Extension Mobility profile UDP_x), subscription check on" in out
    rows_of = {line.split()[0]: line for line in out.splitlines() if line.startswith("  ")}
    assert rows_of[allowed].endswith("yes (subscribed)") and rows_of[other].endswith("  no")
    # The line directories, with what CUCM's subscriptions (read for the additional ones) say of them.
    assert rows_of["+33140000102"].endswith("0 contacts  listed by CUCM: yes (subscribed)")
    cfg = dataclasses.replace(cfg, phones=dataclasses.replace(cfg.phones, check_subscriptions=False))
    _, ctx = make(tmp_path)
    assert run(cli.cmd_phone, cfg, ctx, name=PHONE) == 0
    rows_of = {line.split()[0]: line for line in capsys.readouterr().out.splitlines() if line.startswith("  ")}
    assert rows_of[other].endswith("yes (check off; listed by CUCM: no)")


def test_check_says_whether_the_subscription_check_is_on_and_if_urls_are_too_long(tmp_path):
    from tests.test_cli import make

    cfg, _ = make(tmp_path)
    assert cli.subscription_check_line(cfg).startswith("subscription check on")
    off = dataclasses.replace(cfg, phones=dataclasses.replace(cfg.phones, check_subscriptions=False))
    assert cli.subscription_check_line(off).startswith("WARNING: subscription check off")
    assert cli.phone_url_warning(cfg) is None
    long = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, phone_base_url="http://" + "x" * 150 + "/p"))
    assert "7900 phones cut URLs over 256" in cli.phone_url_warning(long)


def test_logins_read_while_the_inventory_loads_win_over_its_older_ones(state):  # noqa: F811
    """The inventory reads the logins first, then the profiles' lines: it is stamped when it read them."""
    key = shared(state)
    em_at = time.time() - 30
    state.inventory = build_inventory(ROWS, CONTROLLED_ROWS, "FR", now=time.time() + 5, em_read_at=em_at)
    state._em_logins, state._em_logins_at = {PHONE: "UDP_dlee"}, em_at + 10  # read during that load
    state._em_logins_seq = state._next_epoch()
    state._inventory_epoch = state._em_logins_seq - 1  # the load began before that read
    publish(state, key, profiles=["UDP_dlee"])
    assert title(state, key) == "Urgences"


def test_an_additional_directory_is_not_held_up_by_the_line_gates_read_of_the_logins(state):  # noqa: F811
    """A hot-desk phone: logins read since the inventory say UDP_dlee is on it, and CUCM cannot be
    read now. Its additional directory still follows the subscriptions as last read (the line gate's
    re-read is for the lines, not for this)."""
    from ciscopdm.cucm import soap

    key = shared(state)
    state.inventory = build_inventory(ROWS, CONTROLLED_ROWS, "FR", (), now=time.time() - 100)
    state.axl = SubscriptionsAxl(key)
    state.axl.profiles, state.axl.logins = ("UDP_dlee",), soap.CucmError("CUCM down")
    publish(state, key, profiles=["UDP_dlee"])
    state._em_logins, state._em_logins_seq = {PHONE: "UDP_dlee"}, state._next_epoch()
    state._em_logins_mono = time.monotonic() - 10  # old enough for the line gate to read again
    assert title(state, key) == "Urgences"
