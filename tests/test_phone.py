import dataclasses
import logging
import time
from pathlib import Path

import pytest
from defusedxml import ElementTree as ET
from starlette.testclient import TestClient

from ciscopdm import config
from ciscopdm.cli import longest_phone_url
from ciscopdm.contacts import Contact
from ciscopdm.cucm.registrations import Verdict
from ciscopdm.phone import xml
from ciscopdm.phone.index import build_index
from ciscopdm.phone.texts import TEXTS
from ciscopdm.phone.views import EXPIRED
from ciscopdm.server import State, create_app
from ciscopdm.store import Store
from tests.conftest import SHARED
from tests.test_access import INV
from tests.test_cli import EXAMPLE_SETTINGS

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
BASE = "http://svc.example.net/pdm"
OWN = "/phone/dir?name=SEP000000000001&d=33140000101"  # a directory of the phone's own line 1 (Bureau)


class FakeRegistrations:
    def __init__(self):
        self.allowed = {("SEP000000000001", "10.1.1.1"), ("SEP000000000002", "10.1.1.2")}

    async def verify(self, name, ip):
        return Verdict.OK if (name.upper(), ip) in self.allowed else Verdict.IP_MISMATCH


def contacts(n):
    return [Contact(f"Contact {i:03d}", f"+3361234{i:04d}", True) for i in range(n)]


def index(dial_format="e164"):
    return build_index(
        {"+33140000101": "Bureau", "+33140000102": "Poste 2102", "+33140000900": "Accueil"},
        {
            "+33140000101": contacts(40)
            + [
                Contact("Élodie Martin", "+33123456789", True, "work"),
                Contact("Élodie Martin", "+33612345678", True, "mobile"),
                Contact("Accueil & <Standard>", "2101", False),
                Contact("Jean-Pierre D'Arc", "+33144444444", True),
            ],
            "+33140000900": [Contact("Plombier", "+33472000000", True)],  # the line both phones share
        },
        dial_format=dial_format,
        outside_prefix="0",
        region="FR",
        version=1,
    )


def make_state(tmp_path, socket=False, **more):
    """The test inventories have no User Locales: their phones show the Default Screen
    Language, French here, so that the tests written before keep checking today's French
    screens (tests/test_phone_language.py tries the User Locales)."""
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    cfg = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, listen_socket="/run/cisco-pdm/http.sock" if socket else ""),
                              phones=dataclasses.replace(cfg.phones, language="fr"))
    store = Store(tmp_path / "db")
    store.keep_shared_settings(SHARED.dump())  # as cisco-apps gave them last time
    s = State(cfg, store=store, registrations=FakeRegistrations(), **more)
    s.inventory = INV
    s.registrations_loaded = True
    s.index = index()
    return s


@pytest.fixture
def state(tmp_path):
    s = make_state(tmp_path)
    yield s
    s.store.close()


def fetch(state, path, ip="10.1.1.1", peer="127.0.0.1", forwarded=None):
    client = TestClient(create_app(state, run_jobs=False), client=(peer, 5000))
    headers = {"X-Forwarded-For": forwarded if forwarded is not None else ip} if peer == "127.0.0.1" else {}
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/xml; charset=utf-8"
    assert response.text.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    return response


def get(state, path, **kw):
    return ET.fromstring(fetch(state, path, **kw).content)


def keys(root):
    return [(k.find("Name").text, k.find("URL").text, int(k.find("Position").text)) for k in root.iter("SoftKeyItem")]


def test_the_old_menu_address_is_gone(state):
    """Each directory is a CUCM IP Phone Service of its own: there is no menu of them any more."""
    client = TestClient(create_app(state, run_jobs=False), client=("127.0.0.1", 5000))
    for path in ("/phone/menu?name=SEP000000000001", "/phone/menu?name=SEP000000000001&all=1"):
        response = client.get(path, headers={"X-Forwarded-For": "10.1.1.1"})
        assert response.status_code == 404 and response.text == "Not Found"


