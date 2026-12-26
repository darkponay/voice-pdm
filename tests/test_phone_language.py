"""Step 5: each phone's screens in the language of its CUCM User Locale (phone/texts.py,
cucm/inventory.py's precedence, State.phone_language), never in its Accept-Language's."""

import asyncio
import dataclasses
import html
import logging
import string
import time
from types import SimpleNamespace

import pytest
from defusedxml import ElementTree as ET
from starlette.testclient import TestClient

from ciscopdm import cli
from ciscopdm.contacts import Contact
from ciscopdm.cucm import soap
from ciscopdm.cucm.inventory import (
    DEFAULT_LOCALE_SQL,
    EM_LOGINS_SQL,
    EM_SQL,
    FROM_COMMON_DEVICE_CONFIGURATION,
    FROM_DEFAULT,
    FROM_DEVICE_PROFILE,
    FROM_END_USER,
    FROM_LOG_OUT_PROFILE,
    FROM_PHONE,
    PHONE_LOCALES_SQL,
    USER_LOCALES_SQL,
    build_inventory,
    load_inventory,
)
from ciscopdm.phone.index import build_index, page_rows
from ciscopdm.phone.language import LANGUAGES, negotiate, plural_index
from ciscopdm.phone.texts import KINDS, TEXTS, kind_names, results, screen_language
from ciscopdm.server import create_app
from tests.test_access import ROWS
from tests.test_inventory import CONTROLLED_ROWS, DEVICE_ROWS, FakeAxl, em_row
from tests.test_phone import keys, profile_row, state  # noqa: F401 - pytest fixture
from tests.test_web import login, web  # noqa: F401 - pytest fixture

# Installed on this test cluster (enums are the cluster's own: never fixed by Cisco).
LOCALES = [
    {"enum": "1", "languagecode": "en_US"}, {"enum": "2", "languagecode": "fr_FR"},
    {"enum": "3", "languagecode": "de_DE"}, {"enum": "4", "languagecode": "es_CO"},
    {"enum": "5", "languagecode": "it_IT"}, {"enum": "6", "languagecode": "en_GB"},
]
ENUM = {"en": "1", "fr": "2", "de": "3", "es": "4", "it": "5"}
FRENCH_DEFAULT = [{"paramvalue": "2"}]
PHONE = "SEP000000000001"
LINE = f"/phone/dir?name={PHONE}&d=33140000101"  # the directory of the phone's line 1 (Bureau)
SEARCH = f"/phone/search?name={PHONE}&d=33140000101"  # its search form: a title in the phone's language
# The Extension Mobility profile some tests log in on PHONE, with the number of the phone's line 1: that
# line's directory opens whether someone is logged in or not.
HANS = [profile_row("EM_hans", "2101", "+33140000101")]
TITLE_LIMIT = 32  # an XML object's Title and Prompt, an input's DisplayName (phone/xml.py cuts longer ones)


def own(device, phone=None, cdc=None, em=None, profile_type=None, profile=None):
    """A row of PHONE_LOCALES_SQL."""
    return {"devicename": device, "phonelocale": phone, "cdclocale": cdc, "emenabled": em,
            "logoutprofiletype": profile_type, "logoutprofilelocale": profile}


def inventory(*locale_rows, em=(), default=FRENCH_DEFAULT, installed=LOCALES, rows=ROWS, now=0, profiles=()):
    return build_inventory(rows, CONTROLLED_ROWS, "FR", list(em), now=now, locale_rows=list(locale_rows),
                           user_locale_rows=installed, default_locale_rows=default, profile_rows=list(profiles))


def login_row(user_locale=None, profile_locale=None):
    row = em_row(PHONE, "dlee", 1, "2102", "+331400001XX", profile="UDP_dlee")
    return {**row, "emuserlocale": user_locale, "emprofilelocale": profile_locale}


# ----- the texts ---------------------------------------------------------------------------


def placeholders(text):
    return {field for _, field, _, _ in string.Formatter().parse(text) if field}


def forms(value):
    return value if isinstance(value, tuple) else (value,)


def test_every_language_has_the_same_texts_with_the_same_placeholders():
    assert set(TEXTS) == set(LANGUAGES) == {"en", "fr", "de", "es"}
    english = TEXTS["en"]
    assert "exit" not in english  # not used by any screen
    for lang, texts in TEXTS.items():
        assert set(texts) == set(english), lang
        for key, value in texts.items():
            assert isinstance(value, tuple) == isinstance(english[key], tuple), (lang, key)
            assert len(forms(value)) == len(forms(english[key])), (lang, key)
            for form, source in zip(forms(value), forms(english[key])):
                assert placeholders(form) == placeholders(source), (lang, key)


def test_texts_fit_the_phones():
    for lang, t in TEXTS.items():
        for key, value in t.items():
            for form in forms(value):
                form.encode("iso-8859-1")  # what 7900 phones show: never an error
        for key in ("dial", "edit", "next", "prev", "search", "back"):
            assert len(t[key]) <= 8, (lang, key, t[key])  # softkeys
        titles = [t[k] for k in ("search_title", "search_prompt", "name_field", "number_field", "empty_title",
                                 "gone_title", "denied_title", "starting_title")]
        titles += [t["page"].format(page=999, pages=999), results(lang, 9999), results(lang, 1)]
        assert all(len(text) <= TITLE_LIMIT for text in titles), (lang, max(titles, key=len))
        assert all(len(t[f"kind_{k}"]) <= 4 for k in KINDS), lang


