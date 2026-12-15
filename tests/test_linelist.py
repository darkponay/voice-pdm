"""“Find and List Directories”: every line directory, search, pages, orphans (admin-only step 4)."""

import html

from ciscopdm.store import DirectoryRow
from ciscopdm.web import linelist
from ciscopdm.web.linelist import PAGE_ROWS, line_rows, page_of, row_matches
from tests.conftest import K1
from tests.test_access import INV
from tests.test_web import BASE, ORIGIN, csrf_of, login, new_form, web  # noqa: F401 - pytest fixture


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
        return [r.number for r in found if row_matches(r, field, op, query, "FR")]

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


def test_pages():
    assert page_of([], 1) == ([], 1, 1)
    items = list(range(PAGE_ROWS * 2 + 1))
    assert page_of(items, 1)[0] == items[:PAGE_ROWS]
    assert page_of(items, 3) == ([items[-1]], 3, 3)
    assert page_of(items, 99)[1:] == (3, 3) and page_of(items, 0)[1] == 1  # clamped


# ----- the page ---------------------------------------------------------------------


def test_the_list_shows_lines_phones_users_and_state(web):
    client, state, *_ = web
    login(client)
    state.store.set_label("+33199999999", "Ancienne ligne")
    page = html.unescape(client.get("/ui/n/").text)
    assert "Lines (DN / Partition)" in page and "Phones" in page and "Users" in page
    assert "2900 / PT_30A" in page and "SEP000000000002" in page and "dlee" in page
    assert "Ancienne ligne" in page and "No Line" in page and "In Service" in page
    assert "Find Directory where" in page and '<option value="partition"' in page


def test_pages_of_the_list_keep_the_search(web, monkeypatch):
    client, *_ = web
    login(client)
    monkeypatch.setattr(linelist, "PAGE_ROWS", 2)
    first = html.unescape(client.get("/ui/n/", params={"field": "number", "op": "begins", "q": "+33 1 4"}).text)
    assert "(1 - 2 of 4)" in first and "Page 1 of 2" in first
    assert f'href="{BASE}/n/?field=number&op=begins&q=%2B33+1+4&p=2"' in first
    second = html.unescape(client.get("/ui/n/", params={"field": "number", "op": "begins", "q": "+33 1 4",
                                                        "p": "2"}).text)
    assert "(3 - 4 of 4)" in second and "Page 2 of 2" in second and "Previous Page" in second
    assert "(1 - 2 of 5)" in html.unescape(client.get("/ui/n/?p=abc").text)  # a bad page: the first
    assert "Page 3 of 3" in html.unescape(client.get("/ui/n/?p=999").text)  # past the end: the last


def test_only_a_directory_no_line_carries_can_be_deleted(web):
    client, state, _, admin = web
    login(client)
    state.store.add_source("+33199999999", "csv", "Vieux", contacts=[])
    state.store.add_source("+33140000101", "csv", "Clients", contacts=[])
    orphan_page = client.get("/ui/n/33199999999").text
    assert 'form="deleteform"' in orphan_page
    assert 'form="deleteform"' not in client.get("/ui/n/33140000101").text  # a line carries it

    def delete(digits, **extra):
        return client.post(
            f"/ui/n/{digits}/delete", data={"csrf": csrf_of(admin), "form": new_form(admin), **extra},
            headers=ORIGIN,
        )

    asked = delete("33199999999")
    assert asked.status_code == 200 and "No CUCM line has this number any more" in html.unescape(asked.text)
    assert "+33199999999" in state.store.labels()  # not yet
    refused = delete("33140000101", confirm="1")
    assert refused.status_code == 303 and "+33140000101" in state.store.labels()
    assert "still carries this number" in html.unescape(client.get("/ui/n/33140000101").text)
    done = delete("33199999999", confirm="1")
    assert done.status_code == 303 and done.headers["location"] == BASE + "/n/"
    assert "+33199999999" not in state.store.labels() and state.store.sources("+33199999999") == []
    assert "Directory of +33199999999 deleted." in html.unescape(client.get("/ui/n/").text)
    assert delete("33140000102", confirm="1").status_code == 404  # a line's number, nothing stored


def test_nothing_is_deleted_while_cucm_has_not_been_read(web):
    client, state, _, admin = web
    login(client)
    state.store.add_source("+33199999999", "csv", "Vieux", contacts=[])
    state.inventory = None
    response = client.post(
        "/ui/n/33199999999/delete",
        data={"csrf": csrf_of(admin), "form": new_form(admin), "confirm": "1"},
        headers=ORIGIN,
    )
    assert response.status_code == 303 and "+33199999999" in state.store.labels()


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


def test_a_directory_on_a_line_hidden_by_em_or_on_a_profile_cannot_be_deleted(web):
    client, state, _, admin = web
    login(client)
    state.inventory = em_inventory()
    for number in ("+33199009101", "+33140002500"):
        state.store.add_source(number, "csv", "Garder", contacts=[])
        digits = number[1:]
        page = html.unescape(client.get(f"/ui/n/{digits}").text)
        assert 'form="deleteform"' not in page and ("Extension Mobility" in page or "mobility profile" in page)
        response = client.post(
            f"/ui/n/{digits}/delete", data={"csrf": csrf_of(admin), "form": new_form(admin), "confirm": "1"}, headers=ORIGIN
        )
        assert response.status_code == 303 and number in state.store.labels()
    state.inventory = em_inventory(complete=False)
    state.store.add_source("+33199999999", "csv", "Vieux", contacts=[])
    assert 'form="deleteform"' not in client.get("/ui/n/33199999999").text
    response = client.post(
        "/ui/n/33199999999/delete", data={"csrf": csrf_of(admin), "form": new_form(admin), "confirm": "1"}, headers=ORIGIN
    )
    assert "+33199999999" in state.store.labels()
    assert "cannot check" in html.unescape(client.get("/ui/n/33199999999").text)
    assert "To Check" in html.unescape(client.get("/ui/n/").text)


def test_an_orphans_page_has_delete_in_both_bars_and_odd_pages_are_page_1(web):
    client, state, *_ = web
    login(client)
    state.store.add_source("+33199999999", "csv", "Vieux", contacts=[])
    page = client.get("/ui/n/33199999999").text
    assert page.count('form="deleteform"') == 2  # the toolbar and the bottom bar, as in CUCM
    for odd in ("%C2%B2", "-1", "1.5", "0x2", "9" * 12):
        response = client.get(f"/ui/n/?p={odd}")
        assert response.status_code == 200 and "(1 - 6 of 6)" in html.unescape(response.text)  # page 1
