from voicepdm.cucm.inventory import CONTROLLED_SQL, DEVICE_SQL, EM_SQL, build_inventory


def row(device, owner=None, index=None, dn=None, part=None, mask=None, model="Cisco 8845"):
    return {
        "devicename": device,
        "devdesc": f"desc {device}",
        "modelname": model,
        "ownerid": owner,
        "lineindex": None if index is None else str(index),
        "dnpattern": dn,
        "partname": part,
        "e164mask": mask,
        "linelabel": None,
    }


def em_row(device, user, index=None, dn=None, mask=None, profile="UDP_x"):
    return {
        "devicename": device,
        "emuser": user,
        "profilename": profile,
        "lineindex": None if index is None else str(index),
        "dnpattern": dn,
        "partname": "PT_30A",
        "e164mask": mask,
        "linelabel": None,
    }


DEVICE_ROWS = [
    # Gabriel's desk phone: personal line + shared function line
    row("SEP000000000001", "gbernard", 1, "2101", "PT_30A", "+33140000101"),
    row("SEP000000000001", "gbernard", 2, "2900", "PT_30A", "+33140000900"),
    # David's phone: same function line (shared) + his own line, wildcard mask
    row("SEP000000000002", "dlee", 1, "2102", "PT_30A", "+331400001XX"),
    row("SEP000000000002", "dlee", 2, "2900", "PT_30A", "+33140000900"),
    # An intercom appearance: the numplan join gives no DN, so it is skipped
    row("SEP000000000002", "dlee", 3, None, None, None),
    # A phone with no owner and a line without mask
    row("SEP000000000003", None, 1, "5001", "PT_OTHER", None),
    # A phone with no lines at all
    row("SEP000000000004", None),
    # Same DN on another phone with a different mask: a configuration problem
    row("SEP000000000005", "x", 1, "2101", "PT_30A", "+33140000999"),
    # A Jabber device: CUCM keeps the mixed-case name
    row("CSFgbernard", "gbernard", 1, "2101", "PT_30A", "+33140000101", model="Cisco Unified Client Services Framework"),
]

CONTROLLED_ROWS = [
    {"userid": "GBernard", "devicename": "SEP000000000003"},
]


def make(em_rows=()):
    return build_inventory(DEVICE_ROWS, CONTROLLED_ROWS, "FR", em_rows, now=0)


def test_queries_have_paging_and_order():
    for sql in (DEVICE_SQL, CONTROLLED_SQL, EM_SQL):
        assert "SELECT {paging} " in sql and "ORDER BY" in sql
    assert "d.tkmodel NOT IN (72, 645)" in DEVICE_SQL  # no CTI ports or device templates
    assert "n.tkpatternusage = 2" in DEVICE_SQL  # directory numbers only, no intercom


def test_devices_and_lines():
    inv = make()
    assert "SEP000000000004" in inv.devices and "CSFGBERNARD" in inv.devices  # keyed in upper case
    assert inv.device("csfgbernard").name == "CSFgbernard"  # CUCM spelling kept
    d2 = inv.device("sep000000000002")
    assert [line.e164 for line in d2.lines] == ["+33140000102", "+33140000900"]  # intercom skipped
    assert inv.device("SEP000000000004").lines == ()
    assert inv.device("SEP000000000003").lines[0].e164 is None


def test_ownership_modes():
    inv = make()
    names = lambda devs: [d.name for d in devs]  # noqa: E731
    assert names(inv.devices_of("gbernard", "owner")) == ["CSFgbernard", "SEP000000000001"]
    assert names(inv.devices_of("GBERNARD", "controlled")) == ["SEP000000000003"]  # case-insensitive
    assert names(inv.devices_of("gbernard", "both")) == ["CSFgbernard", "SEP000000000001", "SEP000000000003"]


def test_numbers_and_appearances():
    inv = make()
    assert set(inv.numbers_of("gbernard")) == {"+33140000101", "+33140000900"}
    shared = inv.appearances("+33140000900")
    assert sorted((d.name, line.index) for d, line in shared) == [("SEP000000000001", 2), ("SEP000000000002", 2)]
    assert inv.appearances("+33999999999") == []


def test_users_of_device():
    inv = make()
    assert inv.users_of_device("SEP000000000001") == {"gbernard"}
    assert inv.users_of_device("SEP000000000003", "both") == {"gbernard"}
    assert inv.users_of_device("SEP000000000003", "owner") == set()
    assert inv.users_of_device("SEP999999999999") == set()


