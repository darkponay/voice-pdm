"""Additional directories: each a CUCM IP Phone Service of its own, managed by Cisco PDM's admins."""

import sqlite3

import pytest
from ciscoapps_client import lists, texts
from ciscoapps_client.reading import read

from ciscopdm import cli
from ciscopdm.contacts import Contact
from ciscopdm import store as store_module
from ciscopdm.web import views
from ciscopdm.store import MAX_SHARED, MIGRATIONS, SHARED_ALPHABET, Store, StoreError, _statements, is_shared
from tests.test_cli import make, run
from tests.test_phone import get, state  # noqa: F401 - pytest fixture
from tests.conftest import K1, K2, K3, KEYS
from tests.test_subscriptions import publish
from tests.test_web import (  # noqa: F401 - web: a pytest fixture
    BASE,
    CSV,
    ORIGIN,
    after,
    confirm,
    csrf_of,
    login,
    new_form,
    no_inline_script,
    page,
    web,
)

PEOPLE = [Contact("Plombier Dupont", "+33472000000", True, "work"), Contact("SAMU", "15", False)]


# ----- store ------------------------------------------------------------------


def test_an_existing_database_is_upgraded(tmp_path):
    path = tmp_path / "db"
    db = sqlite3.connect(path)
    for statement in _statements(MIGRATIONS[0]):
        db.execute(statement)
    db.execute("PRAGMA user_version = 1")
    db.execute("INSERT INTO directory (number, label, updated_at) VALUES ('+33140000101', 'Bureau', 'x')")
    db.commit()
    db.close()
    store = Store(path)
    assert store.labels() == {"+33140000101": "Bureau"}  # kept
    assert store.add_shared("Fournisseurs") == K1
    store.close()


