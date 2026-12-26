import asyncio
import ipaddress

from voicepdm.cucm.registrations import RegistrationCache, Verdict, shared_ips
from voicepdm.cucm.risport import Registration, Selection
from voicepdm.net import parse_ip

INVENTORY = ["SEPA", "SEPB", "SEPC", "CSFjdoe"]


class FakeRis:
    def __init__(self, data):
        self.data = data  # name -> Registration
        self.calls = []
        self.fail = False
        self.incomplete = False
        self.gate = None  # asyncio.Event to hold a query open

    async def select(self, names):
        names = list(names)
        self.calls.append(names)
        snapshot = {n.upper(): self.data[n] for n in names if n in self.data}
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("RisPort down")
        if self.incomplete:
            return Selection(devices=snapshot, complete=False, problems=["sub2 (NodeNotResponding)"])
        return Selection(devices=snapshot)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def reg(name, ip="10.1.1.1", status="Registered", ts=1):
    return Registration(name=name, status=status, ips=(ip,), node="pub", timestamp=ts)


def setup(data=None, **kw):
    if data is None:
        data = {
            "SEPA": reg("SEPA", "10.1.1.1"),
            "SEPB": reg("SEPB", "10.1.1.2", status="UnRegistered"),
            "CSFjdoe": reg("CSFjdoe", "10.1.1.3"),
        }
    ris = FakeRis(data)
    clock = Clock()
    cache = RegistrationCache(ris, clock=clock, max_age=300, on_demand_interval=10, per_ip_interval=60, **kw)
    asyncio.run(cache.refresh(INVENTORY))
    ris.calls.clear()
    return cache, ris, clock


def verify(cache, name, ip):
    return asyncio.run(cache.verify(name, ip))


def test_matching_ip_is_accepted_without_query():
    cache, ris, _ = setup()
    assert verify(cache, "sepa", "10.1.1.1") is Verdict.OK
    assert verify(cache, "SEPA", "::ffff:10.1.1.1") is Verdict.OK  # IPv4-mapped IPv6
    assert ris.calls == []


def test_partially_registered_is_accepted():
    cache, _, _ = setup({"SEPA": reg("SEPA", status="PartiallyRegistered")})
    assert verify(cache, "SEPA", "10.1.1.1") is Verdict.OK


def test_mismatch_requery_limits():
    cache, ris, clock = setup()
    # Right after the bulk refresh, the data is fresh: no re-query.
    assert verify(cache, "SEPA", "10.9.9.9") is Verdict.IP_MISMATCH
    assert ris.calls == []
    # The phone moved; 11 s later one re-query is allowed and finds the new IP.
    ris.data["SEPA"] = reg("SEPA", ip="10.9.9.9")
    clock.now += 11
    assert verify(cache, "SEPA", "10.9.9.9") is Verdict.OK
    assert ris.calls == [["SEPA"]]


def test_global_and_per_ip_limits():
    cache, ris, clock = setup()
    clock.now += 11
    assert verify(cache, "SEPA", "10.9.9.9") is Verdict.IP_MISMATCH  # query 1
    clock.now += 5
    assert verify(cache, "CSFJDOE", "10.8.8.8") is Verdict.IP_MISMATCH  # global slot busy: no query
    assert len(ris.calls) == 1
    clock.now += 6
    assert verify(cache, "CSFJDOE", "10.9.9.9") is Verdict.IP_MISMATCH  # same source IP within 60 s: no query
    assert len(ris.calls) == 1
    assert verify(cache, "CSFJDOE", "10.8.8.8") is Verdict.IP_MISMATCH  # other IP, slot free: query 2
    assert ris.calls[1] == ["CSFjdoe"]  # CUCM's spelling is sent


def test_names_outside_the_inventory_never_cost_a_query():
    cache, ris, clock = setup()
    for i in range(5):
        clock.now += 11
        assert verify(cache, f"SEPFAKE{i}", "203.0.113.5") is Verdict.UNKNOWN_DEVICE
    assert ris.calls == []


def test_mixed_case_device_survives_an_on_demand_query():
    cache, ris, clock = setup()
    ris.data["CSFjdoe"] = reg("CSFjdoe", ip="10.7.7.7")
    clock.now += 11
    assert verify(cache, "CSFJDOE", "10.7.7.7") is Verdict.OK
    assert cache.get("csfjdoe").ips == ("10.7.7.7",)


