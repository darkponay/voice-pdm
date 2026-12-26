"""CUCM's Find and List pages on every list of the config page: header links that sort, "Rows per Page" and the
pages, the search rows and the session's memory of each list's search, sort and rows per page, used again by “Back To
Find/List” (how they work is tested with the library, in cisco-apps; here, that each list of Cisco PDM uses them).
And CUCM's Status box after an action: “Add successful”, “Update successful”, “Delete successful”, then what is still to
be done or known; the required-field note only where a field is required."""

from __future__ import annotations

import re

import pytest
from ciscoapps_client import texts
from ciscoapps_client.reading import read

from ciscopdm.config import StalwartConfig
from ciscopdm.contacts import Contact
from ciscopdm.web import views
from tests.conftest import K1
from tests.test_web import BASE, ORIGIN, after, csrf_of, login, new_form, page, web  # noqa: F401

# Each list, with the column it is first sorted by, and that column's place.
LISTS = [("/ui/n/", "/n/", "number"), ("/ui/s/", "/s/", "label"),
         ("/ui/stalwart/servers", "/stalwart/servers", "name")]


def shared(state, *labels):
    return [state.store.add_shared(label) for label in labels]


def server(state, name="mail"):
    state.store.add_stalwart_server(StalwartConfig(name, f"https://{name}.example.net", f"cisco-pdm@{name}.example.net"),
                                    "app_" + "a" * 36, by="gbernard")


def names(found):
    """The first column of a list, in its order."""
    return [row[0] for row in found.rows]


def counts(found):
    return found.root.first("span", class_="cuesTableTitleItem").text


def sorted_by(found):
    """(the sorted heading, its direction)"""
    heading = found.root.first("th", aria_sort=True)
    return heading.text, heading.attrs["aria-sort"]


def rows_per_page(found):
    return found.root.first("select", id="rowsPerPageControl").first("option", selected=True).text


# ----- every list ---------------------------------------------------------------------


@pytest.mark.parametrize("path, list_path, first", LISTS)
def test_every_list_has_the_search_row_sort_links_and_rows_per_page(web, path, list_path, first):
    client, state, *_ = web
    login(client)
    server(state)
    shared(state, "Fournisseurs")
    found = page(client, path)
    method, address, _fields = found.form("findform")
    assert (method, address) == ("get", BASE + list_path) and found.status == [("info", texts.READY)]
    assert found.root.first("input", name="q", form="findform").attrs["value"] == ""
    assert [n.text for n in found.root.first("table", id="cuesTableFilter").all(class_="cuesButton")] == [
        "Find", "Clear Filter", "Add Search Parameter", "Remove Search Parameter"]
    assert [o.text for o in found.root.first("select", id="rowsPerPageControl").all("option")] == [
        "25", "50", "100", "150", "200", "250"] and rows_per_page(found) == "50"
    # The first column is sorted; its link sorts it the other way, and every other column's sorts by it.
    assert sorted_by(found) == (found.headings[0], "ascending")
    links = [th.first("a").attrs["href"] for th in found.root.first("table", class_="cuesTableBg").all("th", scope="col")]
    assert links[0] == f"{BASE}{list_path}?sort={first}&dir=desc&at=sort" and len(links) == len(found.headings)
    assert all(re.fullmatch(rf"{re.escape(BASE + list_path)}\?sort=\w+&dir=asc&at=sort", link) for link in links[1:])


