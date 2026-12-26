"""“Find and List Directories”: every line directory, search, pages, orphans (admin-only step 4)."""

import re

from ciscoapps_client import lists, texts
from ciscoapps_client.reading import read

from ciscopdm.store import DirectoryRow
from ciscopdm.web import linelist, views
from ciscopdm.web.linelist import SEARCH_FIELDS, line_rows
from ciscopdm.web.views import LINE_COLUMNS
from tests.conftest import K1
from tests.test_access import INV
from tests.test_web import BASE, ORIGIN, csrf_of, login, new_form, page, web  # noqa: F401 - pytest fixture


def rows(directories=()):
    return {r.number: r for r in line_rows(INV, directories, "both")}


def test_a_row_per_number_with_its_lines_phones_and_users():
    found = rows([DirectoryRow("+33140000101", "Bureau", 2, 14)])
    assert list(found) == sorted(found)  # by number
    shared = found["+33140000900"]  # the function line 2900, on two phones
    assert shared.lines == (("2900", "PT_30A"),)
    assert [d.name for d in shared.phones] == ["SEP000000000001", "SEP000000000002"]
    assert shared.users == ("dlee", "gbernard") and not shared.orphan
    desk = found["+33140000101"]  # the desk phone and Jabber: one line, two devices
    assert desk.lines == (("2101", "PT_30A"),) and [d.name for d in desk.phones] == ["CSFgbernard", "SEP000000000001"]
    assert (desk.label, desk.sources, desk.contacts) == ("Bureau", 2, 14)


def test_a_directory_left_by_a_removed_line_is_an_orphan_and_shared_keys_are_not_rows():
    found = rows([DirectoryRow("+33199999999", None, 1, 3), DirectoryRow(K1, "Test commun", 1, 2)])
    orphan = found["+33199999999"]
    assert orphan.orphan and orphan.lines == () and orphan.phones == () and orphan.users == ()
    assert K1 not in found
    assert not line_rows(None, [DirectoryRow("+33199999999", None, 0, 0)], "both")[0].orphan  # CUCM not read: unknown


def test_search_by_every_field():
    found = list(rows([DirectoryRow("+33199009101", "Maison", 0, 0), DirectoryRow("+33199999999", None, 0, 0)]).values())

    def hits(field, op, query):
        listing = lists.listing({"field": field, "op": op, "q": query}, {}, "lines", path="/n/", columns=LINE_COLUMNS,
                                search=tuple(SEARCH_FIELDS), words=SEARCH_FIELDS)
        shown = [r.number for r in linelist.show(listing, found, "FR", lambda row: "")]
        assert listing.conditions[0].text == query  # shown again as typed
        return shown

    assert hits("number", "begins", "019900") == ["+33199009101"]  # national digits
    assert hits("number", "begins", "+33 1 40 00 09") == ["+33140000900", "+33140000999"]
    assert hits("number", "contains", "abc") == []
    assert len(hits("number", "notempty", "abc")) == len(found)  # the text box does not count here
    assert hits("dn", "exact", "2900") == ["+33140000900"]
    assert hits("partition", "exact", "pt_20a") == ["+33199009101"]  # without case
    assert hits("label", "contains", "mais") == ["+33199009101"]
    assert hits("user", "begins", "dle") == ["+33140000102", "+33140000900"]
    assert hits("phone", "exact", "CSFgbernard") == ["+33140000101"]
    assert hits("phone", "contains", "desc SEP000000000005") == ["+33140000999"]  # the description too
    assert hits("user", "empty", "") == ["+33199999999"]  # no phone, so no user


# ----- the page ---------------------------------------------------------------------


def test_the_list_shows_lines_phones_users_and_state(web):
    client, state, *_ = web
    login(client)
    state.store.set_label("+33199999999", "Ancienne ligne")
    found = page(client, "/ui/n/")
    assert found.title == "Find and List Directories"
    assert found.headings == ["Number", "Display Name", "Lines (DN / Partition)", "Phones", "Users", "Sources", "Contacts",
                              "State"]
    rows = {row[0]: row for row in found.rows}
    assert rows["+33140000900"][2:5] == ["2900 / PT_30A", "SEP000000000001 (Cisco 8845) SEP000000000002 (Cisco 8845)",
                                          "dlee gbernard"]
    assert rows["+33140000900"][-1] == "In Service"
    assert (rows["+33199999999"][1], rows["+33199999999"][-1]) == ("Ancienne ligne", "No Line")
    search = found.root.first("select", name="field")
    assert "Find Directory where" in found.root.text and [o.text for o in search.all("option")] == list(SEARCH_FIELDS.values())