def test_results_take_each_languages_plural():
    assert [results("fr", n) for n in (0, 1, 2)] == ["0 résultat", "1 résultat", "2 résultats"]
    assert [results("en", n) for n in (0, 1, 2)] == ["0 results", "1 result", "2 results"]
    assert [results("de", n) for n in (1, 2)] == ["1 Ergebnis", "2 Ergebnisse"]
    assert [results("es", n) for n in (1, 2)] == ["1 resultado", "2 resultados"]


@pytest.mark.parametrize("locale, expected", [
    ("fr_FR", "fr"), ("de_DE", "de"), ("es_CO", "es"), ("en_GB", "en"), ("en_US", "en"), ("fr-CA", "fr"),
    ("FR_fr", "fr"), ("it_IT", "xx"), ("pt_BR", "xx"), ("", "xx"), (None, "xx"),
])
def test_the_language_is_the_locales_first_part_when_cisco_pdm_has_it(locale, expected):
    assert screen_language(locale, "xx") == expected


def test_plural_forms_count_0_as_singular_in_french_only():
    assert [plural_index("fr", n, 2) for n in (0, 1, 2)] == [0, 0, 1]
    for lang in ("en", "de", "es"):
        assert [plural_index(lang, n, 2) for n in (0, 1, 2)] == [1, 0, 1], lang
    assert plural_index("en", 5, 1) == 0  # a text with one form


# ----- a phone's Accept-Language: logged, never chosen (phone/views.py) ------------------------


@pytest.mark.parametrize("header, expected", [
    ("fr-FR,fr;q=0.9,en;q=0.8", "fr"), ("de-DE", "de"), ("es-ES;q=0.5, en;q=0.9", "en"), ("it-IT", None),
    ("", None), (None, None), ("x" * 5000, None), ("en;q=0, fr;q=0.2", "fr"), ("DE", "de"),
])
def test_accept_language_is_read_as_phones_send_it(header, expected):
    assert negotiate(header) == expected


def test_a_crafted_accept_language_is_read_in_linear_time():
    hostile = "a" + " " * 8000 + "!"
    started = time.perf_counter()
    for _ in range(20):
        assert negotiate(",".join([hostile] * 3)) is None
    assert time.perf_counter() - started < 0.5
    assert negotiate("fr  ;  q=0.5 ,  de") == "de" and negotiate("  fr-FR  ") == "fr"


# ----- the precedence (cucm/inventory.py) --------------------------------------------------


def test_the_queries_are_paged_read_only_and_filtered_as_the_phones():
    for sql in (USER_LOCALES_SQL, DEFAULT_LOCALE_SQL, PHONE_LOCALES_SQL):
        assert "SELECT {paging} " in sql and "ORDER BY" in sql
        assert not any(word in sql.upper() for word in ("INSERT", "UPDATE ", "DELETE", "CASE "))
    assert "d.tkclass = 1 AND d.tkmodel NOT IN (72, 645)" in PHONE_LOCALES_SQL  # as DEVICE_SQL
    assert "paramname = 'DefaultUserLocale' AND tkservice = 11" in DEFAULT_LOCALE_SQL
    assert "eu.tkuserlocale AS emuserlocale" in EM_SQL and "p.tkuserlocale AS emprofilelocale" in EM_SQL


def selected(sql):
    """The names a query's rows have: its "AS" aliases, and the columns it selects bare."""
    columns = sql.split("SELECT {paging}", 1)[1].split("FROM", 1)[0]
    return {part.split(" AS ")[-1].strip() for part in columns.split(",")}


def test_the_queries_give_the_rows_the_precedence_reads():
    """The tests build the rows by hand (own(), LOCALES): the queries must select those very
    names, each from the right column and join (the Log Out Profile is not tried on a real CUCM)."""
    assert selected(PHONE_LOCALES_SQL) == set(own(PHONE))
    for column in ("d.name AS devicename", "d.tkuserlocale AS phonelocale", "cdc.tkuserlocale AS cdclocale",
                   "d.allowhotelingflag AS emenabled", "p.tkdeviceprofile AS logoutprofiletype",
                   "p.tkuserlocale AS logoutprofilelocale",
                   "LEFT OUTER JOIN commondeviceconfig cdc ON cdc.pkid = d.fkcommondeviceconfig",
                   "LEFT OUTER JOIN device p ON p.pkid = d.ikdevice_defaultprofile"):
        assert column in PHONE_LOCALES_SQL, column
    assert selected(USER_LOCALES_SQL) == set(LOCALES[0]) == {"enum", "languagecode"}
    assert "enum, languagelocalecode AS languagecode" in USER_LOCALES_SQL and "FROM typeuserlocale" in USER_LOCALES_SQL
    assert selected(DEFAULT_LOCALE_SQL) == set(FRENCH_DEFAULT[0]) == {"paramvalue"}
    assert {"emuserlocale", "emprofilelocale"} <= selected(EM_SQL) == set(login_row())
    for join in ("INNER JOIN enduser eu ON eu.pkid = emd.fkenduser",
                 "INNER JOIN device p ON p.pkid = emd.fkdevice_currentloginprofile"):
        assert join in EM_SQL, join


