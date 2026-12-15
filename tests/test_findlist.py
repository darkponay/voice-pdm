"""CUCM's Find and List pages on every list of the config page (web/findlist.py): header links that
sort, "Rows per Page" and the pages, the search row (“Administrators” too), and the session's
memory of each list's search, sort and rows per page, used again by “Back To Find/List”.
And CUCM's Status box after an action (web/status.py): “Add successful”, “Update successful”,
“Delete successful” first, the details after; the toolbar's icons; the required-field note
only where a field is required."""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest

from ciscopdm.contacts import Contact
from ciscopdm.web import findlist
from tests.conftest import K1
from tests.test_web import ADMIN_APP, ADMIN_END, BASE, ORIGIN, csrf_of, login, new_form, set_admins, web  # noqa: F401

TEMPLATES = Path(__file__).resolve().parents[1] / "src" / "ciscopdm" / "web" / "templates"
CSS = Path(__file__).resolve().parents[1] / "src" / "ciscopdm" / "web" / "static" / "cisco-pdm.css"
# Each list, with the column it is first sorted by.
LISTS = [("/ui/n/", "/n/", "number"), ("/ui/s/", "/s/", "label"),
         ("/ui/stalwart/servers", "/stalwart/servers", "name"), ("/ui/admins", "/admins", "userid")]


def text(client, path, **params):
    return html.unescape(client.get(path, params=params).text)


def grid(page):
    """The list's table, from its header row."""
    start = page.index('<table class="grid">')
    return page[start:page.index("</table>", start)]


def status_lines(page):
    """The Status box's lines, in order: (icon, text)."""
    box = page[page.index('<fieldset class="status">'):]
    box = box[:box.index("</fieldset>")]
    return re.findall(r'<span class="ci24 ci-(\w+)"></span></td><td>(.*?)</td></tr>', box, re.S)


def shared(state, *labels):
    return [state.store.add_shared(label) for label in labels]


def labels_in(page, wanted):
    """The order in which the list shows these names."""
    table = grid(page)
    return sorted((n for n in wanted if f">{n}</a></td>" in table), key=lambda n: table.index(f">{n}</a></td>"))


# ----- every list ---------------------------------------------------------------------


@pytest.mark.parametrize("path, list_path, first", LISTS)
def test_every_list_has_the_search_row_sort_links_and_rows_per_page(web, path, list_path, first):
    client, *_ = web
    login(client)
    page = text(client, path)
    assert f'<form method="get" action="{BASE}{list_path}" class="filterarea" id="findform">' in page
    assert '<input name="q" type="text" value=""' in page and ">Find</button>" in page
    assert ">Clear Filter</a>" in page
    # "Rows per Page": CUCM's choices, 50 first, joined to the search row's form (no script).
    rows = page[page.index('<select id="rows" name="rows" form="findform">'):]
    rows = rows[:rows.index("</select>")]
    assert re.findall(r'<option value="(\d+)"', rows) == ["25", "50", "100", "150", "200", "250"]
    assert '<option value="50" selected>' in rows and "Rows per Page" in page
    assert '<button type="submit" form="findform">Go</button>' in page
    # The first column is sorted, with CUCM's arrow; its link sorts it the other way.
    assert re.search(rf'<th class="sorted" aria-sort="ascending"><a href="{re.escape(BASE + list_path)}\?'
                     rf'sort={first}&amp;dir=desc">[^<]+</a><span class="sort-asc"></span></th>', client.get(path).text)
    others = re.findall(r'<th><a href="[^"]*\?sort=(\w+)&amp;dir=asc">', client.get(path).text)
    assert others and first not in others  # every other column sorts, ascending first