def test_extension_mobility_login_takes_over_the_phone():
    # dlee logs in on Gabriel's desk phone with his profile (one line: 2102)
    inv = make([em_row("SEP000000000001", "dlee", 1, "2102", "+331400001XX")])
    d1 = inv.device("SEP000000000001")
    assert d1.em_user == "dlee" and [line.e164 for line in d1.lines] == ["+33140000102"]
    assert inv.users_of_device("SEP000000000001") == {"dlee"}
    assert "SEP000000000001" not in [d.name for d in inv.devices_of("gbernard")]
    assert "SEP000000000001" in [d.name for d in inv.devices_of("dlee")]
    # Gabriel's number is no longer on that phone, only on his Jabber device
    assert [d.name for d, _ in inv.appearances("+33140000101")] == ["CSFgbernard"]


def test_problems():
    problems = make().problems()
    text = "\n".join(problems)
    assert "SEP000000000004: no user" in text
    assert "SEP000000000003 line 1 (5001): no +E.164 number, no External Phone Number Mask" in text
    assert "DN 2101 in PT_30A has different numbers" in text
    assert "SEP000000000003: no user" not in text  # controlled by gbernard


def test_notes_are_reported_as_problems():
    inv = build_inventory(DEVICE_ROWS, CONTROLLED_ROWS, "FR", notes=["EM not read"], now=0)
    assert inv.problems()[0] == "EM not read"


# A cluster's User Locales: English and French installed, the enterprise parameter Default User
# Locale French, no phone with a locale of its own (nor its Common Device Configuration).
USER_LOCALE_ROWS = [{"enum": "1", "languagecode": "en_US"}, {"enum": "2", "languagecode": "fr_FR"}]
DEFAULT_LOCALE_ROWS = [{"paramvalue": "2"}]


class FakeAxl:
    def __init__(self, em_error=None, locale_errors=None):
        self.em_error = em_error
        # A table the query names (typeuserlocale, processconfig, commondeviceconfig) -> CUCM's error.
        self.locale_errors = locale_errors or {}
        self.locale_rows = []  # PHONE_LOCALES_SQL's rows
        self.user_locale_rows = USER_LOCALE_ROWS

    async def sql_all(self, query, page_size=2000, *, key=None):
        for table, error in self.locale_errors.items():
            if table in query:
                raise error
        if "productsupportsfeature" in query or "PhoneServiceDisplay" in query or "commonphoneconfig" in query:
            return []  # the line services' and Services Provisioning's reads (test_lineservices.py)
        if "extensionmobilitydynamic" in query:
            if self.em_error:
                raise self.em_error
            return [em_row("SEP000000000001", "dlee", 1, "2102", "+331400001XX")]
        if "enduserdevicemap" in query:
            return CONTROLLED_ROWS
        if "tkclass = 254" in query:
            return []  # no device profiles
        if "typeuserlocale" in query:
            return self.user_locale_rows
        if "processconfig" in query:
            return DEFAULT_LOCALE_ROWS
        if "commondeviceconfig" in query:
            return self.locale_rows
        return DEVICE_ROWS


def test_load_inventory_falls_back_only_when_cucm_rejects_the_em_query():
    import asyncio

    import pytest

    from voicepdm.cucm import soap
    from voicepdm.cucm.inventory import load_inventory

    inv = asyncio.run(load_inventory(FakeAxl(), "FR"))
    assert inv.device("SEP000000000001").em_user == "dlee" and inv.notes == ()

    inv = asyncio.run(load_inventory(FakeAxl(soap.CucmFault("Column (fkdevice_currentloginprofile) not found")), "FR"))
    assert inv.device("SEP000000000001").em_user is None
    assert "Extension Mobility logins could not be read" in inv.notes[0]

    with pytest.raises(soap.CucmRateLimited):  # a passing problem must not drop EM silently
        asyncio.run(load_inventory(FakeAxl(soap.CucmRateLimited("throttled")), "FR"))


def test_lookups_stay_fast_on_a_large_cluster():
    import time

    rows = [row(f"SEP{i:012X}", f"user{i % 15000}", 1, str(10000 + i), "PT", None) for i in range(20000)]
    ctrl = [{"userid": f"user{i}", "devicename": f"SEP{i:012X}"} for i in range(15000)]
    inv = build_inventory(rows, ctrl, "FR", now=0)
    start = time.perf_counter()
    for i in range(200):
        inv.devices_of(f"user{i}")
    inv.problems()
    assert time.perf_counter() - start < 5  # was about 17 s for one devices_of() call before indexing