def test_step_5_the_enterprise_parameter_for_a_phone_with_nothing_of_its_own():
    inv = inventory(own(PHONE))  # phones with NULL, and their Common Device Configuration NULL
    assert inv.user_locale(PHONE) == ("fr_FR", FROM_DEFAULT)
    assert inv.user_locale("SEP000000000002") == ("fr_FR", FROM_DEFAULT)  # no row at all: the same
    assert inv.user_locale("SEP999999999999") == ("fr_FR", FROM_DEFAULT)  # a phone CUCM does not have
    assert inv.default_locale == "fr_FR" and inv.locales["4"] == "es_CO"
    assert inventory(own(PHONE), default=[{"paramvalue": "99"}]).user_locale(PHONE) == (None, None)  # not installed
    assert inventory(own(PHONE), default=[]).user_locale(PHONE) == (None, None)


def test_step_4_the_common_device_configuration_then_step_3_the_phone():
    assert inventory(own(PHONE, cdc="3")).user_locale(PHONE) == ("de_DE", FROM_COMMON_DEVICE_CONFIGURATION)
    assert inventory(own(PHONE, phone="4", cdc="3")).user_locale(PHONE) == ("es_CO", FROM_PHONE)
    assert inventory(own(PHONE, phone="99", cdc="3")).user_locale(PHONE) == ("de_DE", FROM_COMMON_DEVICE_CONFIGURATION)
    assert inventory(own(PHONE, phone="99", cdc="")).user_locale(PHONE) == ("fr_FR", FROM_DEFAULT)  # unknown, empty
    device = inventory(own(PHONE, phone="1")).device(PHONE)
    assert (device.locale, device.locale_from) == ("en_US", FROM_PHONE)


def test_step_2_the_log_out_profile_only_when_extension_mobility_is_on_and_it_is_a_user_profile():
    logged_out = own(PHONE, phone="4", em="t", profile_type="1", profile="3")
    assert inventory(logged_out).user_locale(PHONE) == ("de_DE", FROM_LOG_OUT_PROFILE)
    assert inventory({**logged_out, "emenabled": "f"}).user_locale(PHONE) == ("es_CO", FROM_PHONE)
    assert inventory({**logged_out, "emenabled": None}).user_locale(PHONE) == ("es_CO", FROM_PHONE)
    # "Use Current Device Settings": an Autogenerated Profile, the phone's own settings apply
    assert inventory({**logged_out, "logoutprofiletype": "2"}).user_locale(PHONE) == ("es_CO", FROM_PHONE)
    assert inventory({**logged_out, "logoutprofilelocale": None}).user_locale(PHONE) == ("es_CO", FROM_PHONE)
    assert inventory({**logged_out, "logoutprofilelocale": "99"}).user_locale(PHONE) == ("es_CO", FROM_PHONE)


def test_step_1_the_logged_in_user_then_the_device_profile_then_the_phones_own():
    phone = own(PHONE, phone="4", em="t", profile_type="1", profile="1")
    assert inventory(phone, em=[login_row("3", "1")]).user_locale(PHONE) == ("de_DE", FROM_END_USER)
    assert inventory(phone, em=[login_row(None, "1")]).user_locale(PHONE) == ("en_US", FROM_DEVICE_PROFILE)
    assert inventory(phone, em=[login_row("99", "1")]).user_locale(PHONE) == ("en_US", FROM_DEVICE_PROFILE)
    # Neither: the phone's own chain (steps 3-5); the Log Out Profile is not the phone's profile during a login.
    assert inventory(phone, em=[login_row()]).user_locale(PHONE) == ("es_CO", FROM_PHONE)
    assert inventory(own(PHONE), em=[login_row()]).user_locale(PHONE) == ("fr_FR", FROM_DEFAULT)


def test_without_the_installed_locales_nothing_is_known():
    inv = inventory(own(PHONE, phone="1", cdc="3"), installed=[])
    assert inv.user_locale(PHONE) == (None, None) and inv.locales == {} and inv.default_locale is None
    # build_inventory as before: no locale at all
    assert build_inventory(DEVICE_ROWS, CONTROLLED_ROWS, "FR", now=0).user_locale(PHONE) == (None, None)


@pytest.mark.parametrize("table, note, expected", [
    ("typeuserlocale", "CUCM's installed User Locales could not be read", (None, None)),
    ("processconfig", "the enterprise parameter Default User Locale could not be read", ("de_DE", FROM_PHONE)),
    ("commondeviceconfig", "the phones' User Locales could not be read", ("fr_FR", FROM_DEFAULT)),
])
def test_a_refused_locale_query_leaves_a_working_inventory_with_a_note(table, note, expected):
    axl = FakeAxl(locale_errors={table: soap.CucmFault("Column (tkuserlocale) not found")})
    axl.locale_rows = [own("SEP000000000002", phone="3")]
    axl.user_locale_rows = LOCALES
    inv = asyncio.run(load_inventory(axl, "FR"))
    assert len(inv.devices) == len({r["devicename"].upper() for r in DEVICE_ROWS})  # phones, lines: all there
    assert inv.device(PHONE).em_user == "dlee"
    (found,) = inv.notes
    assert found.startswith(note) and "Column (tkuserlocale) not found" in found
    assert inv.user_locale("SEP000000000002") == expected