def test_entry_page_is_stacked_and_later_pages_are_not(state):
    first = fetch(state, "/phone/dir?name=SEP000000000001&d=33140000101")
    assert "expires" not in first.headers  # Retour from later pages comes back here
    root = ET.fromstring(first.content)
    assert root.find("Title").text == "Bureau" and root.find("Prompt").text == "Page 1/2"
    entries = [e.find("Name").text for e in root.iter("DirectoryEntry")]
    assert len(entries) == 32 and entries[0] == "Accueil & <Standard>"  # escaped on the wire
    assert keys(root) == [
        ("Appeler", "SoftKey:Dial", 1),
        ("Suivant", f"{BASE}/phone/dir?name=SEP000000000001&d=33140000101&p=2", 2),
        ("Retour", "SoftKey:Exit", 4),  # within the 4 softkeys the 8845 shows at once
        ("Recherch", f"{BASE}/phone/search?name=SEP000000000001&d=33140000101", 5),
        ("Modifier", "SoftKey:EditDial", 6),
    ]

    second = fetch(state, "/phone/dir?name=SEP000000000001&d=33140000101&p=2")
    assert second.headers["expires"] == EXPIRED and "2000" in EXPIRED  # after 1970, as 8800 phones require
    root = ET.fromstring(second.content)
    assert root.find("Prompt").text == "Page 2/2"
    assert len(list(root.iter("DirectoryEntry"))) == 44 - 32
    assert [(name, pos) for name, _, pos in keys(root)] == [
        ("Appeler", 1), ("Précéd.", 3), ("Retour", 4), ("Recherch", 5), ("Modifier", 6)
    ]  # fmt: skip


def test_same_person_with_two_numbers_gets_a_suffix(state):
    response = fetch(state, "/phone/dir?name=SEP000000000001&d=33140000101&q=elodie")
    assert response.headers["expires"] == EXPIRED
    root = ET.fromstring(response.content)
    entries = {(e.find("Name").text, e.find("Telephone").text) for e in root.iter("DirectoryEntry")}
    assert entries == {("Élodie Martin (mob)", "+33612345678"), ("Élodie Martin (pro)", "+33123456789")}
    assert root.find("Prompt").text == "2 résultats"


@pytest.mark.parametrize(
    "query", ["q=pierre", "q=arc", "q=darc", "q=jeanpierre", "q=jean-pierre", "n=0144444444", "n=00144444444", "n=0033144"]
)
def test_search_by_name_part_or_number_as_dialed(state, query):
    root = get(state, f"/phone/dir?name=SEP000000000001&d=33140000101&{query}")
    assert [e.find("Name").text for e in root.iter("DirectoryEntry")] == ["Jean-Pierre D'Arc"]


def test_search_without_result(state):
    root = get(state, "/phone/dir?name=SEP000000000001&d=33140000101&q=zzz")
    assert root.tag == "CiscoIPPhoneText" and "zzz" in root.find("Text").text


def test_search_form_has_a_name_and_a_number_field(state):
    response = fetch(state, "/phone/search?name=SEP000000000001&d=33140000101")
    assert response.headers["expires"] == EXPIRED
    root = ET.fromstring(response.content)
    assert root.tag == "CiscoIPPhoneInput"
    assert root.find("URL").text == f"{BASE}/phone/dir?name=SEP000000000001&d=33140000101"
    fields = [(i.find("QueryStringParam").text, i.find("InputFlags").text) for i in root.iter("InputItem")]
    assert fields == [("q", "A"), ("n", "T")]


@pytest.mark.parametrize(
    "path",
    [
        "/phone/dir?name=SEP000000000001&d=33140000102",  # David's line: not Gabriel's directory
        "/phone/dir?name=SEP000000000001&d=abc",
        "/phone/search?name=SEP000000000001&d=33999999999",  # a number on none of his phones
        "/phone/dir?name=CSFgbernard&d=33140000101",  # Jabber devices may not use the phone screens
        "/phone/dir?name=SEP%3Cx%3E&d=33140000101",
    ],
)
def test_refusals(state, path):
    root = get(state, path)
    assert root.tag == "CiscoIPPhoneText" and root.find("Title").text == "Accès refusé"