def test_a_header_sorts_up_then_down(web):
    client, state, _, admin = web
    login(client)
    k1, k2, k3 = shared(state, "Bravo", "alpha", "Charlie")
    for key, count in ((k1, 3), (k2, 1), (k3, 2)):
        state.store.add_source(key, "manual", "x", contacts=[Contact(f"N{i}", f"010000000{i}", False) for i in range(count)])
    names = ("alpha", "Bravo", "Charlie")
    assert labels_in(text(client, "/ui/s/"), names) == ["alpha", "Bravo", "Charlie"]  # without case
    down = text(client, "/ui/s/", sort="label", dir="desc")
    assert labels_in(down, names) == ["Charlie", "Bravo", "alpha"]
    assert '<span class="sort-desc"></span>' in down and 'aria-sort="descending"' in down
    assert f'href="{BASE}/s/?sort=label&dir=asc"' in down  # the sorted column's link: the other way
    assert labels_in(text(client, "/ui/s/", sort="contacts"), names) == ["alpha", "Charlie", "Bravo"]
    assert labels_in(text(client, "/ui/s/", sort="contacts", dir="desc"), names) == ["Bravo", "Charlie", "alpha"]
    odd = text(client, "/ui/s/", sort="nope", dir="sideways")  # unknown: the first sort
    assert labels_in(odd, names) == ["alpha", "Bravo", "Charlie"] and '<span class="sort-asc"></span>' in odd
    # The search row keeps the sort, and a header keeps the search.
    found = text(client, "/ui/s/", field="label", op="contains", q="a", sort="label", dir="desc")
    assert '<input type="hidden" name="sort" value="label">' in found
    assert '<input type="hidden" name="dir" value="desc">' in found
    assert f'href="{BASE}/s/?field=label&op=contains&q=a&sort=contacts&dir=asc"' in found


def test_the_line_directories_sort_by_any_column(web):
    client, state, *_ = web
    login(client)
    numbers = re.findall(r'<td><a href="[^"]*/n/(\d+)">', text(client, "/ui/n/", sort="number", dir="desc"))
    assert numbers == sorted(numbers, reverse=True) and len(numbers) == 5
    for column in ("label", "lines", "phones", "users", "sources", "contacts", "state"):
        assert text(client, "/ui/n/", sort=column).count("sort-asc") == 1


def admins_list(count):
    return ADMIN_END + [{"userid": f"user{i:02}", "displayname": f"User {i:02}", "groupname": "Standard CCM Super Users"}
                        for i in range(count)]


def test_rows_per_page_and_the_pages(web):
    client, state, *_ = web
    set_admins(state, ADMIN_APP, admins_list(30))  # 32 administrators
    login(client)
    first = text(client, "/ui/admins")
    assert "(1 - 32 of 32)" in first and "Page 1 of" not in first  # 50 a page
    page1 = text(client, "/ui/admins", rows="25")
    assert "(1 - 25 of 32)" in page1 and "Page 1 of 2" in page1 and '<option value="25" selected>' in page1
    assert f'href="{BASE}/admins?rows=25&p=2"' in page1  # the pages keep the rows per page
    page2 = text(client, "/ui/admins", rows="25", p="2")
    assert "(26 - 32 of 32)" in page2 and "Page 2 of 2" in page2 and "Previous Page" in page2
    assert "(1 - 32 of 32)" in text(client, "/ui/admins", rows="7")  # not one of CUCM's choices: 50
    assert "(1 - 32 of 32)" in text(client, "/ui/admins", rows="²5")


def test_every_list_has_pages(web, monkeypatch):
    client, state, *_ = web
    login(client)
    shared(state, *(f"Répertoire {i:02}" for i in range(30)))
    page = text(client, "/ui/s/", rows="25")
    assert "(1 - 25 of 30)" in page and "Page 1 of 2" in page
    assert "(26 - 30 of 30)" in text(client, "/ui/s/", rows="25", p="2")


def test_the_administrators_can_be_searched(web):
    client, state, *_ = web
    set_admins(state, ADMIN_APP, admins_list(3))
    login(client)

    def found(**params):
        return re.findall(r"<tr class=\"row-(?:even|odd)\">\s*<td>(\w+)", text(client, "/ui/admins", **params))

    assert found() == ["axladmin", "gbernard", "user00", "user01", "user02"]
    assert found(field="userid", op="begins", q="USER") == ["user00", "user01", "user02"]
    assert found(field="name", op="contains", q="bernard") == ["gbernard"]
    assert found(field="name", op="empty") == ["axladmin"]  # an application user has no name
    assert found(field="group", op="contains", q="super") == ["axladmin", "gbernard", "user00", "user01", "user02"]
    assert found(field="group", op="contains", q="web.admin_users") == []
    assert found(sort="userid", dir="desc") == ["user02", "user01", "user00", "gbernard", "axladmin"]
    none = text(client, "/ui/admins", q="zzz")
    assert "No administrator matches the search." in none
    assert "5 administrators" in none or "5 administrator" in none  # the status still counts the whole list