def test_any_other_error_on_a_locale_query_fails_the_read_as_for_the_other_queries():
    axl = FakeAxl(locale_errors={"commondeviceconfig": soap.CucmRateLimited("throttled")})
    with pytest.raises(soap.CucmRateLimited):  # the previous inventory stays in use
        asyncio.run(load_inventory(axl, "FR"))


def test_the_inventory_reads_the_locales_in_three_small_queries():
    queries = []

    class Counting(FakeAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            queries.append(query)
            return await super().sql_all(query, page_size)

    inv = asyncio.run(load_inventory(Counting(), "FR"))
    assert len(queries) == 7 and inv.notes == ()  # the four of before, and three for the locales
    assert inv.user_locale("SEP000000000002") == ("fr_FR", FROM_DEFAULT)


# ----- the phone screens -------------------------------------------------------------------


def phone_in(state, lang, **kw):
    """`state` with SEP000000000001's own User Locale in `lang` (the enterprise parameter: French)."""
    state.inventory = inventory(own(PHONE, phone=ENUM[lang]), **kw)
    return state


def client(state):
    return TestClient(create_app(state, run_jobs=False), client=("127.0.0.1", 5000))


def screen(state, path, ip="10.1.1.1", using=None, **headers):
    response = (using or client(state)).get(path, headers={"X-Forwarded-For": ip, **headers})
    assert response.status_code == 200
    return ET.fromstring(response.content)


EXPECTED = {
    "fr": (["Appeler", "Suivant", "Retour", "Recherch", "Modifier"], ["Élodie Martin (mob)", "Élodie Martin (pro)"],
           "2 résultats"),
    "de": (["Wählen", "Weiter", "Zurück", "Suchen", "Bearb."], ["Élodie Martin (mob)", "Élodie Martin (Büro)"],
           "2 Ergebnisse"),
    "es": (["Marcar", "Siguien.", "Atrás", "Buscar", "Editar"], ["Élodie Martin (móv)", "Élodie Martin (trab)"],
           "2 resultados"),
    "en": (["Dial", "Next", "Back", "Search", "EditDial"], ["Élodie Martin (mob)", "Élodie Martin (work)"],
           "2 results"),
}


def test_the_phone_screens_still_come_in_four_languages(state):  # noqa: F811
    """The config site is in English only, not the phones: one service shows each
    phone its screens in its CUCM User Locale's language, English, French, German or Spanish."""
    from ciscopdm.web.fields import FIELDS

    service = client(state)
    titles = {}
    for lang in LANGUAGES:
        phone_in(state, lang)
        titles[lang] = screen(state, SEARCH, using=service).find("Title").text
    assert titles == {"en": "Search", "fr": "Rechercher", "de": "Suchen", "es": "Buscar"}
    # The Default Screen Language offers the same four, named in English as the whole config site.
    assert FIELDS["phones.language"].choices == (("en", "English"), ("fr", "French"), ("de", "German"),
                                                 ("es", "Spanish"))


@pytest.mark.parametrize("lang", ["fr", "de", "es", "en"])
def test_the_same_directory_in_each_phones_language(state, lang):  # noqa: F811
    softkeys, names, found = EXPECTED[lang]
    phone_in(state, lang)
    first = screen(state, LINE)
    assert first.find("Title").text == "Bureau"  # a directory's name is the same on every phone
    assert [name for name, _, _ in keys(first)] == softkeys
    searched = screen(state, f"/phone/dir?name={PHONE}&d=33140000101&q=elodie")
    assert [e.find("Name").text for e in searched.iter("DirectoryEntry")] == names  # home < mobile < work
    assert searched.find("Prompt").text == found
    form = screen(state, f"/phone/search?name={PHONE}&d=33140000101")
    assert form.find("Title").text == TEXTS[lang]["search_title"]
    assert [i.find("DisplayName").text for i in form.iter("InputItem")] == [TEXTS[lang]["name_field"],
                                                                           TEXTS[lang]["number_field"]]
    refused = screen(state, f"/phone/dir?name={PHONE}&d=33140000102")  # another phone's line
    assert refused.find("Title").text == TEXTS[lang]["denied_title"]


def test_a_locale_in_another_language_gives_the_default_screen_language(state):  # noqa: F811
    phone_in(state, "it")
    service = client(state)  # one service, as in production: it keeps no phone's language
    assert screen(state, SEARCH, using=service).find("Title").text == "Rechercher"  # "fr" in tests
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, language="es"))
    assert screen(state, SEARCH, using=service).find("Title").text == "Buscar"


