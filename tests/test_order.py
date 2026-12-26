"""Step 8: the order of a directory's sources (the first source that has a number names it
on the phones) and each directory's sort (by name, or by number)."""

import sqlite3

from voiceapps_client import texts
from voiceapps_client.reading import read

from voicepdm import cli
from voicepdm.contacts import Contact
from voicepdm.phone.index import entry_order, merge_sources
from voicepdm.store import MIGRATIONS, Store, _statements
from voicepdm.web import views
from tests.test_cli import make, run
from tests.test_web import ORIGIN, after, csrf_of, login, new_form, page, web  # noqa: F401 - pytest fixture

NUMBER = "+33140000101"


def entries(shown):
    """The dialed numbers of a page's entries, in their order (a directory's page, or a source's)."""
    group = shown.groups.get("Contacts") or shown.groups["Source Contacts"]
    return [tr.all("td")[1].text for tr in group.all("tr") if len(tr.all("td")) > 1]


def test_an_existing_database_keeps_its_sources_order(tmp_path):
    path = tmp_path / "db"
    db = sqlite3.connect(path)
    for statement in _statements(MIGRATIONS[0]):
        db.execute(statement)
    db.execute("PRAGMA user_version = 1")
    db.execute("INSERT INTO directory (number, label, updated_at) VALUES (?, NULL, 'x')", (NUMBER,))
    for sid, label in ((7, "Clients"), (3, "Fournisseurs")):
        db.execute("INSERT INTO source (id, number, kind, label, created_at) VALUES (?, ?, 'csv', ?, 'x')",
                   (sid, NUMBER, label))
    db.commit()
    db.close()
    store = Store(path)  # schema 1 -> 5
    assert [s.label for s in store.sources(NUMBER)] == ["Fournisseurs", "Clients"]  # by id, as before
    assert store.directory_sort(NUMBER) == "name"
    assert store.add_source(NUMBER, "csv", "Nouveaux") and store.sources(NUMBER)[-1].label == "Nouveaux"
    store.close()


def test_the_first_source_that_has_a_number_names_it():
    a = [(1, Contact("Accueil", "7000", False)), (1, Contact("Dupont", "7001", False))]
    b = [(2, Contact("Poste 7000", "7000", False)), (2, Contact("Martin", "7002", False))]
    assert [c.name for c in merge_sources(a + b)] == ["Accueil", "Dupont", "Martin"]
    assert [c.name for c in merge_sources(b + a)] == ["Poste 7000", "Martin", "Dupont"]
    # Within one source, entries stay as they are: two people at the same reception number.
    same = [(1, Contact("Dupont", "7000", False)), (1, Contact("Martin", "7000", False))]
    assert [c.name for c in merge_sources(same)] == ["Dupont", "Martin"]


def test_sorted_by_number_short_numbers_come_first_in_numeric_order():
    numbers = ["+33140000101", "7000", "15", "200", "1000", "Accueil"]
    assert sorted(numbers, key=lambda n: entry_order("number", "x", n)) == [
        "15", "200", "1000", "7000", "+33140000101", "Accueil",
    ]
    assert sorted(["b", "a"], key=lambda n: entry_order("name", n, "1")) == ["a", "b"]