# ----- the session keeps each list's search, sort and rows per page -------------------------


def test_the_last_search_is_kept_for_the_session(web):
    client, state, _, admin = web
    login(client)
    shared(state, "Bravo", "alpha", "Charlie")
    names = ("alpha", "Bravo", "Charlie")
    searched = text(client, "/ui/s/", field="label", op="contains", q="a", sort="label", dir="desc", rows="25")
    assert labels_in(searched, names) == ["Charlie", "Bravo", "alpha"]
    client.get("/ui/s/", params={"field": "label", "op": "begins", "q": "b", "sort": "label", "dir": "desc",
                                 "rows": "25"})
    # Opened again from the menu: as last seen.
    again = text(client, "/ui/s/")
    assert labels_in(again, names) == ["Bravo"] and 'value="b"' in again
    assert '<option value="25" selected>' in again and '<span class="sort-desc"></span>' in again
    # "Back To Find/List" leads there too.
    back = client.get("/ui/go", params={"to": "shared"})
    assert back.status_code == 303 and back.headers["location"] == f"{BASE}/s/"
    assert labels_in(text(client, "/ui/s/"), names) == ["Bravo"]
    # Each list keeps its own: the line directories' list is not searched.
    own = text(client, "/ui/n/")
    assert "(1 - 5 of 5)" in own and 'value="b"' not in own
    # “Clear Filter”: the whole list, in the same sort and rows per page; kept so.
    assert f'href="{BASE}/s/?q=&sort=label&dir=desc&rows=25">Clear Filter</a>' in again
    cleared = text(client, "/ui/s/", q="", sort="label", dir="desc", rows="25")
    assert labels_in(cleared, names) == ["Charlie", "Bravo", "alpha"]
    assert labels_in(text(client, "/ui/s/"), names) == ["Charlie", "Bravo", "alpha"]
    # A new session starts afresh.
    client.post("/ui/logout", data={"csrf": csrf_of(admin)}, headers=ORIGIN)
    login(client)
    fresh = text(client, "/ui/s/")
    assert labels_in(fresh, names) == ["alpha", "Bravo", "Charlie"] and '<option value="50" selected>' in fresh


def test_the_list_after_a_delete_keeps_its_search(web):
    client, state, _, admin = web
    login(client)
    k1, *_ = shared(state, "Bravo", "Brest", "Alpha")
    client.get("/ui/s/", params={"field": "label", "op": "begins", "q": "br"})
    done = client.post(f"/ui/s/{k1}/delete", data={"csrf": csrf_of(admin), "form": new_form(admin), "confirm": "1"},
                       headers=ORIGIN)
    assert done.status_code == 303 and done.headers["location"] == f"{BASE}/s/"
    after = text(client, "/ui/s/")
    assert labels_in(after, ("Bravo", "Brest", "Alpha")) == ["Brest"] and 'value="br"' in after
    lines = [t for _, t in status_lines(after)]
    assert lines[0] == "Delete successful" and lines[1].startswith("Additional directory “Bravo” deleted. ")
    # Its own line directories' list: a search kept the same way.
    client.get("/ui/n/", params={"field": "number", "op": "ends", "q": "40000101"})
    lines = text(client, "/ui/n/")
    assert 'value="40000101"' in lines and "(1 - 1 of 1)" in lines


def test_a_listing_reads_only_its_own_values():
    memory = {}
    state = findlist.listing({"field": "x", "op": "y", "q": " a\x00b ", "sort": "z", "dir": "up", "rows": "99"},
                             memory, "l", path="/l", fields=("f",), default_field="f", sorts=("s",), default_sort="s")
    assert (state.field, state.op, state.sort, state.dir, state.rows) == ("f", "begins", "s", "asc", 50)
    assert memory["l"]["q"] == state.query and "\x00" not in state.query
    kept = findlist.listing({}, memory, "l", path="/l", fields=("f",), default_field="f", sorts=("s",),
                            default_sort="s")
    assert kept.query == state.query and kept.searched and kept.page == 1
    huge = findlist.listing({"rows": "9" * 5000, "p": "9" * 5000}, {}, "l", path="/l", fields=("f",),
                            default_field="f", sorts=("s",), default_sort="s")
    assert huge.rows == 50 and huge.page == 1