def test_a_header_sorts_up_then_down(web):
    client, state, _, admin = web
    login(client)
    k1, k2, k3 = shared(state, "Bravo", "alpha", "Charlie")
    for key, count in ((k1, 3), (k2, 1), (k3, 2)):
        state.store.add_source(key, "manual", "x", contacts=[Contact(f"N{i}", f"010000000{i}", False) for i in range(count)])
    assert names(page(client, "/ui/s/")) == ["alpha", "Bravo", "Charlie"]  # without case
    down = page(client, "/ui/s/", sort="label", dir="desc")
    assert names(down) == ["Charlie", "Bravo", "alpha"] and sorted_by(down) == ("Display Name", "descending")
    assert names(page(client, "/ui/s/", sort="contacts")) == ["alpha", "Charlie", "Bravo"]
    assert names(page(client, "/ui/s/", sort="contacts", dir="desc")) == ["Bravo", "Charlie", "alpha"]
    odd = page(client, "/ui/s/", sort="nope", dir="sideways")  # unknown: the first sort
    assert names(odd) == ["alpha", "Bravo", "Charlie"] and sorted_by(odd) == ("Display Name", "ascending")
    # The search row keeps the sort, and a header keeps the search.
    found = page(client, "/ui/s/", field="label", op="contains", q="a", sort="label", dir="desc")
    assert {("sort", "label"), ("dir", "desc")} <= set(found.form("findform")[2])
    assert found.link("Contacts") == f"{BASE}/s/?field=label&op=contains&q=a&sort=contacts&dir=asc&at=sort"


def test_the_line_directories_sort_by_any_column(web):
    client, state, *_ = web
    login(client)
    numbers = names(page(client, "/ui/n/", sort="number", dir="desc"))
    assert numbers == sorted(numbers, reverse=True) and len(numbers) == 5
    headings = page(client, "/ui/n/").headings
    for place, column in enumerate(("number", "label", "lines", "phones", "users", "sources", "contacts", "state")):
        found = page(client, "/ui/n/", sort=column)
        assert sorted_by(found) == (headings[place], "ascending") and len(found.rows) == 5


def test_rows_per_page_and_the_pages(web):
    client, state, *_ = web
    login(client)
    shared(state, *(f"Group {i:02}" for i in range(32)))
    first = page(client, "/ui/s/")
    assert counts(first) == "(1 - 32 of 32)" and first.root.first("input", id="pageNumber") is None  # 50 a page
    page1 = page(client, "/ui/s/", rows="25")
    assert counts(page1) == "(1 - 25 of 32)" and rows_per_page(page1) == "25"
    flipper = page1.root.first("form", class_="content-pageflipper")
    assert "of 2" in flipper.text and flipper.first("input", id="pageNumber").attrs["value"] == "1"
    assert page1.link("Next Page") == f"{BASE}/s/?rows=25&p=2"  # the pages keep the rows per page
    page2 = page(client, "/ui/s/", rows="25", p="2")
    assert counts(page2) == "(26 - 32 of 32)" and page2.link("Previous Page") == f"{BASE}/s/?rows=25&p=1"
    assert counts(page(client, "/ui/s/", rows="7")) == "(1 - 32 of 32)"  # not one of CUCM's choices: 50
    assert counts(page(client, "/ui/s/", rows="²5")) == "(1 - 32 of 32)"


# ----- the session keeps each list's search, sort and rows per page -------------------------


def test_the_last_search_is_kept_for_the_session(web):
    client, state, _, admin = web
    login(client)
    shared(state, "Bravo", "alpha", "Charlie")

    def searched(found):
        return found.root.first("input", name="q", form="findform").attrs["value"]

    seen = page(client, "/ui/s/", field="label", op="contains", q="a", sort="label", dir="desc", rows="25")
    assert names(seen) == ["Charlie", "Bravo", "alpha"] and seen.status == [("info", texts.records_found(3))]
    page(client, "/ui/s/", field="label", op="begins", q="b", sort="label", dir="desc", rows="25")
    # Opened again from the menu: as last seen.
    again = page(client, "/ui/s/")
    assert names(again) == ["Bravo"] and searched(again) == "b"
    assert rows_per_page(again) == "25" and sorted_by(again)[1] == "descending"
    # "Back To Find/List" leads there too.
    back = client.get("/ui/go", params={"to": "shared"})
    assert back.status_code == 303 and back.headers["location"] == f"{BASE}/s/"
    assert names(page(client, "/ui/s/")) == ["Bravo"]
    # Each list keeps its own: the line directories' list is not searched.
    own = page(client, "/ui/n/")
    assert counts(own) == "(1 - 5 of 5)" and searched(own) == ""
    # “Clear Filter”: the whole list, in the same sort and rows per page; kept so.
    clear = again.link("Clear Filter")
    assert clear == f"{BASE}/s/?sort=label&dir=desc&rows=25&q="
    assert names(page(client, clear.removeprefix("https://testserver"))) == ["Charlie", "Bravo", "alpha"]
    assert names(page(client, "/ui/s/")) == ["Charlie", "Bravo", "alpha"]
    # A new session starts afresh.
    client.post("/ui/logout", data={"csrf": csrf_of(admin)}, headers=ORIGIN)
    login(client)
    fresh = page(client, "/ui/s/")
    assert names(fresh) == ["alpha", "Bravo", "Charlie"] and rows_per_page(fresh) == "50"