def test_not_registered_and_unknown():
    cache, _, clock = setup()
    assert verify(cache, "SEPB", "10.1.1.2") is Verdict.NOT_REGISTERED
    clock.now += 11
    assert verify(cache, "SEPC", "10.1.1.1") is Verdict.UNKNOWN_DEVICE  # in AXL, unknown to RisPort


def test_old_data_is_refused_when_risport_is_down():
    cache, ris, clock = setup()
    ris.fail = True
    clock.now += 299
    assert verify(cache, "SEPA", "10.1.1.1") is Verdict.OK  # last known data still usable
    clock.now += 2
    assert verify(cache, "SEPA", "10.1.1.1") is Verdict.NO_DATA


def test_shared_ip_proves_nothing():
    data = {"SEPA": reg("SEPA", "192.0.2.10"), "CSFjdoe": reg("CSFjdoe", "192.0.2.10")}
    cache, _, _ = setup(data)
    assert verify(cache, "SEPA", "192.0.2.10") is Verdict.SHARED_IP
    assert cache.shared_ips() == {ipaddress.ip_address("192.0.2.10"): ["CSFjdoe", "SEPA"]}
    assert shared_ips(data.values()) == {"192.0.2.10": ["CSFjdoe", "SEPA"]}


def test_mra_reject():
    cache, ris, _ = setup(expressway_ips=[ipaddress.ip_address("192.0.2.10")])
    assert verify(cache, "SEPA", "192.0.2.10") is Verdict.MRA_REJECTED
    assert not Verdict.MRA_REJECTED.allowed and ris.calls == []


def test_mra_trust_only_for_phones_registered_through_expressway():
    expressway = [ipaddress.ip_address("192.0.2.10")]
    data = {"SEPA": reg("SEPA", "10.1.1.1"), "CSFjdoe": reg("CSFjdoe", "192.0.2.10")}
    cache, _, _ = setup(data, expressway_ips=expressway, mra_policy="trust")
    assert verify(cache, "CSFjdoe", "192.0.2.10") is Verdict.MRA_TRUSTED
    assert verify(cache, "SEPA", "192.0.2.10") is Verdict.IP_MISMATCH  # desk phone on the LAN
    assert verify(cache, "SEPFAKE", "192.0.2.10") is Verdict.UNKNOWN_DEVICE


def test_concurrent_requests_share_one_query():
    cache, ris, clock = setup()
    ris.data["SEPA"] = reg("SEPA", ip="10.2.2.2")
    clock.now += 11

    async def go():
        return await asyncio.gather(*(cache.verify("SEPA", "10.2.2.2") for _ in range(5)))

    assert asyncio.run(go()) == [Verdict.OK] * 5
    assert ris.calls == [["SEPA"]]


def test_bulk_refresh_keeps_newer_on_demand_answer():
    cache, ris, clock = setup()

    async def sequence():
        gate = asyncio.Event()
        ris.gate = gate
        bulk = asyncio.ensure_future(cache.refresh(INVENTORY))
        await asyncio.sleep(0)  # the bulk query has its snapshot (SEPA at 10.1.1.1) and waits
        ris.gate = None
        ris.data["SEPA"] = reg("SEPA", ip="10.2.2.2")  # the phone moves meanwhile
        clock.now += 11
        first = await cache.verify("SEPA", "10.2.2.2")  # an on-demand query sees the move
        gate.set()
        await bulk  # the bulk answer is older and must not undo it
        second = await cache.verify("SEPA", "10.2.2.2")
        return first, second

    assert asyncio.run(sequence()) == (Verdict.OK, Verdict.OK)


def test_partial_bulk_refresh_keeps_older_entries():
    cache, ris, clock = setup()
    del ris.data["SEPA"]  # SEPA's node does not answer
    ris.incomplete = True
    clock.now += 60
    asyncio.run(cache.refresh(INVENTORY))
    assert cache.get("SEPA") is not None
    assert verify(cache, "SEPA", "10.1.1.1") is Verdict.OK
    clock.now += 250  # older than max_age (300 s since its last answer)
    ris.fail = True
    assert verify(cache, "SEPA", "10.1.1.1") is Verdict.NO_DATA


def test_parse_ip():
    assert parse_ip("fe80::1%eth0") == ipaddress.ip_address("fe80::1")
    assert parse_ip("not an ip") is None
    assert parse_ip(None) is None