def test_spoofing_attempts_are_refused(state, caplog):
    caplog.set_level(logging.WARNING)
    # A client on 10.9.9.9 adds a forged X-Forwarded-For; Apache appends its real address.
    root = get(state, "/phone/dir?name=SEP000000000001&d=33140000101", forwarded="10.1.1.1, 10.9.9.9")
    assert root.find("Title").text == "Accès refusé"
    assert "ip-mismatch" in caplog.text and "ip-mismatch" not in ET.tostring(root, encoding="unicode")
    # A program on the server itself going through Apache: the last hop is 127.0.0.1.
    root = get(state, "/phone/dir?name=SEP000000000001&d=33140000101", forwarded="10.1.1.1, 127.0.0.1")
    assert root.find("Title").text == "Accès refusé"


def test_direct_tcp_connection_uses_the_peer(state):
    assert get(state, OWN, peer="10.1.1.1").tag == "CiscoIPPhoneDirectory"
    assert get(state, OWN, peer="10.9.9.9").find("Title").text == "Accès refusé"


def test_unix_socket_mode_trusts_only_the_last_forwarded_address(tmp_path):
    state = make_state(tmp_path, socket=True)
    try:
        # On a socket the peer is meaningless; X-Forwarded-For (from Apache) decides.
        assert get(state, OWN, peer="10.9.9.9").find("Title").text == "Accès refusé"
        assert get(state, OWN, forwarded="10.1.1.1").tag == "CiscoIPPhoneDirectory"
    finally:
        state.store.close()


def test_not_ready_states_say_so(state):
    state.registrations_loaded = False
    assert get(state, OWN).find("Title").text == "Service indisponible"
    state.registrations_loaded = True
    assert get(state, OWN).tag == "CiscoIPPhoneDirectory"
    state.inventory = None
    assert get(state, OWN).find("Title").text == "Service indisponible"


def test_long_names_keep_their_suffix():
    long_name = "Marie-Christine Dupont-Delacroix"  # 32 characters
    idx = build_index(
        {},
        {"+33140000101": [Contact(long_name, "+33612345678", True, "mobile"), Contact(long_name, "+33123456789", True, "work")]},
        dial_format="e164", outside_prefix="0", region="FR", version=1,
    )  # fmt: skip
    names = sorted(e.shown({"mobile": "mob", "work": "pro"}) for e in idx.list("+33140000101"))
    assert all(len(n) <= 32 for n in names) and names[0].endswith("(mob)") and names[1].endswith("(pro)")


def test_79xx_limits():
    keys = [xml.SoftKey("k", "SoftKey:Exit", 9)]
    with pytest.raises(ValueError):
        xml.text("t", "", "m", keys)
    assert "“" not in TEXTS["en"]["no_result"] and "”" not in TEXTS["en"]["no_result"]
    assert len(longest_phone_url("http://dir-host.site.example.net/pdm")) <= xml.MAX_URL
    assert len(longest_phone_url("http://" + "x" * 150 + "/pdm")) > xml.MAX_URL


def test_xml_escaping_and_limits():
    out = xml.directory(
        "T" * 40, "p", [("A & B \x07<x>", "+33123456789")], [xml.SoftKey("Very long softkey name", "SoftKey:Exit")]
    )
    root = ET.fromstring(out.encode())
    assert root.find("Title").text == "T" * 32
    assert root.find("DirectoryEntry/Name").text == "A & B <x>"  # control character removed
    assert root.find("SoftKeyItem/Name").text == "Very long so"
    assert "&apos;" in xml.esc("l'appel") and "&quot;" in xml.esc('"x"')
    with pytest.raises(ValueError):
        xml.directory("t", "p", [("a", "1")] * 33, [])
    with pytest.raises(ValueError):
        xml.text("t", "p", "m", [xml.SoftKey("a", "SoftKey:Exit", 2), xml.SoftKey("b", "SoftKey:Exit", 2)])


def test_prefix_dialling(state):
    state.index = index(dial_format="prefix")
    root = get(state, "/phone/dir?name=SEP000000000001&d=33140000900")
    assert [e.find("Telephone").text for e in root.iter("DirectoryEntry")] == ["00472000000"]