def test_keys_are_drawn_at_random_and_never_used_twice(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    assert [store.add_shared("A"), store.add_shared("B")] == [K1, K2]
    store.remove_shared(K2)
    assert store.gone_shared() == {K2}
    drawn = iter([K1, K2, K3])  # the draw gives a key in use, then a deleted one: both are skipped
    monkeypatch.setattr(store_module, "new_shared_key", lambda: next(drawn))
    assert store.add_shared("C") == K3  # an old phone page or CUCM service must not open another directory
    assert [r.label for r in store.shared_directories()] == ["A", "C"]
    store.close()


def test_the_real_keys_are_random_unguessable_and_easy_to_copy():
    keys = {store_module.random_shared_key() for _ in range(200)}
    assert len(keys) == 200  # 32^12 possible keys
    for key in keys:
        assert len(key) == 12 and set(key) <= set(SHARED_ALPHABET) and is_shared(key)
        assert not set(key) & set("01lo")  # no look-alikes when copied into CUCM by hand
        assert any(c.isalpha() for c in key)  # never mistaken for a number
    assert not is_shared("234567892345")  # digits only: a number, not a key
    for bad in ("s1", "S" * 12, "sharedkeyad2x", "sharedkeyad", "sharedkeyao2", "sharedkeyad1", "sharedkeyad2\n"):
        assert not is_shared(bad)

def test_names_are_checked(tmp_path):
    store = Store(tmp_path / "db")
    store.add_shared("Fournisseurs")
    for bad in ("", "   ", "x" * 33, "fournisseurs ", "FOURNISSEURS"):
        with pytest.raises(StoreError):
            store.add_shared(bad)
    key = store.add_shared("Urgences")
    store.set_label(key, "Urgences et sites")
    assert store.labels()[key] == "Urgences et sites"
    for bad in (None, "", "Fournisseurs"):
        with pytest.raises(StoreError):
            store.set_label(key, bad)
    store.close()


def test_unknown_shared_keys_are_refused(tmp_path):
    """A typo in a key must not create an additional directory."""
    store = Store(tmp_path / "db")
    with pytest.raises(StoreError):
        store.ensure_directory(KEYS[-1])
    with pytest.raises(StoreError):
        store.set_label(KEYS[-1], "X")
    with pytest.raises(StoreError):
        store.add_source(KEYS[-1], "csv", "x", contacts=[])
    assert store.labels() == {}
    store.close()


def test_removing_a_shared_directory_removes_its_contacts(tmp_path):
    store = Store(tmp_path / "db")
    key = store.add_shared("Fournisseurs")
    source = store.add_source(key, "csv", "f.csv", contacts=PEOPLE)
    assert store.remove_shared(key) is True
    assert store.source(source) is None and store.snapshot()[2] == {}
    with pytest.raises(StoreError):
        store.remove_shared("+33140000101")  # only additional directories
    store.close()


def test_at_most_max_shared(tmp_path):
    store = Store(tmp_path / "db")
    for i in range(MAX_SHARED):
        store.add_shared(f"A{i}")
    with pytest.raises(StoreError):
        store.add_shared("One too many")
    store.close()


def test_schema_2_upgrade_drops_the_editors_and_gives_s1_a_random_key(tmp_path):
    """The test server's database: s1 "Test commun" with a CSV source, s2 deleted, one editor."""
    path = tmp_path / "db"
    db = sqlite3.connect(path)
    for script in MIGRATIONS[:2]:
        for statement in _statements(script):
            db.execute(statement)
    db.execute("PRAGMA user_version = 2")
    db.execute("UPDATE meta SET value = 3 WHERE key = 'next_shared'")  # s1 exists, s2 was deleted
    db.execute("INSERT INTO directory (number, label, updated_at) VALUES ('s1', 'Test commun', 'x')")
    db.execute("INSERT INTO directory (number, label, updated_at) VALUES ('+33140000101', 'Bureau', 'x')")
    db.execute("INSERT INTO source (number, kind, label, owner, created_at) VALUES ('s1', 'csv', 'Test', 'root', 'x')")
    db.execute("INSERT INTO contact (source_id, name, number, e164) VALUES (1, 'Test Accueil', '+33199001234', 1)")
    db.execute("INSERT INTO shared_editor (userid, added_by, added_at) VALUES ('dlee@example.net', 'root', 'x')")
    db.commit()
    db.close()
    store = Store(path)
    assert store.labels() == {K1: "Test commun", "+33140000101": "Bureau"}  # s1 got a random key
    (source,) = store.sources(K1)
    assert (source.label, source.contacts) == ("Test", 1)
    assert store.gone_shared() == {"s1", "s2"}  # phones still asking for them: “Directory deleted”
    assert store.add_shared("Autre") == K2
    store.close()
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 20
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "shared_editor" not in tables and "shared_gone" in tables
    assert db.execute("SELECT COUNT(*) FROM meta WHERE key = 'next_shared'").fetchone()[0] == 0
    db.close()

def test_replacing_contacts_records_who(tmp_path):
    store = Store(tmp_path / "db")
    source = store.add_source("+33140000101", "csv", "c.csv", owner="gbernard", contacts=PEOPLE)
    store.replace_contacts(source, PEOPLE[:1], by="dlee")
    assert store.source(source).owner == "dlee"
    assert store.source_numbers(source) == {"+33472000000"}
    store.close()


# ----- who sees them ------------------------------------------------------------


def with_shared(state, *labels):  # noqa: F811
    keys = [state.store.add_shared(label) for label in labels]
    state.store.add_source(keys[0], "csv", "f.csv", contacts=PEOPLE)
    state.index = state._build_index()
    return keys


def test_phone_opens_and_searches_a_shared_directory(state):  # noqa: F811
    (key,) = with_shared(state, "Urgences")
    publish(state, key, enterprise=True)  # on every phone
    root = get(state, f"/phone/dir?name=SEP000000000001&d={key}")
    assert root.tag == "CiscoIPPhoneDirectory" and root.find("Title").text == "Urgences"
    assert [e.text for e in root.iter("Name")][:2] == ["Plombier Dupont", "SAMU"]
    assert [e.text for e in get(state, f"/phone/dir?name=SEP000000000001&d={key}&q=samu").iter("Name")][0] == "SAMU"
    assert get(state, f"/phone/search?name=SEP000000000001&d={key}").tag == "CiscoIPPhoneInput"


def test_malformed_shared_keys_are_refused(state):  # noqa: F811
    with_shared(state, "Urgences")
    for d in ("s1", K1.upper(), K1 + "x", K1[:-1], "sharedkeyao2", "sharedkeyad1", "234567892345", "+" + K1):
        assert get(state, f"/phone/dir?name=SEP000000000001&d={d}").find("Title").text == "Accès refusé"


def test_a_deleted_shared_directory_says_so(state):  # noqa: F811
    """Its entry may still be on a menu screen when an editor deletes it."""
    keys = with_shared(state, "Urgences", "Fournisseurs")
    state.store.remove_shared(keys[1])
    state.index = state._build_index()
    root = get(state, f"/phone/dir?name=SEP000000000001&d={keys[1]}")
    assert root.find("Title").text == "Répertoire supprimé"
    assert get(state, f"/phone/search?name=SEP000000000001&d={keys[1]}").find("Title").text == "Répertoire supprimé"


def test_a_shared_directory_opens_on_a_subscribed_phone_from_its_own_url(state):  # noqa: F811
    """Its service's URL (…/phone/dir?d=<key>&name=#DEVICENAME#): CUCM chose the phones that list it.
    The phone must still be registered from the request's address."""
    (key,) = with_shared(state, "Urgences")
    publish(state, key, "SEP000000000004")
    state.registrations.allowed.add(("SEP000000000004", "10.1.1.4"))  # a phone without lines
    root = get(state, f"/phone/dir?d={key}&name=SEP000000000004", ip="10.1.1.4")
    assert root.tag == "CiscoIPPhoneDirectory" and root.find("Title").text == "Urgences"
    assert get(state, f"/phone/dir?d={key}&name=SEP000000000004", ip="10.9.9.9").find("Title").text == "Accès refusé"
    assert get(state, f"/phone/dir?d={K3}&name=SEP000000000004", ip="10.1.1.4").find("Title").text == "Accès refusé"
    assert get(state, f"/phone/dir?d={key}%0A&name=SEP000000000004", ip="10.1.1.4").find("Title").text == "Accès refusé"

def test_the_same_order_everywhere(tmp_path):
    """Accented names sort as people expect ("É" with "E"), on the config page and in the CLI."""
    store = Store(tmp_path / "db")
    for label in ("zoo", "Électriciens", "Fournisseurs", "Ecole"):
        store.add_shared(label)
    labels = store.labels()
    assert [labels[r.number] for r in store.shared_directories()] == ["Ecole", "Électriciens", "Fournisseurs", "zoo"]
    assert [k for k, _ in store.shared_labels()] == [r.number for r in store.shared_directories()]
    store.close()

def test_names_are_cleaned_and_compared_without_accents(tmp_path):
    store = Store(tmp_path / "db")
    key = store.add_shared("  Électriciens\t du  site ")
    assert store.labels()[key] == "Électriciens du site"
    with pytest.raises(StoreError):
        store.add_shared("ELECTRICIENS DU SITE")  # looks the same on a phone
    with pytest.raises(StoreError):
        store.add_shared("\u200b\x07")  # nothing visible
    assert store.add_shared(" " + "x" * 32 + " ")  # 32 characters once cleaned
    store.close()


# ----- config page --------------------------------------------------------------


def test_shared_pages_need_a_login(web):  # noqa: F811
    client, state, *_ = web
    key = state.store.add_shared("Fournisseurs")
    for path in ("/ui/s/", "/ui/s/new", f"/ui/s/{key}"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == "https://testserver/?app=cisco-pdm"


def test_an_admin_creates_fills_renames_and_deletes(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    assert ("Additional Directory", f"{BASE}/s/") in page(client, "/ui/n/").menus["Directory"]  # every admin has the menu
    shown = page(client, "/ui/s/")
    assert (shown.status_code, shown.title, shown.rows) == (200, "Find and List Additional Directories", [])
    assert shown.empty == "No additional directory yet." and shown.link("Add New") == f"{BASE}/s/new"
    new = page(client, "/ui/s/new")
    assert new.status_code == 200 and new.toolbar == ["Save"] and new.related == [("shared", "Back To Find/List")]

    created = client.post("/ui/s/new", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "Fournisseurs"}, headers=ORIGIN)
    assert created.status_code == 303 and created.headers["location"] == f"{BASE}/s/{K1}"
    shown = page(client, f"/ui/s/{K1}")
    assert shown.title == "Additional Directory Configuration" and "CUCM Service" in shown.groups
    assert shown.status == [("info", texts.ADDED), ("info", (  # what is left to do, once
        "To show it on phones, publish it to CUCM (“Publish to CUCM” below), then subscribe the phones to its service."))]
    # The URL to paste into a CUCM IP Phone Service; the steps in CUCM are in the page's help.
    assert shown.values["Service URL"] == f"http://svc.example.net/pdm/phone/dir?d={K1}&name=#DEVICENAME#"
    topic = page(client, "/ui/help/shared-directories").root.text
    assert "Subscribe/Unsubscribe Services" in topic and "of type Directories" in topic and "Apply Config on the phones" in topic
    assert shown.link("Add a New Source") == f"{BASE}/s/{K1}/src/new"  # Association
    assert shown.toolbar == shown.bottom == ["Save", "Delete", "Add New"]

    renamed = client.post(
        f"/ui/s/{K1}/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "Fournisseurs Paris"}, headers=ORIGIN
    )
    assert renamed.status_code == 303 and state.store.labels()[K1] == "Fournisseurs Paris"
    added = client.post(
        f"/ui/s/{K1}/src/new",
        data={"csrf": csrf_of(admin), "form": new_form(admin), "name": "Liste", "kind": "csv"},
        files={"file": ("f.csv", CSV, "text/csv")},
        headers=ORIGIN,
    )
    (source,) = state.store.sources(K1)
    assert added.status_code == 303 and added.headers["location"] == f"{BASE}/src/{source.id}"
    assert (source.label, source.contacts, source.owner) == ("Liste", 2, "gbernard")
    assert page(client, f"/ui/src/{source.id}").related[:2] == [(f"s{K1}", "Back To Directory"),
                                                                ("shared", "Back To Find/List")]

    asked = page(client, f"/ui/s/{K1}/delete")
    # CUCM's services not read yet (no job in tests): it may have one.
    assert asked.status_code == 200 and asked.values["CUCM Services"] == "not read from CUCM yet"
    assert "if one of them opens a deleted directory, delete it in CUCM too" in " ".join(t for _, t in asked.status)
    assert (asked.values["Display Name"], asked.values["ID"], asked.values["Contacts"]) == ("Fournisseurs Paris", K1, "2")
    assert K1 in state.store.labels()  # not yet
    done = confirm(client, asked)
    assert done.status_code == 303 and done.headers["location"] == BASE + "/s/"
    assert after(client, done).status == [("warning", views.SERVICES_UNKNOWN), ("info", texts.DELETED)]
    assert state.store.labels() == {} and state.store.source(source.id) is None
    assert client.get(f"/ui/s/{K1}").status_code == 404 and client.get(f"/ui/src/{source.id}").status_code == 404
    assert client.get("/ui/go?to=s" + K2).headers["location"] == f"{BASE}/s/{K2}"  # the shape of a key only


def test_new_shared_directory_needs_a_free_name(web):  # noqa: F811
    client, state, _, admin = web
    state.store.add_shared("Fournisseurs")
    login(client)
    name = "Display Name on Phone"
    for label, error in (("", texts.required(name)), ("FOURNISSEURS", texts.not_unique(name)),
                         ("x" * 33, texts.too_long(name, 32))):
        response = client.post("/ui/s/new", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": label}, headers=ORIGIN)
        shown = read(response)
        assert response.status_code == 400 and shown.problems == {"label": error} and shown.focus == "label"
        assert shown.status == [("error", f"Add failed. {error}")] and shown.values[name] == label
    assert len(state.store.labels()) == 1
    renamed = client.post(
        f"/ui/s/{K1}/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": ""}, headers=ORIGIN
    )
    assert renamed.status_code == 400 and state.store.labels()[K1] == "Fournisseurs"
    assert read(renamed).problems == {"label": texts.required(name)}
    assert read(renamed).status == [("error", f"Update failed. {texts.required(name)}")]
    assert client.post("/ui/s/new", data={"csrf": csrf_of(admin), "form": new_form(admin)}, headers=ORIGIN).status_code == 400


def test_a_directory_deleted_meanwhile_gives_a_message_not_an_error(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    real_key = admin._key

    async def deleted_after_the_check(session, request):  # another admin deletes it during the upload
        key = await real_key(session, request)
        state.store.remove_shared(key)
        return key

    admin._key = deleted_after_the_check
    for action, data in (("src/new", {"kind": "csv"}), ("save", {"label": "Autre nom"})):
        key = state.store.add_shared("Fournisseurs")
        response = client.post(
            f"/ui/s/{key}/{action}",
            data={"csrf": csrf_of(admin), "form": new_form(admin), **data},
            files={"file": ("f.csv", CSV, "text/csv")} if action == "src/new" else None,
            headers=ORIGIN,
        )
        assert response.status_code == 303 and response.headers["location"] == BASE + "/s/"
        assert state.store.labels() == {}  # nothing recreated
    admin._key = real_key
    assert "changed or deleted meanwhile" in page(client, "/ui/s/").root.text


def test_a_source_deleted_meanwhile_gives_a_message_not_an_error(web):  # noqa: F811
    client, state, _, admin = web
    login(client)
    key = state.store.add_shared("Fournisseurs")
    source = state.store.add_source(key, "csv", "Liste", contacts=[])
    real_form = admin.read_form

    async def deleted_after_the_check(request, session, **kw):  # another admin deletes it meanwhile
        result = await real_form(request, session, **kw)
        state.store.remove_source(source)
        return result

    admin.read_form = deleted_after_the_check
    response = client.post(
        f"/ui/src/{source}/save",
        data={"csrf": csrf_of(admin), "form": new_form(admin), "name": "Autre"},
        files={"file": ("f.csv", CSV, "text/csv")},
        headers=ORIGIN,
    )
    admin.read_form = real_form
    assert response.status_code == 303 and response.headers["location"] == BASE + "/s/"
    assert state.store.sources(key) == []  # nothing recreated
    assert ("error", views.SOURCE_GONE) in page(client, "/ui/s/").status


def test_a_404_under_shared_leads_back_to_the_shared_list(web):  # noqa: F811
    client, state, *_ = web
    state.store.add_shared("Fournisseurs")
    login(client)
    shown = page(client, "/ui/s/9")
    assert shown.status_code == 404 and shown.title == "Additional Directory Configuration"
    assert shown.related == [("shared", "Back To Find/List")] and shown.toolbar == []
    shown = page(client, "/ui/n/33999999999")
    assert shown.status_code == 404 and shown.related == [("lines", "Back To Find/List")]
    assert shown.status == [("error", texts.gone("33999999999"))]


def test_premium_rate_numbers_are_flagged(web):  # noqa: F811
    client, state, _, admin = web
    state.store.add_shared("Fournisseurs")
    login(client)
    response = client.post(
        f"/ui/s/{K1}/src/new",
        data={"csrf": csrf_of(admin), "form": new_form(admin), "kind": "csv"},
        files={"file": ("f.csv", "Nom;Numéro\nVoyance;08 99 23 45 67\nPlombier;04 72 00 00 00\n".encode(), "text/csv")},
        headers=ORIGIN,
    )
    (warning,) = [text for kind, text in after(client, response).status if kind == "warning"]
    assert "1 premium-rate number" in warning and "+33899234567" in warning


def test_several_additional_directories_are_deleted_after_one_question(web):  # noqa: F811
    client, state, *_ = web
    login(client)
    a, b, c = (state.store.add_shared(label) for label in ("Clients", "Fournisseurs", "Urgences"))
    state.store.add_source(b, "csv", "Liste", contacts=PEOPLE)
    shown = page(client, "/ui/s/")
    assert shown.toolbar == ["Add New", "Select All", "Clear All", "Delete Selected"]
    assert shown.press(client, "Delete Selected", headers=ORIGIN).status_code == 303
    shown = page(client, "/ui/s/")
    assert shown.status == [("error", texts.none_selected("Additional Directories"))]
    keys = {lists.split_key(n.attrs["value"])[0]: n.attrs["value"] for n in shown.root.all("input", name="selected")}
    asked = shown.press(client, "Delete Selected", headers=ORIGIN, tick=list(keys.values()))
    assert asked.status_code == 200 and texts.delete_several("Additional Directories") in asked.root.text
    rows = [[td.text for td in tr.all("td")] for tr in asked.groups["Additional Directories to Delete"].all("tr")]
    assert [r for r in rows if r] == [["Clients", a, "not read from CUCM yet", "0", "0"],
                                      ["Fournisseurs", b, "not read from CUCM yet", "1", "2"],
                                      ["Urgences", c, "not read from CUCM yet", "0", "0"]]
    assert len(state.store.labels()) == 3  # not yet
    state.store.remove_shared(a)  # another admin...
    state.store.set_label(c, "Numéros d'urgence")  # ...and what this question did not show
    done = after(client, confirm(client, asked))
    assert state.store.labels() == {c: "Numéros d'urgence"} and state.store.sources(b) == []
    assert ("info", texts.records_deleted(1)) in done.status
    assert [text for kind, text in done.status if kind == "error"] == [
        texts.gone(a), views.CHANGED_SINCE.format(record=c)]


def test_number_pages_still_work_with_shared_ones_around(web):  # noqa: F811
    client, state, _, admin = web
    state.store.add_shared("Fournisseurs")
    login(client)
    assert client.get("/ui/n/33140000101").status_code == 200
    assert client.get("/ui/s/abc").status_code == 404 and client.get("/ui/s/0").status_code == 404
    for path in ("/ui/s/", f"/ui/s/{K1}", "/ui/s/new"):
        text = client.get(path).text
        assert " style=" not in text and no_inline_script(text)


# ----- command line -----------------------------------------------------------------


def test_cli_shared_commands(tmp_path, capsys):
    csv_file = tmp_path / "urgences.csv"
    csv_file.write_text("SAMU;15\nPompiers;18\n", encoding="utf-8")
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_shared_add, cfg, ctx, label="Urgences") == 0
    assert f"{K1}: additional directory 'Urgences' created" in capsys.readouterr().out
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_csv_import, cfg, ctx, number=K1, file=str(csv_file), name=None, replace=None) == 0
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_shared_label, cfg, ctx, key=K1.upper(), label="Urgences et sites") == 0
    cfg, ctx = make(tmp_path)
    with pytest.raises(StoreError):  # an additional directory keeps a name
        run(cli.cmd_directory_label, cfg, ctx, number=K1, label=None)
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_shared_list, cfg, ctx) == 0
    out = capsys.readouterr().out
    assert K1 in out and "Urgences et sites" in out and "2 contacts" in out
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_phone, cfg, ctx, name="SEP000000000004") == 0
    out = capsys.readouterr().out
    assert "Line directories: none (no line with a +E.164 number)" in out and f"{K1} Urgences et sites" in out
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_shared_url, cfg, ctx, key=K1) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"http://svc.example.net/pdm/phone/dir?d={K1}&name=#DEVICENAME#\n")
    assert "Service Type: Directories" in out and "Enterprise Subscription" in out

    cfg, ctx = make(tmp_path)
    with pytest.raises(cli.ConfigError):  # not a terminal: no question, so --yes is needed
        run(cli.cmd_shared_remove, cfg, ctx, key=K1, yes=False)
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_shared_remove, cfg, ctx, key=K1, yes=True) == 0
    cfg, ctx = make(tmp_path)
    with pytest.raises(cli.ConfigError):  # already gone: an error, not a traceback
        run(cli.cmd_shared_remove, cfg, ctx, key=K1, yes=True)
    cfg, ctx = make(tmp_path)
    with pytest.raises(cli.ConfigError):
        run(cli.cmd_csv_import, cfg, ctx, number=K1, file=str(csv_file), name=None, replace=None)