def test_every_other_page_is_in_the_phones_language_too(state):  # noqa: F811
    """An empty line directory, a deleted directory and subscriptions not read for too long: German,
    while the Default Screen Language is French."""
    from tests.test_subscriptions import publish, shared

    phone_in(state, "de")
    service = client(state)
    key = shared(state, "Urgences")  # the index now comes from the store: no line directory
    publish(state, key, PHONE)
    empty = screen(state, LINE, using=service)  # its line's directory has no contacts here
    assert (empty.find("Prompt").text, empty.find("Text").text) == ("Keine Kontakte", TEXTS["de"]["empty"])
    publish(state, key, PHONE, now=time.monotonic() - state.cfg.cucm.registration_max_age_seconds - 1)
    stale = screen(state, f"/phone/dir?name={PHONE}&d={key}", using=service)
    assert (stale.find("Title").text, stale.find("Text").text) == ("Dienst nicht verfügbar",
                                                                   TEXTS["de"]["unavailable"])
    state.store.remove_shared(key)
    state.index = state._build_index()
    for page in ("dir", "search"):
        gone = screen(state, f"/phone/{page}?name={PHONE}&d={key}", using=service)
        assert (gone.find("Title").text, gone.find("Text").text) == ("Verzeichnis gelöscht", TEXTS["de"]["gone"])


def test_refusals_and_waits_are_in_the_phones_language_too(state):  # noqa: F811
    phone_in(state, "de", default=[{"paramvalue": ENUM["es"]}])
    # A phone CUCM does not have: the enterprise parameter's language.
    assert screen(state, "/phone/dir?name=SEP999999999999&d=33140000101").find("Title").text == "Acceso denegado"
    not_desk = screen(state, "/phone/dir?name=CSFgbernard&d=33140000101")  # not a desk phone
    assert not_desk.find("Title").text == "Acceso denegado"
    assert screen(state, LINE, ip="10.9.9.9").find("Title").text == "Zugriff verweigert"
    state.registrations_loaded = False
    assert screen(state, LINE).find("Title").text == "Dienst nicht verfügbar"
    state.inventory = None  # before CUCM's first read: the Default Screen Language
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, language="en"))
    page = screen(state, LINE)
    assert page.find("Title").text == "Service unavailable" and page.find("Text").text == TEXTS["en"]["starting"]


def views_log(caplog, level):
    """What the phone views logged at `level`."""
    return [r.getMessage() for r in caplog.records if r.levelno == level and r.name == "ciscopdm.phone.views"]


@pytest.fixture
def clock(monkeypatch):
    """The phone views' time.time(): it stands still, and only read_again moves it on."""
    from ciscopdm.phone import views

    now = [1_000_000.0]
    monkeypatch.setattr(views, "time", SimpleNamespace(time=lambda: now[0]))
    return now


def read_again(state, clock, lang):
    """CUCM read (again), begun after every request so far and 10 s before the next ones,
    with the phone's own User Locale in `lang` (and the profile EM_hans: HANS)."""
    clock[0] += 60
    return phone_in(state, lang, now=clock[0] - 10, profiles=HANS)


def test_the_phones_accept_language_never_chooses(state, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    phone_in(state, "fr")
    service = client(state)  # one service: what it logged, it remembers
    for header in ("de_DE", "de-DE", "es", "en-US,en;q=0.9", "de_DE"):
        page = screen(state, SEARCH, using=service, **{"Accept-Language": header})
        assert page.find("Title").text == "Rechercher"
    said = [r.getMessage() for r in caplog.records if " says: " in r.getMessage()]
    assert len(said) == 1 and said[0].endswith("; its screens: fr (fr_FR, phone)")


@pytest.mark.parametrize("lang, title", [("es", "Buscar"), (None, "Search")])
def test_the_header_never_chooses_for_a_phone_without_a_locale_of_its_own(state, lang, title):  # noqa: F811
    """The usual case: the enterprise parameter Default User Locale (or, no locale known, the
    Default Screen Language) decides, for a phone CUCM has or not, whatever the phone asks."""
    default = [{"paramvalue": ENUM[lang]}] if lang else []
    state.inventory = inventory(own(PHONE), default=default)
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, language="en"))
    service = client(state)
    for header in ("de_DE", "fr-FR", "es_ES" if lang is None else "en-US"):
        asked = {"Accept-Language": header}
        assert screen(state, SEARCH, using=service, **asked).find("Title").text == title
        denied = screen(state, "/phone/search?name=SEP999999999999&d=33140000101", using=service,
                        **asked).find("Title").text
        assert denied == TEXTS[lang or "en"]["denied_title"]
    state.inventory = None  # before CUCM's first read
    page = screen(state, SEARCH, using=service, **{"Accept-Language": "de_DE"})
    assert page.find("Title").text == "Service unavailable"