def test_expired_entry_does_not_block_the_new_holder_of_its_ip():
    # SEPC's node stops answering; SEPC is unplugged and SEPA later gets its IP.
    data = {"SEPA": reg("SEPA", "10.1.1.1"), "SEPC": reg("SEPC", "10.0.0.5")}
    cache, ris, clock = setup(data)
    del ris.data["SEPC"]
    ris.data["SEPA"] = reg("SEPA", "10.0.0.5", ts=2)
    ris.incomplete = True
    clock.now += 301  # SEPC's last answer is now older than max_age
    asyncio.run(cache.refresh(INVENTORY))
    assert verify(cache, "SEPA", "10.0.0.5") is Verdict.OK
    assert cache.shared_ips() == {}


def test_partial_answer_does_not_bring_back_an_old_unregistered_record():
    cache, ris, clock = setup({"SEPA": reg("SEPA", "10.1.1.1", ts=2000)})
    ris.data["SEPA"] = reg("SEPA", "10.1.1.1", status="UnRegistered", ts=1000)  # stale record, other node
    ris.incomplete = True
    clock.now += 60
    asyncio.run(cache.refresh(INVENTORY))
    assert verify(cache, "SEPA", "10.1.1.1") is Verdict.OK


def test_slow_on_demand_answer_does_not_undo_a_newer_bulk_refresh():
    cache, ris, clock = setup()

    async def sequence():
        clock.now += 11
        gate = asyncio.Event()
        ris.gate = gate
        on_demand = asyncio.ensure_future(cache.verify("SEPA", "10.2.2.2"))  # snapshot: old IP
        await asyncio.sleep(0)
        ris.gate = None
        ris.data["SEPA"] = reg("SEPA", ip="10.2.2.2")  # the phone moves
        clock.now += 1
        await cache.refresh(INVENTORY)  # newer bulk answer: new IP
        gate.set()
        await on_demand  # the old answer arrives last
        return await cache.verify("SEPA", "10.2.2.2"), await cache.verify("SEPA", "10.1.1.1")

    assert asyncio.run(sequence()) == (Verdict.OK, Verdict.IP_MISMATCH)


def test_phones_waiting_for_the_slot_join_the_next_query():
    cache, ris, clock = setup()
    clock.now += 11
    assert verify(cache, "SEPC", "10.5.5.5") is Verdict.UNKNOWN_DEVICE  # takes the slot
    ris.data["SEPA"] = reg("SEPA", ip="10.2.2.2")
    clock.now += 1
    assert verify(cache, "SEPA", "10.2.2.2") is Verdict.IP_MISMATCH  # slot busy: queued
    ris.data["CSFjdoe"] = reg("CSFjdoe", ip="10.3.3.3")
    clock.now += 10
    assert verify(cache, "CSFJDOE", "10.3.3.3") is Verdict.OK  # next query carries SEPA too
    assert sorted(ris.calls[-1]) == ["CSFjdoe", "SEPA"]
    assert verify(cache, "SEPA", "10.2.2.2") is Verdict.OK  # no new query needed
    assert len(ris.calls) == 2


def test_a_slow_risport_does_not_hold_the_phone_request():
    cache, ris, clock = setup()
    cache._request_wait = 0.05

    async def sequence():
        ris.gate = asyncio.Event()  # RisPort does not answer
        clock.now += 11
        verdict = await cache.verify("SEPA", "10.2.2.2")  # gives up after 50 ms
        ris.data["SEPA"] = reg("SEPA", ip="10.2.2.2")
        ris.gate.set()  # the query goes on in the background and its answer is kept
        await asyncio.sleep(0.01)
        return verdict, cache.get("SEPA")

    verdict, entry = asyncio.run(sequence())
    assert verdict is Verdict.IP_MISMATCH
    assert entry.ips == ("10.1.1.1",) or entry.ips == ("10.2.2.2",)


def test_registered_within_tells_whether_the_last_answer_showed_the_phone_registered_lately():
    """What the line services job asks before writing a phone RisPort shows not registered
    ("RisPort contradicts itself")."""
    cache, ris, clock = setup()
    assert cache.registered_within("sepa", 300)  # registered, read just now
    assert not cache.registered_within("SEPB", 300)  # read just now, not registered
    assert not cache.registered_within("SEPC", 300)  # never seen
    clock.now += 301
    assert not cache.registered_within("SEPA", 300)  # registered, but read too long ago
    assert cache.registered_within("SEPA", 400)