def test_health(state):
    data = TestClient(create_app(state, run_jobs=False)).get("/health").json()
    assert data["ready"] is True and data["phones"] == len(INV.devices)
    state.registrations_loaded = False
    assert TestClient(create_app(state, run_jobs=False)).get("/health").status_code == 503


def test_empty_search_submission_is_not_stacked(state):
    response = fetch(state, "/phone/dir?name=SEP000000000001&d=33140000101&q=&n=")
    assert response.headers["expires"] == EXPIRED


def test_text_pages_put_their_keys_first(state):
    root = get(state, "/phone/dir?name=SEP000000000001&d=33140000101&q=zzz")
    assert [(name, pos) for name, _, pos in keys(root)] == [("Recherch", 1), ("Retour", 2)]


def test_short_digit_search_is_not_loosened():
    idx = build_index(
        {},
        {"+33140000101": [Contact("Mobile", "+33612345678", True), Contact("Paris", "+33146123456", True)]},
        dial_format="e164", outside_prefix="0", region="FR", version=1,
    )  # fmt: skip
    assert [e.name for e in idx.search("+33140000101", "0612")] == ["Mobile"]  # not "Paris" (01 46 12 34 56)


def test_a_line_directory_opens_only_on_a_phone_with_that_line_even_empty(state):
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000101").tag == "CiscoIPPhoneDirectory"
    # dlee's line (on SEP…02, not on this phone): refused
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Accès refusé"
    # SEP…02's own line without contacts: its CUCM service lists it all the same, and it opens empty
    # rather than refused
    own = get(state, "/phone/dir?name=SEP000000000002&d=33140000102", ip="10.1.1.2")
    assert own.tag == "CiscoIPPhoneText" and own.find("Title").text == "Poste 2102"
    assert own.find("Text").text == "Ce répertoire est vide."


def test_a_line_directory_emptied_while_its_phone_shows_it_opens_empty_not_refused(state, caplog):
    """An admin empties a line's directory while a phone shows it: the phone's next page is the empty
    directory, and the log says so (moved here with the personal directories' removal)."""
    store = state.store
    line = store.add_source("+33140000102", "manual", "x", contacts=[Contact("Ligne", "+33140000999", True)])
    state.index = state._build_index()
    assert get(state, "/phone/dir?name=SEP000000000002&d=33140000102", ip="10.1.1.2").tag == "CiscoIPPhoneDirectory"
    store.remove_source(line)
    state.index = state._build_index()
    with caplog.at_level(logging.INFO):
        page = get(state, "/phone/dir?name=SEP000000000002&d=33140000102&p=2", ip="10.1.1.2")
    assert page.find("Text").text == "Ce répertoire est vide." and page.find("Prompt").text == "Aucun contact"
    assert "opened the directory of its line +33140000102, which has no contacts now" in caplog.text
    # A line of another phone, or a number with no directory, stays refused.
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Accès refusé"
    assert get(state, "/phone/dir?name=SEP000000000002&d=33140000555", ip="10.1.1.2").find("Title").text == "Accès refusé"


def test_what_a_phone_says_about_itself_is_logged_once(state, caplog):
    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    client = TestClient(create_app(state, run_jobs=False), client=("127.0.0.1", 5000))
    headers = {"X-Forwarded-For": "10.1.1.1", "x-CiscoIPPhoneModelName": "CP-7925G", "Accept-Charset": "iso-8859-1"}
    for _ in range(3):
        client.get(OWN, headers=headers)
    said = [r.getMessage() for r in caplog.records if "says" in r.getMessage()]
    assert said == ["phone SEP000000000001 says: x-ciscoipphonemodelname='CP-7925G', accept-charset='iso-8859-1', "
                    "user-agent='testclient'; its screens: fr (no CUCM User Locale known: Default Screen Language)"]