def test_a_mismatch_is_warned_about_when_a_later_read_of_cucm_still_gives_it(state, caplog, clock):  # noqa: F811
    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    read_again(state, clock, "fr")
    service = client(state)

    def ask(header):
        screen(state, LINE, using=service, **{"Accept-Language": header})

    for header in ("de_DE", "de-DE", "es", "es"):
        ask(header)  # the phone may be ahead of Cisco PDM's last read: no warning yet
    assert views_log(caplog, logging.WARNING) == []
    assert [m for m in views_log(caplog, logging.INFO) if " asks in " in m] == [
        "phone SEP000000000001 asks in de (Accept-Language 'de_DE') but its CUCM User Locale, as read 10 s ago, "
        "gives fr (fr_FR, phone): its screens follow CUCM (a warning follows if CUCM's next read still gives it)",
        "phone SEP000000000001 asks in es (Accept-Language 'es') but its CUCM User Locale, as read 10 s ago, "
        "gives fr (fr_FR, phone): its screens follow CUCM (a warning follows if CUCM's next read still gives it)",
    ]
    read_again(state, clock, "fr")
    for header in ("es", "es_ES", "de_DE", "de_DE"):
        ask(header)  # German is first seen under this read: no warning for it yet
    assert views_log(caplog, logging.WARNING) == [  # once per (phone, CUCM's language, the header's)
        "phone SEP000000000001 asks in es (Accept-Language 'es') but its CUCM User Locale gives fr (fr_FR, phone) "
        "in two consecutive reads of CUCM (the latest 10 s ago): its screens follow CUCM",
    ]
    read_again(state, clock, "fr")
    ask("de_DE")
    ask("de_DE")
    read_again(state, clock, "es")  # CUCM's language changed, the header's did not: another mismatch
    ask("de_DE")
    read_again(state, clock, "es")
    ask("de_DE")
    assert views_log(caplog, logging.WARNING)[1:] == [
        "phone SEP000000000001 asks in de (Accept-Language 'de_DE') but its CUCM User Locale gives fr (fr_FR, phone) "
        "in two consecutive reads of CUCM (the latest 10 s ago): its screens follow CUCM",
        "phone SEP000000000001 asks in de (Accept-Language 'de_DE') but its CUCM User Locale gives es (es_CO, phone) "
        "in two consecutive reads of CUCM (the latest 10 s ago): its screens follow CUCM",
    ]


def test_a_phone_ahead_of_cisco_pdms_last_read_is_not_warned_about(state, caplog, clock):  # noqa: F811
    """A hot-desk phone: an Extension Mobility login (or a User Locale changed in CUCM) changes
    its language at once, Cisco PDM's at the next read. That is not a wrong precedence rule, and
    it does not use up the warning of a later real one."""
    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    read_again(state, clock, "fr")
    service = client(state)

    def ask(header):
        screen(state, LINE, using=service, **{"Accept-Language": header})

    ask("de_DE")  # hans logged in: CUCM made the phone German since the last read
    read_again(state, clock, "de")  # the next read sees it
    ask("de_DE")
    ask("fr_FR")  # hans logged out
    read_again(state, clock, "fr")
    ask("fr_FR")
    assert views_log(caplog, logging.WARNING) == []
    ask("de_DE")  # later, French in two reads while the phone asks in German: a real mismatch
    read_again(state, clock, "fr")
    ask("de_DE")
    assert [m.split(" but ")[0] for m in views_log(caplog, logging.WARNING)] == [
        "phone SEP000000000001 asks in de (Accept-Language 'de_DE')"]


def test_a_hot_desk_phone_used_once_per_login_is_not_warned_about(state, caplog, clock):  # noqa: F811
    """German users log in now and then on a French phone, each opening the directory once,
    before Cisco PDM's next read: the same mismatch is seen again only after reads it was not
    seen under. That is the inventory's lag, not a wrong rule: no warning until the mismatch
    is seen under two consecutive reads."""
    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    read_again(state, clock, "fr")
    service = client(state)

    def ask(header):
        screen(state, LINE, using=service, **{"Accept-Language": header})

    ask("de_DE")  # hans, logged in since the last read
    read_again(state, clock, "de")  # this read saw him: nobody asked meanwhile
    read_again(state, clock, "fr")  # logged out
    clock[0] += 5
    ask("de_DE")  # greta, logged in since the last read
    assert views_log(caplog, logging.WARNING) == []
    read_again(state, clock, "fr")
    ask("de_DE")  # seen under this read too: the warning
    assert [m.split(" but ")[0] for m in views_log(caplog, logging.WARNING)] == [
        "phone SEP000000000001 asks in de (Accept-Language 'de_DE')"]


def test_an_agreement_in_between_starts_the_wait_again(state, caplog, clock):  # noqa: F811
    """Asked in German, then in French, then in German again under the next read: someone
    logged out and someone else in. The phone agreeing drops what was waiting."""
    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    read_again(state, clock, "fr")
    service = client(state)

    def ask(header):
        screen(state, LINE, using=service, **{"Accept-Language": header})

    ask("de_DE")
    read_again(state, clock, "fr")
    ask("fr_FR")
    ask("de_DE")
    assert views_log(caplog, logging.WARNING) == []


def test_no_warning_while_the_newest_logins_disagree_with_the_inventory(state, caplog, clock):  # noqa: F811
    """Before warning, who is logged in where is read again: a login since Cisco PDM's last read
    explains the mismatch (the phone took the user's locale)."""
    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    read_again(state, clock, "fr")
    service = client(state)

    def ask(header):
        screen(state, LINE, using=service, **{"Accept-Language": header})

    ask("de_DE")
    read_again(state, clock, "fr")
    state._em_logins, state._em_logins_at = {PHONE: "EM_hans"}, clock[0]  # read after the inventory
    state._em_logins_seq, state._em_logins_mono = state._next_epoch(), time.monotonic()
    ask("de_DE")
    assert views_log(caplog, logging.WARNING) == []
    state._em_logins = None  # the next read agrees again: the mismatch stays
    read_again(state, clock, "fr")
    ask("de_DE")
    assert len(views_log(caplog, logging.WARNING)) == 1