def test_pages_of_the_list_keep_the_search(web, monkeypatch):
    client, *_ = web
    login(client)
    monkeypatch.setattr(lists, "PAGE_ROWS", 2)

    def counts(found):
        return re.search(r"\(.*?\)", found.root.first("div", class_="cuesTableTitleButtonRow").text).group()

    first = page(client, "/ui/n/", field="number", op="begins", q="+33 1 4")
    assert counts(first) == "(1 - 2 of 4)" and first.link("Previous Page").endswith("&p=1")
    assert first.link("Next Page") == f"{BASE}/n/?field=number&op=begins&q=%2B33+1+4&p=2"
    second = page(client, "/ui/n/", field="number", op="begins", q="+33 1 4", p="2")
    assert counts(second) == "(3 - 4 of 4)"
    assert counts(page(client, "/ui/n/", p="abc")) == "(1 - 2 of 5)"  # a bad page: the first
    assert counts(page(client, "/ui/n/", p="999")) == "(5 - 5 of 5)"  # past the end: the last


def test_only_a_directory_no_line_carries_can_be_deleted(web):
    client, state, _, admin = web
    login(client)
    state.store.add_source("+33199999999", "csv", "Vieux", contacts=[])
    state.store.add_source("+33140000101", "csv", "Clients", contacts=[])
    assert page(client, "/ui/n/33199999999").toolbar == ["Save", "Delete"]
    assert page(client, "/ui/n/33140000101").toolbar == ["Save"]  # a line carries it

    question = page(client, "/ui/n/33199999999/delete")
    assert question.status_code == 200 and question.toolbar == ["Delete", "Cancel"]
    assert "+33199999999" in question.root.text
    assert "+33199999999" in state.store.labels()  # not yet
    for method in ("GET", "POST"):
        refused = client.request(method, "/ui/n/33140000101/delete", headers=ORIGIN, data={
            "csrf": csrf_of(admin), "form": new_form(admin), "action": "yes"} if method == "POST" else None)
        assert refused.status_code == 303 and "+33140000101" in state.store.labels()
        assert "still carries +33140000101" in page(client, "/ui/n/33140000101").status[0][1]
    done = question.press(client, "Delete", headers=ORIGIN)
    assert done.status_code == 303 and done.url.endswith("/n/33199999999/delete")
    assert "+33199999999" not in state.store.labels() and state.store.sources("+33199999999") == []
    assert page(client, "/ui/n/").status == [("info", texts.DELETED)]
    again = client.get("/ui/n/33140000102/delete")  # a line's number, nothing stored
    assert again.status_code == 404


def test_nothing_is_deleted_while_cucm_has_not_been_read(web):
    client, state, _, admin = web
    login(client)
    state.store.add_source("+33199999999", "csv", "Vieux", contacts=[])
    question = page(client, "/ui/n/33199999999/delete")
    state.inventory = None
    assert question.press(client, "Delete", headers=ORIGIN).status_code == 303
    assert "+33199999999" in state.store.labels()
    assert "cannot check" in page(client, "/ui/n/33199999999").status[0][1]


# ----- “Delete Selected”: only the directories without a line -------------------------


def left_over(state, *numbers):
    for number in numbers:
        state.store.add_source(number, "csv", "Vieux", contacts=[])


def test_the_directories_without_a_line_are_deleted_together(web):
    client, state, _, admin = web
    login(client)
    assert page(client, "/ui/n/").toolbar == []  # no row can be ticked
    left_over(state, "+33199999997", "+33199999998", "+33199999999", "+33140000101")
    found = page(client, "/ui/n/")
    assert found.toolbar == found.bottom == ["Select All", "Clear All", "Delete Selected"]
    boxes = {lists.split_key(n.attrs["value"])[0]: n.attrs["value"] for n in found.root.all("input", name="selected")}
    assert list(boxes) == ["+33199999997", "+33199999998", "+33199999999"]  # not one with a line
    nothing = found.press(client, "Delete Selected", headers=ORIGIN)
    assert nothing.status_code == 303 and page(client, "/ui/n/").status[0] == (
        "error", texts.none_selected("Directories"))
    found = page(client, "/ui/n/")
    question = found.press(client, "Delete Selected", headers=ORIGIN, tick=[boxes["+33199999997"], boxes["+33199999998"]])
    assert question.status_code == 200 and "+33199999997" in question.root.text and "+33199999999" not in question.root.text
    assert "+33199999997" in state.store.labels()  # not yet
    # One of them gets a source meanwhile: it is not the one that the question named.
    left_over(state, "+33199999998")
    assert question.press(client, "Delete", headers=ORIGIN).status_code == 303
    assert "+33199999997" not in state.store.labels() and "+33199999998" in state.store.labels()
    lines = page(client, "/ui/n/").status
    assert ("info", texts.records_deleted(1)) in lines
    assert ("error", "+33199999998 was changed since the question was shown: it was not deleted. Try again.") in lines