# ----- CUCM's Status box after an action --------------------------------------------------


def test_the_status_box_opens_with_cucms_line(web):
    client, state, _, admin = web
    login(client)
    created = client.post("/ui/s/new", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "Fournisseurs"},
                          headers=ORIGIN)
    lines = status_lines(text(client, created.headers["location"].removeprefix("https://testserver")))
    assert lines[0] == ("ok", "Add successful") and lines[1][1].startswith("To show it on phones")
    # One save of two settings: CUCM's line once, then each.
    client.post("/ui/n/33140000101/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "Bureau",
                                                "sort": "number"}, headers=ORIGIN)
    lines = status_lines(text(client, "/ui/n/33140000101"))
    assert [t for _, t in lines] == ["Update successful", "Directory name saved.",
                                     "Entries are now sorted by number."]
    client.post("/ui/n/33140000101/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "Bureau",
                                                "label_was": "Bureau", "sort": "number", "sort_was": "number"},
                headers=ORIGIN)
    assert status_lines(text(client, "/ui/n/33140000101")) == [("ok", "Update successful"),
                                                                ("info", "Nothing changed.")]
    source = state.store.add_source(K1, "manual", "Postes", contacts=[Contact("Alice", "7002", False)])
    client.post(f"/ui/src/{source}/delete", data={"csrf": csrf_of(admin), "form": new_form(admin), "confirm": "1"},
                headers=ORIGIN)
    lines = status_lines(text(client, f"/ui/s/{K1}"))
    assert [t for _, t in lines] == ["Delete successful", "Source “Postes” deleted."]
    # A page with nothing done says CUCM's ready line.
    assert status_lines(text(client, f"/ui/s/{K1}")) == [("info", "Status: Ready")]


def test_saving_the_name_alone_says_only_its_line(web):
    client, state, _, admin = web
    login(client)
    client.post("/ui/n/33140000101/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": "Office"},
                headers=ORIGIN)
    assert [t for _, t in status_lines(text(client, "/ui/n/33140000101"))] == ["Update successful",
                                                                              "Directory name saved."]


def test_a_failed_action_has_no_success_line(web):
    client, state, _, admin = web
    login(client)
    shared(state, "A")
    client.post(f"/ui/s/{K1}/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": ""}, headers=ORIGIN)
    lines = status_lines(text(client, f"/ui/s/{K1}"))
    assert lines and lines[0][0] == "error" and not any("successful" in t for _, t in lines)


# ----- the toolbar's icons, the required-field note ----------------------------------------


def test_every_toolbar_item_has_an_icon():
    items = []
    for path in TEMPLATES.glob("*.html"):
        for match in re.finditer(r'class="tb-item">(.*?)</(?:a|button)>', path.read_text(encoding="utf-8")):
            items.append((path.name, match.group(1)))
    assert len(items) > 10
    missing = [(name, item) for name, item in items if not item.startswith('<span class="ci24 ci-')]
    assert not missing, missing
    css = CSS.read_text(encoding="utf-8")
    for name in ("next", "test", "refresh"):
        assert re.search(rf"\.ci-{name} \{{\s*background-image: url\(", css), name
    assert 'url("cucm/Back24.gif"); transform: scaleX(-1)' in css  # CUCM's own arrow, forward


def test_the_required_note_only_where_a_field_is_required(web):
    client, state, *_ = web
    login(client)
    note = "- indicates required item."
    shared(state, "Fournisseurs")
    assert note in text(client, f"/ui/s/{K1}")  # its name is required
    assert note not in text(client, "/ui/n/33140000101")  # a line directory's name is not
    assert note in text(client, "/ui/settings/phones") and note in text(client, "/ui/settings/cucm")
    assert note not in text(client, "/ui/settings/access")  # no field required there