def test_who_is_logged_in_is_read_again_before_a_warning_at_most_once_a_minute(state, caplog, clock):  # noqa: F811
    """The logins are read from CUCM again (State.fresh_em_logins), not only taken from the
    inventory: hans logged in since its last read explains the mismatch. Moved here from
    tests/test_personal.py (personal directories used the same re-read)."""

    class Axl:
        queries = []

        async def sql_all(self, query, page_size=2000, *, key=None):
            Axl.queries.append(query)
            return [{"devicename": PHONE, "profilename": "EM_hans"}]  # logged in now

    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    read_again(state, clock, "fr")
    service = client(state)

    def ask(header):
        screen(state, LINE, using=service, **{"Accept-Language": header})

    ask("de_DE")
    read_again(state, clock, "fr")
    state.axl = Axl()
    ask("de_DE")  # under two reads: who is logged in where is read again first
    assert Axl.queries == [EM_LOGINS_SQL] and views_log(caplog, logging.WARNING) == []
    read_again(state, clock, "fr")
    state._inventory_epoch = state._em_logins_seq - 1  # that read began before the logins were read again
    ask("de_DE")  # under the next read too, less than a minute later: not read again
    assert Axl.queries == [EM_LOGINS_SQL] and views_log(caplog, logging.WARNING) == []
    assert state.em_profile(PHONE, state.inventory.device(PHONE)) == "EM_hans"


def test_a_header_that_agrees_or_names_no_screen_language_is_not_warned_about(state, caplog, clock):  # noqa: F811
    caplog.set_level(logging.INFO, logger="ciscopdm.phone.views")
    read_again(state, clock, "fr")
    service = client(state)
    for header in ("fr_FR", "fr-FR", "it-IT", "x" * 300, ""):
        screen(state, LINE, using=service, **{"Accept-Language": header})
    read_again(state, clock, "fr")
    for header in ("fr_FR", "it-IT", ""):
        screen(state, LINE, using=service, **{"Accept-Language": header})
    assert not [r for r in caplog.records if "asks in" in r.getMessage()]


def test_the_language_follows_cucm_at_the_next_inventory_read(state):  # noqa: F811
    phone_in(state, "fr")
    service = client(state)  # one service, as in production: it keeps no phone's language
    assert screen(state, SEARCH, using=service).find("Title").text == "Rechercher"
    phone_in(state, "de")  # changed in CUCM, read again
    assert screen(state, SEARCH, using=service).find("Title").text == "Suchen"


def test_state_phone_language(state):  # noqa: F811
    phone_in(state, "es")
    assert state.phone_language(PHONE) == ("es", "es_CO", FROM_PHONE)
    assert state.phone_language("sep000000000001") == ("es", "es_CO", FROM_PHONE)  # CUCM names: any case
    assert state.phone_language("SEP999999999999") == ("fr", "fr_FR", FROM_DEFAULT)
    state.inventory = None
    assert state.phone_language(PHONE) == ("fr", None, None)  # the Default Screen Language ("fr" in tests)


# ----- the order, the config pages ---------------------------------------------------------

DUPONT = [
    Contact("Dupont Jean", "+33140000201", True, "work"),
    Contact("Dupont Jean", "+33612345678", True, "mobile"),
    Contact("DUPONT jean", "+33140000202", True, "home"),
    Contact("Dupont Jean", "7000", False, None),  # no kind: first, no suffix
    Contact("Dupont Jeanne", "+33140000203", True, "work"),  # one number: no suffix
    Contact("Arnaud Zoé", "+33140000204", True, "mobile"),
]


@pytest.mark.parametrize("sort", ["name", "number"])
def test_one_persons_numbers_come_in_the_same_order_in_every_language(sort):
    number = "+33140000101"
    idx = build_index({}, {number: DUPONT}, dial_format="e164", outside_prefix="0", region="FR", version=1,
                      sorts={number: sort})
    orders = {lang: [e.telephone for e in idx.list(number)] for lang in TEXTS}
    assert len({tuple(o) for o in orders.values()}) == 1  # the index is the same for every phone
    rows = [(c, 1, "Liste") for c in DUPONT]
    for lang in TEXTS:
        kinds = kind_names(lang)
        shown = [e.shown(kinds) for e in idx.list(number)]
        pages = page_rows(rows, kind_names=kinds, dial_format="e164", outside_prefix="0", region="FR", sort=sort)
        assert [(r.name, r.telephone) for r in pages] == list(zip(shown, orders[lang]))  # page_rows == the phones
    if sort == "name":
        assert [e.shown(kind_names("de")) for e in idx.list(number)] == [
            "Arnaud Zoé", "Dupont Jean", "DUPONT jean (priv)", "Dupont Jean (mob)", "Dupont Jean (Büro)",
            "Dupont Jeanne",
        ]  # not the alphabetical order of the German suffixes (Büro < mob < priv)
        assert [e.shown(kind_names("fr"))[-5:] for e in idx.list(number)][2:5] == ["(dom)", "(mob)", "(pro)"]