def test_each_directory_is_checked_again_right_before_it_goes(web, monkeypatch):
    client, state, _, admin = web
    login(client)
    left_over(state, "+33199999997", "+33199999998", "+33199999999")
    found = page(client, "/ui/n/")
    boxes = [n.attrs["value"] for n in found.root.all("input", name="selected")]
    question = found.press(client, "Delete Selected", headers=ORIGIN, tick=boxes)
    remove, carries = state.store.remove_directory, type(state.inventory).carries

    def meanwhile(number):
        if number == "+33199999997":  # while the first one goes: a line gets the second, another administrator deletes the third
            monkeypatch.setattr(type(state.inventory), "carries",
                                lambda self, e164: e164 == "+33199999998" or carries(self, e164))
            remove("+33199999999")
        return remove(number)

    monkeypatch.setattr(state.store, "remove_directory", meanwhile)
    question.press(client, "Delete", headers=ORIGIN)
    assert "+33199999998" in state.store.labels() and "+33199999997" not in state.store.labels()
    lines = page(client, "/ui/n/").status
    assert ("info", texts.records_deleted(1)) in lines and ("error", texts.gone("+33199999999")) in lines
    assert any("still carries +33199999998" in text for _, text in lines)


def test_a_line_directory_deleted_meanwhile_is_said(web, monkeypatch):
    client, state, *_ = web
    login(client)
    left_over(state, "+33199999999")
    question = page(client, "/ui/n/33199999999/delete")
    remove = state.store.remove_directory
    monkeypatch.setattr(state.store, "remove_directory", lambda number: remove(number) and remove(number))  # another one first
    question.press(client, "Delete", headers=ORIGIN)
    assert page(client, "/ui/n/").status == [("error", texts.gone("+33199999999"))]


def test_a_directory_whose_line_came_back_is_not_deleted(web):
    client, state, _, admin = web
    login(client)
    left_over(state, "+33199999999", "+33140002500")
    found = page(client, "/ui/n/")
    boxes = [n.attrs["value"] for n in found.root.all("input", name="selected")]
    question = found.press(client, "Delete Selected", headers=ORIGIN, tick=boxes)
    state.inventory = em_inventory()  # +33140002500: a device profile's line, now
    question.press(client, "Delete", headers=ORIGIN)
    assert "+33199999999" not in state.store.labels() and "+33140002500" in state.store.labels()
    lines = page(client, "/ui/n/").status
    assert lines[0][0] == "error" and "still carries +33140002500" in lines[0][1]
    # A crafted form cannot name a directory with a line either.
    left_over(state, "+33140000101")
    row = next(d for d in state.store.directories() if d.number == "+33140000101")
    from ciscopdm.web.views import _directory_row_key

    client.post("/ui/n/delete", headers=ORIGIN, data={"csrf": csrf_of(admin), "form": new_form(admin), "action": "yes",
                                                      "selected": _directory_row_key(row)})
    assert "+33140000101" in state.store.labels()


# ----- lines not in use right now (found by the review of step 4) ----------------------


def em_inventory(complete=True):
    """SEP…AA's own line 4101 (+33199009101) hidden by an Extension Mobility login;
    a device profile UDP_jdoe with line 2500 (+33140002500) that nobody uses now."""
    from tests.test_access import ROWS
    from tests.test_inventory import CONTROLLED_ROWS, build_inventory, em_row

    em = [em_row("SEP0000000000AA", "dlee", 1, "2700", "+33140002700", profile="UDP_dlee")]
    profiles = [{"devicename": "UDP_jdoe", "lineindex": "1", "dnpattern": "2500", "partname": "PT_30A",
                 "e164mask": "+33140002500"}]
    return build_inventory(ROWS, CONTROLLED_ROWS, "FR", em, profile_rows=profiles, lines_complete=complete, now=0)