def test_a_line_cisco_pdm_has_no_directory_for_opens_empty_under_its_number(state):
    """Every line's number gets its own CUCM service (cucm/lineservices.py), directory or not."""
    state.registrations.allowed.add(("SEP000000000005", "10.1.1.5"))
    assert "+33140000999" not in state.index.labels
    page = get(state, "/phone/dir?name=SEP000000000005&d=33140000999", ip="10.1.1.5")
    assert page.tag == "CiscoIPPhoneText" and page.find("Title").text == "+33140000999"
    assert page.find("Text").text == "Ce répertoire est vide."
    # Not a line of that phone: refused.
    assert get(state, "/phone/dir?name=SEP000000000005&d=33140000101", ip="10.1.1.5").find("Title").text == "Accès refusé"


def test_a_login_or_logout_newer_than_the_inventory_is_followed(state):
    """CUCM gives a logged-in phone its profile's services: a number of the profile opens once who is
    logged in where has been read again (here: already read, newer than the inventory)."""
    from tests.test_access import ROWS
    from tests.test_inventory import CONTROLLED_ROWS, build_inventory, em_row

    profile = [{"devicename": "UDP_dlee", "lineindex": "1", "dnpattern": "2102", "partname": "PT_30A",
                "e164mask": "+331400001XX"}]
    state.inventory = build_inventory(ROWS, CONTROLLED_ROWS, "FR", profile_rows=profile, now=0, em_read_at=0)
    state.axl = EmAxl()  # nobody logged in: read again, then refused
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Accès refusé"
    assert state.axl.reads == 1
    logins(state, {"SEP000000000001": "UDP_dlee"})  # logged in since
    page = get(state, "/phone/dir?name=SEP000000000001&d=33140000102")
    assert page.find("Title").text == "Poste 2102" and page.find("Text").text == "Ce répertoire est vide."
    # Logged in when the inventory was read, logged out since: its own lines again.
    em = [em_row("SEP000000000001", "dlee", 1, "2102", "+331400001XX", profile="UDP_dlee")]
    state.inventory = build_inventory(ROWS, CONTROLLED_ROWS, "FR", em, profile_rows=profile, now=0, em_read_at=0)
    logins(state, {})
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000101").tag == "CiscoIPPhoneDirectory"


class EmAxl:
    """CUCM's Extension Mobility logins now, counting the reads."""

    def __init__(self, logins=()):
        self.logins, self.reads = list(logins), 0

    async def sql_all(self, query, page_size=2000, *, key=None):
        assert "extensionmobilitydynamic" in query, query
        self.reads += 1
        return [{"pkid": f"em{i}", "devicename": d, "profilename": p} for i, (d, p) in enumerate(self.logins)]

    async def aclose(self):
        pass


def profile_row(profile, dn, mask, index=1):
    return {"devicename": profile, "lineindex": str(index), "dnpattern": dn, "partname": "PT_30A", "e164mask": mask}


PROFILES = [profile_row("UDP_A", "2102", "+331400001XX"), profile_row("UDP_B", "4101", "+33199009101")]


def logins(state, found, ago=0.0):
    """Logins Cisco PDM read again `ago` seconds ago (after the inventory)."""
    import time

    state._em_logins, state._em_logins_at = dict(found), time.time() - ago
    state._em_logins_mono, state._em_logins_seq = time.monotonic() - ago, state._next_epoch()  # read since


def em_inventory(state, em=(), read_ago=20):
    import time

    from tests.test_access import ROWS
    from tests.test_inventory import CONTROLLED_ROWS, build_inventory

    now = time.time() - read_ago
    state.inventory = build_inventory(ROWS, CONTROLLED_ROWS, "FR", list(em), profile_rows=PROFILES, now=now,
                                      em_read_at=now)


def test_a_user_who_has_just_logged_in_gets_the_profiles_line_after_one_read(state):
    """The inventory (read 20 s ago) has nobody on the phone; CUCM has UDP_A logged in on it now."""
    em_inventory(state)
    state.axl = EmAxl([("SEP000000000001", "UDP_A")])
    page = get(state, "/phone/dir?name=SEP000000000001&d=33140000102")
    assert page.find("Title").text == "Poste 2102" and state.axl.reads == 1
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Poste 2102"
    assert state.axl.reads == 1  # read again at most every GATE_EM_EVERY_SECONDS
    # A number no profile (nor a hidden line of this phone) has: refused at once, no read.
    state._em_read_started = -float("inf")
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000555").find("Title").text == "Accès refusé"
    assert state.axl.reads == 1