def test_the_config_page_names_the_kinds_in_the_pages_language(web):  # noqa: F811
    test_client, state, *_ = web
    source = state.store.add_source("+33140000101", "csv", "Clients", contacts=DUPONT[:3])
    login(test_client)
    for path in ("/ui/n/33140000101", f"/ui/src/{source}"):  # the pages' language: English
        page = html.unescape(test_client.get(path).text)
        assert "<td>Dupont Jean (work)</td>" in page, path
        assert f"<td>DUPONT jean ({kind_names('en')['home']})</td>" in page, path


def test_a_generated_sources_preview_names_the_kinds_in_the_pages_language(web):  # noqa: F811
    from tests.test_users import ready
    from tests.test_web import ORIGIN, csrf_of, new_form

    lang = "en"  # the pages' language
    test_client, state, admin = ready(web)
    form = {"csrf": csrf_of(admin), "form": new_form(admin), "action": "preview", "kind": "cucm_users",
            "name": "Équipe", "ldap": ["", "LDS-A"], "all-ldap": "0", "local": "0", "number": ["", "telephone", "mobile"],
            "partition": "", "names": "{lastname} {firstname}", "fixes": "", "dial": "dn"}
    shown = html.unescape(test_client.post("/ui/n/33140000101/src/new", data=form,
                                           headers=ORIGIN,
                                           files={"file": ("", b"", "application/octet-stream")}).text)
    kinds = kind_names(lang)
    assert f"<td>Dupont Jean ({kinds['work']})</td>" in shown, lang  # work
    assert f"<td>Dupont Jean ({kinds['mobile']})</td>" in shown, lang
    # The page's help names them as a phone in the page's language does.
    topic = html.unescape(test_client.get("/ui/help/sources").text)
    assert ", ".join(f"“({kinds[k]})”" for k in ("mobile", "home", "work")) in topic, lang


def test_deleting_a_shared_directory_quotes_what_phones_show_in_the_pages_language(web):  # noqa: F811
    from ciscoapps_client.reading import read

    from tests.test_web import ORIGIN

    gone = "“Directory deleted”"  # what an English phone shows, quoted in the pages' language
    test_client, state, _, _admin = web
    key = state.store.add_shared("Fournisseurs")
    login(test_client)
    done = read(test_client.get(f"/ui/s/{key}/delete")).press(test_client, "Delete", headers=ORIGIN)
    assert done.status_code == 303  # CUCM's services not read (no job in tests): it may have one
    assert gone in html.unescape(test_client.get("/ui/s/").text)


# ----- the command line --------------------------------------------------------------------


def test_phone_prints_the_screen_language_and_why(tmp_path, capsys):
    from tests.test_cli import make, run

    cases = [
        ([], "fr (fr_FR, enterprise parameter Default User Locale)"),
        ([own("SEP000000000002", cdc="3")], "de (de_DE, common device configuration)"),
        ([own("SEP000000000002", phone="5")], "fr (it_IT, phone: no Cisco PDM texts in it, Default Screen Language)"),
    ]
    for locale_rows, expected in cases:
        cfg, ctx = make(tmp_path)
        cfg = dataclasses.replace(cfg, phones=dataclasses.replace(cfg.phones, language="fr"))
        ctx._axl.user_locale_rows, ctx._axl.locale_rows = LOCALES, locale_rows
        assert run(cli.cmd_phone, cfg, ctx, name="SEP000000000002") == 0
        assert f"\nScreen language: {expected}\n" in capsys.readouterr().out


def test_check_lists_the_user_locales_after_the_inventory(tmp_path, capsys, monkeypatch):
    from tests.test_cli import make, run
    from tests.test_stalwart_cli import CheckAxl

    async def services(axl):
        raise soap.CucmError("not read in this test")

    async def probe(axl):
        return []

    class Ris:
        async def select(self, names):
            return SimpleNamespace(devices={}, complete=True, problems=[])

    monkeypatch.setattr(cli, "load_services", services)
    monkeypatch.setattr(cli, "probe_catalog", probe)
    cfg, ctx = make(tmp_path)
    cfg = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, admin_base_url=""))
    ctx._axl, ctx._ris = CheckAxl(), Ris()
    assert run(cli.cmd_check, cfg, ctx, login=False) == 0
    lines = capsys.readouterr().out.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("Inventory      "))
    assert lines[at + 1] == "User Locales   en_US, fr_FR installed; Default User Locale fr_FR"
    assert any("deviceprofile 1" in line for line in lines)  # typedeviceprofile 1 "User Profile" is checked


def test_check_says_what_phones_get_when_the_locales_are_partly_known():
    cfg = SimpleNamespace(phones=SimpleNamespace(language="en"))
    inv = inventory(own(PHONE), default=[])
    assert cli.user_locales_line(inv, cfg) == (
        "de_DE, en_GB, en_US, es_CO, fr_FR, it_IT installed; Default User Locale unknown: phones without a User "
        "Locale show en; Cisco PDM has no screens in it_IT: such phones show the Default Screen Language (en)")
    assert cli.user_locales_line(inventory(installed=[]), cfg).startswith("none read (see the note above); ")