@pytest.mark.parametrize("answer, removed", [
    ("y", True), ("yes", True), (" YES \n", True),
    ("", False), ("n", False), ("o", False), ("oui", False), ("ja", False),  # English only: y or yes
])
def test_cli_shared_remove_asks_in_a_terminal(tmp_path, monkeypatch, capsys, answer, removed):
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_shared_add, cfg, ctx, label="Urgences") == 0
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    questions = []
    monkeypatch.setattr("builtins.input", lambda prompt: questions.append(prompt) or answer)
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_shared_remove, cfg, ctx, key=K1, yes=False) == (0 if removed else 1)
    assert questions == [f"Remove {K1} 'Urgences' and its 0 contacts? [y/N] "]
    assert capsys.readouterr().out.endswith(f"{K1}: removed\n" if removed else "nothing removed\n")
    store = Store(cfg.database.path)
    try:
        assert (K1 in store.labels()) is not removed
    finally:
        store.close()


def test_cli_parses_shared_commands():
    parser = cli._parser()
    assert parser.parse_args(["additional", "add", "Fournisseurs"]).func is cli.cmd_shared_add
    assert parser.parse_args(["additional", "remove", "s1", "--yes"]).yes is True
    with pytest.raises(SystemExit):  # editors are gone: CUCM's groups decide (cisco-pdm admins)
        parser.parse_args(["additional", "editors", "list"])
    with pytest.raises(SystemExit):  # the group's old name: no alias
        parser.parse_args(["shared", "list"])


def test_cli_never_reads_a_mistyped_key_as_a_number(tmp_path):
    """Phone number parsing turns letters into keypad digits: "gtj260ruwnve" would be +33 2 60 78 96 83."""
    cfg, ctx = make(tmp_path)
    for typo in ("gtj260ruwnve", "338tswb5akx", K1[:-1], K1.replace("a", "o"), "s1"):
        with pytest.raises(cli.ConfigError, match="not an additional directory's key"):
            cli._directory_arg(cfg, ctx, typo)
    with pytest.raises(cli.ConfigError, match="random keys now"):
        cli._directory_arg(cfg, ctx, "S1")
    assert cli._directory_arg(cfg, ctx, "tel:+33140000101;ext=12") == "+33140000101"  # what to_e164 accepts
    assert cli._directory_arg(cfg, ctx, "01 40 00 01 01") == "+33140000101"
    assert ctx.store.labels() == {}  # nothing created
    ctx.store.close()