def test_a_login_with_another_profile_since_the_inventory_gives_that_profiles_lines_only(state):
    from tests.test_inventory import em_row

    em_inventory(state, [em_row("SEP000000000001", "alice", 1, "2102", "+331400001XX", profile="UDP_A")])
    state.axl = EmAxl([("SEP000000000001", "UDP_B")])  # alice logged out, bob logged in with UDP_B
    logins(state, {"SEP000000000001": "UDP_B"})
    assert get(state, "/phone/dir?name=SEP000000000001&d=33199009101").find("Title").text == "+33199009101"
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Accès refusé"


def test_a_logout_read_since_the_inventory_closes_the_profiles_directories_everywhere(state):
    """The inventory has alice logged in on SEP…02 with UDP_alice, whose line +33140000101 has contacts;
    the logins read since say nobody is: her line's directory no longer opens there, the phone's own do."""
    from tests.test_inventory import em_row

    em_inventory(state, [em_row("SEP000000000002", "alice", 1, "2101", "+33140000101", profile="UDP_alice")])
    assert get(state, "/phone/dir?name=SEP000000000002&d=33140000101", ip="10.1.1.2").find("Title").text == "Bureau"
    logins(state, {})
    own = get(state, "/phone/dir?name=SEP000000000002&d=33140000900", ip="10.1.1.2")  # its own (shared) line
    assert own.tag == "CiscoIPPhoneDirectory" and own.find("Title").text == "Accueil"
    # Her line, asked for directly 10 s later: perhaps logged in again since? Read again first; it cannot
    # be now (rate limit): try again, not refused…
    logins(state, {}, ago=10)
    state.axl, state._em_read_started = EmAxl(), float("inf")
    retry = get(state, "/phone/dir?name=SEP000000000002&d=33140000101", ip="10.1.1.2")
    assert retry.find("Title").text == "Service indisponible" and retry.find("Text").text == "Réessayez dans un instant."
    # …then read: nobody logged in, refused.
    state._em_read_started = -float("inf")
    denied = get(state, "/phone/dir?name=SEP000000000002&d=33140000101", ip="10.1.1.2")
    assert denied.find("Title").text == "Accès refusé" and state.axl.reads == 1


def test_any_number_the_phone_lacks_is_answered_the_same_way(state):
    """A number nobody has, or a profile's: one read of the logins at most, the same refusal: the
    answer never tells which numbers a profile has."""
    em_inventory(state, read_ago=120)  # old enough to be read again
    state.axl = EmAxl()  # nobody logged in
    for number in ("33140000555", "33199009101", "33140000777"):
        assert get(state, f"/phone/dir?name=SEP000000000001&d={number}").find("Title").text == "Accès refusé"
    assert state.axl.reads == 1


def test_the_gate_reads_at_most_every_few_seconds_and_asks_to_try_again_meanwhile(state):
    import time

    from ciscopdm import server

    em_inventory(state, read_ago=120)
    state.axl = EmAxl()  # nobody logged in
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Accès refusé"
    assert state.axl.reads == 1
    # The logins older than GATE_EM_MAX_AGE_SECONDS, a read started less than GATE_EM_EVERY_SECONDS
    # ago (another phone's, still running): no read, and the phone is asked to try again.
    logins(state, {}, ago=server.GATE_EM_MAX_AGE_SECONDS + 1)
    state._em_read_started = time.monotonic()
    again = get(state, "/phone/dir?name=SEP000000000001&d=33140000102")
    assert again.find("Text").text == "Réessayez dans un instant." and state.axl.reads == 1
    # The last read failed: CUCM is unreachable, said as such.
    state._em_read_failed = True
    down = get(state, "/phone/dir?name=SEP000000000001&d=33140000102")
    assert down.find("Text").text == "Cisco PDM ne peut pas joindre CUCM. Réessayez plus tard."