def test_lines_hidden_by_extension_mobility_and_profile_lines_still_count():
    inv = em_inventory()
    found = {r.number: r for r in line_rows(inv, [DirectoryRow("+33199009101", "Maison", 1, 3),
                                                   DirectoryRow("+33140002500", "Jdoe", 1, 3)], "both")}
    hidden = found["+33199009101"]  # the phone's own line, while dlee is logged in
    assert not hidden.orphan and hidden.lines == (("4101", "PT_20A"),) and hidden.elsewhere == ("SEP0000000000AA (EM)",)
    profile = found["+33140002500"]
    assert not profile.orphan and profile.elsewhere == ("UDP_jdoe (profile)",)
    assert inv.carries("+33140002500") is True and inv.carries("+33199999999") is False
    assert "+33140002700" in found  # the profile line in use on the phone


def test_nothing_is_an_orphan_while_the_profiles_lines_are_unread():
    inv = em_inventory(complete=False)
    (row,) = [r for r in line_rows(inv, [DirectoryRow("+33199999999", None, 1, 1)], "both") if r.number == "+33199999999"]
    assert not row.orphan and inv.carries("+33199999999") is None


def test_a_profile_fault_is_noted_and_blocks_deleting():
    import asyncio

    from ciscopdm.cucm import soap
    from ciscopdm.cucm.inventory import load_inventory
    from tests.test_inventory import FakeAxl

    class NoProfiles(FakeAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            if "tkclass = 254" in query:
                raise soap.CucmFault("Column (tkclass) not found")
            return await super().sql_all(query, page_size)

    inv = asyncio.run(load_inventory(NoProfiles(), "FR"))
    assert inv.lines_complete is False and "device profiles' lines could not be read" in inv.notes[-1]


def test_a_directory_changed_since_its_question_is_asked_again(web):
    client, state, _, _admin = web
    login(client)
    first = state.store.add_source("+33199999999", "csv", "Ancien", contacts=[])
    question = page(client, "/ui/n/33199999999/delete")
    state.store.remove_source(first)
    since = state.store.add_source("+33199999999", "csv", "Neuf", contacts=[])  # as many sources, another one
    again = question.press(client, "Delete", headers=ORIGIN)
    assert again.status_code == 409 and state.store.source(since) is not None
    assert views.CHANGED_SINCE.format(record="+33199999999") in again.root.text
    assert again.press(client, "Delete", headers=ORIGIN).status_code == 303 and state.store.source(since) is None


def test_a_directory_on_a_line_hidden_by_em_or_on_a_profile_cannot_be_deleted(web):
    client, state, _, admin = web
    login(client)

    def delete(digits):
        return client.post(f"/ui/n/{digits}/delete", headers=ORIGIN,
                           data={"csrf": csrf_of(admin), "form": new_form(admin), "action": "yes"})

    state.inventory = em_inventory()
    for number in ("+33199009101", "+33140002500"):
        state.store.add_source(number, "csv", "Garder", contacts=[])
        digits = number[1:]
        shown = page(client, f"/ui/n/{digits}")
        assert "Delete" not in shown.toolbar
        assert "Extension Mobility" in shown.root.text or "mobility profile" in shown.root.text
        assert delete(digits).status_code == 303 and number in state.store.labels()
    state.inventory = em_inventory(complete=False)
    state.store.add_source("+33199999999", "csv", "Vieux", contacts=[])
    assert "Delete" not in page(client, "/ui/n/33199999999").toolbar
    delete("33199999999")
    assert "+33199999999" in state.store.labels()
    assert "cannot check" in page(client, "/ui/n/33199999999").status[0][1]
    assert "To Check" in {row[-1] for row in page(client, "/ui/n/").rows}


def test_an_orphans_page_has_delete_in_both_bars_and_odd_pages_are_page_1(web):
    client, state, *_ = web
    login(client)
    state.store.add_source("+33199999999", "csv", "Vieux", contacts=[])
    shown = page(client, "/ui/n/33199999999")
    assert "Delete" in shown.toolbar and "Delete" in shown.bottom  # the toolbar and the bottom bar, as in CUCM
    for odd in ("%C2%B2", "-1", "1.5", "0x2", "9" * 12):
        response = client.get(f"/ui/n/?p={odd}")
        assert response.status_code == 200 and len(read(response).rows) == 6  # page 1