def test_moving_sources_changes_which_name_the_phones_show(web):  # noqa: F811
    client, state, _, admin = web
    store = state.store
    first = store.add_source(NUMBER, "csv", "Postes", contacts=[Contact("Poste 7000", "7000", False)])
    second = store.add_source(NUMBER, "manual", "Corrections", contacts=[Contact("Accueil", "7000", False)])
    state.index = state._build_index()
    assert [e.name for e in state.index.list(NUMBER)] == ["Poste 7000"]
    login(client)
    def order(shown):
        """The position of a source, and the buttons that move it: only where it can go."""
        group = shown.groups["Order in the Directory"]
        words = [b.text for b in group.all(class_="content-form-button")]
        return shown.values["Position"].removesuffix(" " + " ".join(words)), words

    shown = page(client, f"/ui/src/{second}")
    assert order(shown) == ("Source [2] of 2", ["Move Up"])
    assert order(page(client, f"/ui/src/{first}")) == ("Source [1] of 2", ["Move Down"])
    assert "name given by the source “Postes”, placed before" in shown.groups["Source Contacts"].text
    moved = client.post(f"/ui/src/{second}/move", data={"csrf": csrf_of(admin), "form": new_form(admin), "to": "up"},
                        headers=ORIGIN)
    assert moved.status_code == 303
    assert [s.id for s in store.sources(NUMBER)] == [second, first]
    state.index = state._build_index()
    assert [e.name for e in state.index.list(NUMBER)] == ["Accueil"]  # the typed name wins now
    shown = page(client, f"/ui/src/{second}")
    assert order(shown) == ("Source [1] of 2", ["Move Down"]) and shown.status == [("info", texts.UPDATED)]
    assert "also in “Postes”" in shown.groups["Source Contacts"].text
    again = client.post(f"/ui/src/{second}/move", data={"csrf": csrf_of(admin), "form": new_form(admin), "to": "up"},
                        headers=ORIGIN)
    assert again.status_code == 303 and after(client, again).status == [("info", texts.NO_CHANGE)]  # already the first
    assert "Source [1] - Corrections" in page(client, "/ui/n/33140000101").groups["Association"].text  # in this order


def test_a_directory_sorted_by_number_on_the_phone_and_the_page(web):  # noqa: F811
    client, state, _, admin = web
    store = state.store
    store.add_source(NUMBER, "manual", "Postes", contacts=[
        Contact("Alice", "7002", False), Contact("Bruno", "7001", False), Contact("Zoé", "15", False),
    ])
    login(client)
    assert page(client, "/ui/n/33140000101").values["Entry Sorting"] == "By name"
    saved = client.post("/ui/n/33140000101/save", headers=ORIGIN,
                        data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "", "sort": "number"})
    assert saved.status_code == 303 and store.directory_sort(NUMBER) == "number"
    state.index = state._build_index()
    assert [e.telephone for e in state.index.list(NUMBER)] == ["15", "7001", "7002"]
    shown = page(client, "/ui/n/33140000101")
    assert shown.status == [("info", texts.UPDATED)] and shown.values["Entry Sorting"] == "By number"
    assert entries(shown) == ["15", "7001", "7002"]
    refused = client.post("/ui/n/33140000101/save", headers=ORIGIN,
                            data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "", "sort": "bogus"})
    assert refused.status_code == 400 and store.directory_sort(NUMBER) == "number"  # not a choice of the page
    unchanged = client.post("/ui/n/33140000101/save", headers=ORIGIN,
                            data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "", "sort": "number"})
    assert after(client, unchanged).status == [("info", texts.NO_CHANGE)]


def test_cli_moves_sources_and_sorts_directories(tmp_path, capsys):
    cfg, ctx = make(tmp_path)
    a = ctx.store.add_source(NUMBER, "csv", "A", contacts=[])
    b = ctx.store.add_source(NUMBER, "csv", "B", contacts=[])
    assert run(cli.cmd_source_move, cfg, ctx, id=b, direction="up") == 0
    cfg, ctx = make(tmp_path)
    assert [s.id for s in ctx.store.sources(NUMBER)] == [b, a]
    assert run(cli.cmd_source_move, cfg, ctx, id=b, direction="up") == 0
    assert "already first" in capsys.readouterr().out
    cfg, ctx = make(tmp_path)
    assert run(cli.cmd_directory_sort, cfg, ctx, number=NUMBER, sort="number") == 0
    cfg, ctx = make(tmp_path)
    assert ctx.store.directory_sort(NUMBER) == "number"
    ctx.store.close()


# ----- review fixes -------------------------------------------------------------------


def save_page(client, admin, **data):
    return client.post("/ui/n/33140000101/save", headers=ORIGIN,
                       data={"csrf": csrf_of(admin), "form": new_form(admin), **data})