def test_a_logout_after_a_login_the_gate_read_gives_the_phone_its_own_lines_back(state):
    import time

    em_inventory(state, read_ago=120)  # nobody on SEP…01 then
    state.axl = EmAxl([("SEP000000000001", "UDP_A")])
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Poste 2102"
    state.axl.logins = []  # logged out in CUCM; later than the gate's rate limit:
    logins(state, {"SEP000000000001": "UDP_A"}, ago=10)
    state._em_read_started = -float("inf")
    page = get(state, "/phone/dir?name=SEP000000000001&d=33140000101")  # its own line: read again, opens
    assert page.find("Title").text == "Bureau" and state.axl.reads == 2
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Accès refusé"
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000900").find("Title").text == "Accueil"  # its own


def test_a_logout_after_a_login_the_gate_read_is_followed_for_the_profiles_line_too(state):
    """After the logout the phone asks for the profile's line first: the logins Cisco PDM read
    since the inventory disagree with it, so they are read again before they open it."""
    em_inventory(state, read_ago=120)
    state.axl = EmAxl([("SEP000000000001", "UDP_A")])
    assert get(state, "/phone/dir?name=SEP000000000001&d=33140000102").find("Title").text == "Poste 2102"
    state.axl.logins = []
    logins(state, {"SEP000000000001": "UDP_A"}, ago=10)
    state._em_read_started = -float("inf")
    page = get(state, "/phone/dir?name=SEP000000000001&d=33140000102")
    assert page.find("Title").text == "Accès refusé" and state.axl.reads == 2


def test_of_two_login_reads_at_once_the_one_that_started_last_wins(state):
    import asyncio

    class Overlapping:
        def __init__(self):
            self.calls = 0

        async def sql_all(self, query, page_size=2000, *, key=None):
            assert key == "pkid"
            self.calls += 1
            if self.calls == 1:  # started first, still logged in then, answers last
                await asyncio.sleep(0.2)
                return [{"pkid": "em1", "devicename": "SEP000000000001", "profilename": "UDP_A"}]
            return []  # started second: logged out

    state.axl = Overlapping()

    async def both():
        first = asyncio.create_task(state._read_em_logins())
        await asyncio.sleep(0.05)
        await asyncio.gather(first, state._read_em_logins())

    asyncio.run(both())
    assert state._em_logins == {}


def test_a_backward_step_of_the_wall_clock_does_not_freeze_the_logins(state, monkeypatch):
    import asyncio
    import time

    em_inventory(state, read_ago=120)
    state.axl = EmAxl([("SEP000000000001", "UDP_A")])
    asyncio.run(state._read_em_logins())
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() - 3600)  # an NTP step back, one hour
    state.axl.logins = []
    asyncio.run(state._read_em_logins())  # read later: kept, though stamped an hour earlier
    assert state._em_logins == {} and state.em_age() < 5


def test_after_a_backward_step_of_the_wall_clock_a_login_read_since_is_followed(state, monkeypatch):
    import time

    em_inventory(state)  # nobody on SEP…01
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() - 3600)
    state.axl = EmAxl([("SEP000000000001", "UDP_A")])
    page = get(state, "/phone/dir?name=SEP000000000001&d=33140000102")
    assert page.find("Title").text == "Poste 2102" and state.axl.reads == 1
    assert state.em_profile("SEP000000000001", state.inventory.device("SEP000000000001")) == "UDP_A"


def test_a_slow_read_of_the_logins_is_fresh_when_it_lands(state, monkeypatch):
    import asyncio

    from ciscopdm import server

    class Slow(EmAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            await asyncio.sleep(0.2)
            return await super().sql_all(query, page_size, key=key)

    monkeypatch.setattr(server, "RECHECK_WAIT_SECONDS", 0.05)
    em_inventory(state, read_ago=120)
    state.axl = Slow([("SEP000000000001", "UDP_A")])

    async def twice():
        first = await state.gate_em_logins()  # the read takes longer than the phone waits
        await asyncio.sleep(0.3)
        return first, await state.gate_em_logins()

    assert asyncio.run(twice()) == ("retry", "fresh") and state.axl.reads == 1
