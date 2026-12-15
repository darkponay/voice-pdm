"""The pages' language: English, whatever the browser asks, and nothing to choose on the
pages: no picker, no cookie, no route (the user's choice: as CUCM). There is nothing else
to choose from: only the phone screens have other languages."""

from __future__ import annotations

import re

from tests.test_setup_web import make_service
from tests.test_web import BASE, ORIGIN, login, web  # noqa: F401 (web: a fixture)


def page_language(response) -> str:
    return re.search(r'<html lang="([a-z]+)">', response.text).group(1)


def test_cisco_pdm_ships_its_pages_in_english(web):  # noqa: F811
    client, *_ = web
    page = client.get("/ui/login", headers={"Accept-Language": "fr-FR,fr;q=0.9"})
    assert page_language(page) == "en" and ">Login</button>" in page.text


def test_the_pages_are_in_english_whatever_the_browser_asks(web):  # noqa: F811
    client, *_ = web
    for header in ("fr-FR,fr;q=0.9", "de-DE", "es", ""):
        page = client.get("/ui/login", headers={"Accept-Language": header})
        assert page_language(page) == "en" and ">Login</button>" in page.text, header
    login(client)
    page = client.get("/ui/n/", headers={"Accept-Language": "de-DE,de;q=0.9"})
    assert page_language(page) == "en" and "Logout" in page.text and "Find and List Directories" in page.text


def test_there_is_no_language_to_choose(web):  # noqa: F811
    client, *_ = web
    assert 'name="lang"' not in client.get("/ui/login").text
    login(client)
    page = client.get("/ui/n/").text
    assert 'name="lang"' not in page and f'action="{BASE}/language"' not in page
    header = page[page.index('<div class="hdr-user">'):page.index("</header>")]
    after = header[header.index("Logout"):]
    assert "hdr-sep" not in after and "<select" not in after and "<form" not in after  # as CUCM's: Logout last
    assert client.post("/ui/language", data={"lang": "de"}, headers=ORIGIN).status_code == 404
    client.cookies.set("__Host-cisco-pdm-lang", "de")  # an earlier version's picker: ignored
    assert page_language(client.get("/ui/n/")) == "en"


def test_the_setup_wizard_has_no_picker_either(tmp_path, monkeypatch, caplog):
    t = make_service(tmp_path, monkeypatch, caplog)  # setup mode: nobody can log in
    try:
        page = t.client.get("/ui/setup", headers={"Accept-Language": "de"})
        assert 'name="lang"' not in page.text and page_language(page) == "en"
    finally:
        t.store.close()