def test_the_list_after_a_delete_keeps_its_search(web):
    client, state, _, admin = web
    login(client)
    k1, *_ = shared(state, "Bravo", "Brest", "Alpha")
    page(client, "/ui/s/", field="label", op="begins", q="br")
    question = page(client, f"/ui/s/{k1}/delete")
    done = question.press(client, "Delete", headers=ORIGIN)
    assert done.status_code == 303
    found = page(client, "/ui/s/")
    assert names(found) == ["Brest"] and found.root.first("input", name="q", form="findform").attrs["value"] == "br"
    # (CUCM's services were not read here: whether one opened this directory is not known.)
    assert found.status == [("warning", views.SERVICES_UNKNOWN), ("info", texts.DELETED), ("info", texts.records_found(1))]
    # Its own line directories' list: a search kept the same way.
    page(client, "/ui/n/", field="number", op="ends", q="40000101")
    lines = page(client, "/ui/n/")
    assert names(lines) == ["+33140000101"] and counts(lines) == "(1 - 1 of 1)"


# ----- CUCM's Status box after an action --------------------------------------------------


def test_the_status_box_opens_with_cucms_line(web):
    client, state, _, admin = web
    login(client)

    def post(path, **fields):
        return client.post(path, data={"csrf": csrf_of(admin), "form": new_form(admin), **fields}, headers=ORIGIN)

    lines = after(client, post("/ui/s/new", label="Fournisseurs")).status
    assert lines[0] == ("info", texts.ADDED) and lines[1][1].startswith("To show it on phones")
    # One save of two settings: CUCM's line, once.
    done = post("/ui/n/33140000101/save", label="Bureau", sort="number")
    assert after(client, done).status == [("info", texts.UPDATED)]
    assert state.store.labels()["+33140000101"] == "Bureau" and state.store.directory_sort("+33140000101") == "number"
    done = post("/ui/n/33140000101/save", label="Bureau", label_was="Bureau", sort="number", sort_was="number")
    assert after(client, done).status == [("info", texts.NO_CHANGE)]
    source = state.store.add_source(K1, "manual", "Postes", contacts=[Contact("Alice", "7002", False)])
    done = page(client, f"/ui/src/{source}/delete").press(client, "Delete", headers=ORIGIN)
    assert done.status_code == 303 and state.store.source(source) is None
    assert page(client, f"/ui/s/{K1}").status == [("info", texts.DELETED)]
    # A page with nothing done says CUCM's ready line.
    assert page(client, f"/ui/s/{K1}").status == [("info", texts.READY)]


def test_a_failed_action_has_no_success_line(web):
    client, state, _, admin = web
    login(client)
    shared(state, "A")
    refused = client.post(f"/ui/s/{K1}/save", data={"csrf": csrf_of(admin), "form": new_form(admin), "label": ""},
                          headers=ORIGIN)
    assert refused.status_code == 400 and [kind for kind, _ in read(refused).status] == ["error"]
    assert not any("successful" in line for _, line in read(refused).status)
    assert page(client, f"/ui/s/{K1}").status == [("info", texts.READY)]


# ----- the required-field note ----------------------------------------


def test_the_required_note_only_where_a_field_is_required(web):
    client, state, *_ = web
    login(client)
    note = "- indicates required item."
    shared(state, "Fournisseurs")

    def noted(path):
        return note in page(client, path).root.text

    assert noted(f"/ui/s/{K1}")  # its name is required
    assert not noted("/ui/n/33140000101")  # a line directory's name is not
    assert noted("/ui/settings/phones")