def test_a_stale_page_writes_only_what_its_admin_changed(web):  # noqa: F811
    client, state, _, admin = web
    store = state.store
    login(client)
    # The page showed “By name” and no name; another admin sorted by number since.
    store.set_sort(NUMBER, "number")
    save_page(client, admin, label="Standard", label_was="", sort="name", sort_was="name")
    assert store.labels()[NUMBER] == "Standard" and store.directory_sort(NUMBER) == "number"  # not undone
    # The page showed “Standard”; another admin renamed it since; this one changes the sort only.
    store.set_label(NUMBER, "Accueil")
    save_page(client, admin, label="Standard", label_was="Standard", sort="name", sort_was="number")
    assert store.labels()[NUMBER] == "Accueil" and store.directory_sort(NUMBER) == "name"


def test_the_name_and_the_sort_are_saved_together_or_not_at_all(web):  # noqa: F811
    client, state, _, admin = web
    store = state.store
    a, b = store.add_shared("Fournisseurs"), store.add_shared("Clients")
    login(client)
    response = client.post(f"/ui/s/{b}/save", headers=ORIGIN, data={
        "csrf": csrf_of(admin), "form": new_form(admin), "label": "Fournisseurs", "label_was": "Clients",
        "sort": "number", "sort_was": "name"})  # the name is taken: nothing is saved
    assert store.labels()[b] == "Clients" and store.directory_sort(b) == "name"
    shown = read(response)
    assert response.status_code == 400 and shown.problems == {"label": texts.not_unique("Display Name on Phone")}
    # What was typed stays, with what the page had shown: a save now does not undo what another admin saves meanwhile.
    assert (shown.values["Display Name on Phone"], shown.values["Entry Sorting"]) == ("Fournisseurs", "By number")
    fields = dict(shown.form("pageform")[2])
    assert (fields["label_was"], fields["sort_was"]) == ("Clients", "name") and a != b


def test_the_pages_list_the_entries_in_the_order_of_the_phones(web):  # noqa: F811
    client, state, *_ = web
    source = state.store.add_source(NUMBER, "manual", "Postes", contacts=[
        Contact("Alice", "7002", False), Contact("Bruno", "7001", False)])
    login(client)
    for path in ("/ui/n/33140000101", f"/ui/src/{source}"):
        assert entries(page(client, path)) == ["7002", "7001"], path
    state.store.set_sort(NUMBER, "number")
    for path in ("/ui/n/33140000101", f"/ui/src/{source}"):
        assert entries(page(client, path)) == ["7001", "7002"], path


def test_moving_a_source_deleted_meanwhile_says_so(web):  # noqa: F811
    client, state, _, admin = web
    source = state.store.add_source(NUMBER, "csv", "A", contacts=[])
    login(client)
    real = admin._source

    async def stale(request):  # the page was shown; another admin deletes the source as this one clicks
        found = await real(request)
        state.store.remove_source(source)
        return found

    admin._source = stale
    moved = client.post(f"/ui/src/{source}/move", data={"csrf": csrf_of(admin), "form": new_form(admin), "to": "up"},
                        headers=ORIGIN)
    admin._source = real
    assert moved.headers["location"].endswith("/n/33140000101")
    assert ("error", views.SOURCE_GONE) in page(client, "/ui/n/33140000101").status


def test_a_conflict_shows_the_other_admins_text(web):  # noqa: F811
    client, state, _, admin = web
    store = state.store
    from voicepdm.sources import manual

    sid = store.add_source(NUMBER, "manual", "Urgences", settings=manual.settings_for("SAMU;15"),
                           contacts=[Contact("SAMU", "15", False)])
    store.update_source(sid, settings=manual.settings_for("Pompiers;18"), contacts=[Contact("Pompiers", "18", False)],
                        revision=0, by="axlReader")
    login(client)
    late = client.post(f"/ui/src/{sid}/save", headers=ORIGIN,
                       data={"csrf": csrf_of(admin), "form": new_form(admin), "name": "Urgences", "text": "Police;17",
                             "revision": "0"}, files={"file": ("", b"", "application/octet-stream")})
    shown = read(late)
    assert late.status_code == 409 and shown.groups["Version Saved by axlReader"].first("pre").text == "Pompiers;18"
    assert shown.root.first("textarea", id="text").text.strip() == "Police;17"
    assert dict(shown.form("pageform")[2])["revision"] == "1"  # Save now replaces their version
