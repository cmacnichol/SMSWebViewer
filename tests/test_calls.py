"""What happened with each call, and the contacts who only have calls, on the page and in the AI tools."""

import re

import pytest
from playwright.sync_api import expect

from tests.support import ADA, BEN, CLEO, DANA, ai_client, checked, get_json, import_record
from tests.test_groups import _import_message
from tests.test_keeping_your_place import (
    ALL_IN_PLACE,
    CALL_LOG,
    CHAT,
    CONTACTS,
    DESKTOP,
    NEXT_FRAME,
    PHONE,
    _expect_in_view,
    _expect_place,
    _scroll,
)
from tests.test_reading_conversations import LOWEST_CONTRAST
from tests.test_switching_conversations import _import, _open, _search_everywhere

NOON = 1710504000000  # March 15, 2024, in UTC
MINUTE = 60 * 1000

# Android's numbers, and some that it doesn't use
STATUSES = {
    1: "Incoming",
    2: "Outgoing",
    3: "Missed",
    4: "Voicemail",
    5: "Rejected",
    6: "Blocked",
    7: "Answered elsewhere",
    8: "Unknown",
    0: "Unknown",
    -1: "Unknown",
}


def _call(number, minute=0, name="(Unknown)", type=1, duration=5):
    call = {"number": number, "date": str(NOON + minute * MINUTE), "type": str(type), "duration": str(duration)}
    return call | {"contact_name": name, "readable_date": f"Call {minute:03}"}


def _text(address, minute=0, name="(Unknown)", body="Hello"):
    return {"address": address, "date": str(NOON + minute * MINUTE), "type": "1", "body": body, "contact_name": name}


def _contacts(client, **params):
    return {contact["normalized_address"]: contact for contact in get_json(client, "/api/contacts", **params)}


# ---- What happened


@pytest.fixture
def every_type(admin):
    _import(admin, "call", [_call(CLEO, n, "Cleo", type, duration=0) for n, type in enumerate(STATUSES)])


@pytest.mark.usefixtures("every_type")
def test_each_type_of_call_has_a_name(live_app, admin):
    calls = get_json(admin, f"/api/calls/{CLEO}")
    assert [(call["type"], call["status"]) for call in calls] == list(STATUSES.items())

    (stats,) = ai_client(live_app, admin).records("get_call_stats", normalized_number=CLEO)
    counts = {name.lower().replace(" ", "_"): list(STATUSES.values()).count(name) for name in STATUSES.values()}
    assert counts["answered_elsewhere"] == 1 and counts["unknown"] == 3
    assert {name: stats[name] for name in counts} == counts
    assert stats["total_calls"] == len(STATUSES)


# ---- Contacts with only calls


@pytest.mark.usefixtures("admin_backup")
def test_a_number_with_only_calls_is_a_contact(admin):
    assert _contacts(admin)[CLEO] == {
        "normalized_address": CLEO,
        "display_name": "Cleo Callonly",
        "message_count": 0,
        "last_message_date": None,
        "call_count": 2,
        "last_call_date": 1710591000000,
        "is_group": False,
        "members": [],
    }
    ben = _contacts(admin)[BEN]
    assert (ben["message_count"], ben["call_count"], ben["last_call_date"]) == (3, 7, 1710507600000)
    assert _contacts(admin)[ADA]["last_call_date"] is None


def test_calls_do_not_change_the_order_of_conversations(admin):
    _import(admin, "sms", [_text(ADA, 1), _text(BEN, 3)])
    _import(admin, "call", [_call(ADA, 9), _call(CLEO, 2), _call(CLEO, 0), _call(DANA, 8)])
    assert list(_contacts(admin)) == [DANA, BEN, CLEO, ADA]


def test_finding_contacts_with_only_calls(admin):
    _import(admin, "call", [_call("(415) 555-0199", name="Cleo"), _call(DANA), _call(BEN, name=""), _call("GOOGLE")])
    for search, found in {"cleo": {CLEO}, "5550199": {CLEO}, "(415) 555": {CLEO}, "goo": {"GOOGLE"}, "%": set()}.items():
        assert set(_contacts(admin, search=search)) == found, search
    assert set(_contacts(admin, filter="named")) == {CLEO}
    assert set(_contacts(admin, filter="unknown")) == {DANA, BEN, "GOOGLE"}
    assert set(_contacts(admin, filter="unknown", search="415555")) == {DANA, BEN}
    assert set(_contacts(admin, filter="all")) == {CLEO, DANA, BEN, "GOOGLE"}


def test_a_name_that_only_the_calls_have(admin):
    """The same rule as for the members of a group: a name in the messages comes first."""
    _import(admin, "sms", [_text(ADA, name="Ada"), _text(BEN), _text(CLEO, name="")])
    _import(admin, "call", [_call(ADA, name="Zoe"), _call(BEN, name="Ben"), _call(BEN, 1)])
    _import_message(admin, [ADA, BEN, CLEO])
    contacts = _contacts(admin)
    group = contacts.pop(f"{ADA}~{BEN}~{CLEO}")
    assert {address: contact["display_name"] for address, contact in contacts.items()} == {ADA: "Ada", BEN: "Ben", CLEO: ""}
    assert {member["address"]: member["name"] for member in group["members"]} == {ADA: "Ada", BEN: "Ben", CLEO: None}
    assert set(_contacts(admin, filter="unknown")) == {CLEO}
    assert BEN in _contacts(admin, search="ben")


def test_a_search_does_not_change_the_number_of_messages(admin):
    """Someone can have several names, for example because they were added to the phone's contacts later."""
    _import(admin, "sms", [_text(ADA, 0), _text(ADA, 1, "Ada")])
    for search in ("ada", "unknown", ""):
        assert _contacts(admin, search=search)[ADA]["message_count"] == 2


@pytest.fixture
def one_of_each(admin, regular_user):
    """Contacts with only texts, only pictures or only calls, a group and calls without a number, and another user's."""
    _import(admin, "sms", [_text(ADA, 5, "Ada"), _text("(415) 555-0101", 6, "Ada")])
    _import_message(admin, [BEN], names="Ben", date=NOON + 4 * MINUTE)
    _import_message(admin, [ADA, BEN], date=NOON + 3 * MINUTE)
    _import(admin, "call", [_call(CLEO, 2, "Cleo"), _call(ADA, 7, "Ada"), _call("", 1), _call("-2", 0)])
    _import(regular_user, "sms", [_text(DANA, name="Dana")])
    _import(regular_user, "call", [_call(DANA, name="Dana"), _call(CLEO, 9, "Secret name"), _call("GOOGLE")])
    return [ADA, BEN, f"{ADA}~{BEN}", CLEO, ""]


def test_the_total_counts_everyone_in_the_list(admin, regular_user, one_of_each):
    assert list(_contacts(admin)) == one_of_each
    assert get_json(admin, "/api/stats")["total_contacts"] == len(one_of_each)
    assert get_json(regular_user, "/api/stats")["total_contacts"] == len(_contacts(regular_user)) == 3


def test_ai_tools_know_the_same_contacts(live_app, admin, one_of_each):
    ai = ai_client(live_app, admin)
    on_the_page = [
        (contact["normalized_address"], contact["display_name"], contact["message_count"], contact["call_count"])
        for contact in _contacts(admin).values()
    ]
    names = "normalized_address", "contact_name", "message_count", "call_count"
    recent = ai.records("get_recent_active_contacts")
    assert [tuple(contact[name] for name in names) for contact in recent] == on_the_page
    assert [contact["last_active_ms"] for contact in recent] == [NOON + n * MINUTE for n in (6, 4, 3, 2, 1)]
    assert [bool(contact["last_call_date"]) for contact in recent] == [True, False, False, True, True]
    assert len(ai.records("get_recent_active_contacts", limit=2)) == 2

    for search, addresses in {"cleo": [CLEO], "ben": [BEN, f"{ADA}~{BEN}"], "(415) 555-0101": [ADA], "secret": []}.items():
        found = ai.records("query_contacts", search=search)
        assert [contact["normalized_address"] for contact in found] == addresses
        assert {tuple(contact[name] for name in names) for contact in found} <= set(on_the_page)


def test_a_call_with_an_impossible_date(live_app, admin):
    """It counts as the latest one, and doesn't keep the AI tools from listing the others."""
    _import(admin, "sms", [_text(ADA, name="Ada")])
    _import(admin, "call", [_call(CLEO, name="Cleo") | {"date": str(10**17)}])
    recent = ai_client(live_app, admin).records("get_recent_active_contacts")
    assert [contact["normalized_address"] for contact in recent] == list(_contacts(admin)) == [CLEO, ADA]
    assert (recent[0]["last_active_ms"], recent[0]["last_active_date"], recent[0]["last_call_date"]) == (10**17, None, None)
    assert recent[1]["last_active_date"]


# ---- Hidden numbers


@pytest.mark.parametrize(
    ("number", "address", "name"),
    [
        ("", "", "No number"),
        ("null", "", "No number"),
        # An unknown and a private number and a payphone, in very old backups
        ("-1", "", "No number"),
        ("-2", "", "No number"),
        ("-3", "", "No number"),
        ("Unknown", "Unknown", "Unknown"),
        ("Private", "Private", "Private"),
    ],
)
def test_calls_from_hidden_numbers(page, admin, number, address, name):
    _import(admin, "call", [_call(number), _call(BEN, name="Ben")])
    _import(admin, "call", [_call(number)])
    assert set(_contacts(admin)) == {address, BEN}
    assert len(get_json(admin, f"/api/calls/{address}")) == 1
    page.goto("/static/index.html")
    row = page.locator(f"{CONTACTS} li").filter(has=page.get_by_text(name, exact=True))
    expect(row).to_have_accessible_name(f"{name} 1 call")
    row.click()
    expect(page.locator(".call-item")).to_have_count(1)


# ---- On the page


@pytest.mark.usefixtures("every_type")
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
@pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_each_type_of_call_looks_different(complete_page, size, dark):
    page = complete_page
    page.add_init_script(f"localStorage.setItem('darkMode', {str(dark).lower()})")
    page.set_viewport_size(size)
    page.goto("/static/index.html")
    _open(page, "Cleo")
    rows = page.locator(".call-item")
    expect(rows).to_have_count(len(STATUSES))
    page.evaluate("document.fonts.ready.then(() => true)")
    page.wait_for_function(ALL_IN_PLACE)  # dark mode fades in

    symbols = {}
    for (type, status), row in zip(STATUSES.items(), rows.all(), strict=True):
        assert row.inner_text().split("\n")[0] == status
        assert ("No answer" in row.inner_text()) == (type in (1, 2, 3))  # the others weren't there to be answered
        icon = row.locator("i")
        expect(icon).to_have_attribute("aria-hidden", "true")
        symbols.setdefault(status, set()).add(icon.evaluate("icon => getComputedStyle(icon, '::before').content"))
        assert icon.evaluate("icon => icon.offsetWidth") > 0
        assert row.get_by_text(status, exact=True).evaluate(LOWEST_CONTRAST)[0] >= 4.5
        # An icon needs a contrast of 3. This one has no text of its own to measure
        icon.evaluate("icon => icon.append('x')")
        assert icon.evaluate(LOWEST_CONTRAST)[0] >= 3, status
    assert all(len(of_status) == 1 for of_status in symbols.values())
    shown = [symbol for (symbol,) in symbols.values()]
    assert "none" not in shown and len(set(shown)) == len(symbols)


@pytest.fixture
def people(complete_page, admin):
    """Ada has messages and calls, Ben has only messages, Cleo and Dana have only calls."""
    _import(admin, "sms", [_text(ADA, n, "Ada", f"Ada message {n:03}") for n in range(120)])
    _import(admin, "sms", [_text(BEN, n, "Ben", f"Ben message {n:03}") for n in range(60)])
    _import(admin, "call", [_call(CLEO, n, "Cleo") for n in range(60)] + [_call(DANA, name="Dana"), _call(ADA, name="Ada")])
    complete_page.on("dialog", lambda dialog: dialog.accept())
    complete_page.goto("/static/index.html")
    expect(complete_page.locator(".contact-name")).to_have_text(["Ada", "Ben", "Cleo", "Dana"])


def _expect_tab(page, name):
    calls = name == "Calls"
    expect(page.get_by_role("tab", selected=True)).to_have_text(name)
    expect(page.locator(CALL_LOG)).to_be_visible(visible=calls)
    expect(page.locator(CHAT)).to_be_visible(visible=not calls)


@pytest.mark.usefixtures("people")
def test_the_contact_list_shows_the_number_of_calls(complete_page):
    rows = complete_page.locator(f"{CONTACTS} li")
    expect(rows.nth(0)).to_have_accessible_name(f"Ada {ADA} 120")
    expect(rows.nth(2)).to_have_accessible_name(f"Cleo {CLEO} 60 calls")
    expect(rows.nth(3)).to_have_accessible_name(f"Dana {DANA} 1 call")
    complete_page.locator("#settings-btn").click()
    expect(complete_page.locator("#db-stats-container li").first).to_have_text("Total Contacts4")


@pytest.mark.usefixtures("people")
@pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_contact_with_only_calls_opens_to_them(complete_page, size):
    page = complete_page
    page.set_viewport_size(size)

    def open_contact(name, tab):
        if size == PHONE and page.locator(CONTACTS).is_hidden():
            page.locator("#btn-mobile-back").click()
        row = page.locator(f"{CONTACTS} li").filter(has_text=name)
        row.focus()
        page.keyboard.press("Enter")
        _expect_tab(page, tab)
        expect(page.locator(f"{CONTACTS} .active .contact-name")).to_have_text(name)

    open_contact("Cleo", "Calls")
    expect(page.locator(".call-item")).to_have_count(60)
    open_contact("Dana", "Calls")
    expect(page.locator(".call-item")).to_have_count(1)
    open_contact("Ada", "Messages")
    _expect_in_view(page, "Ada message 119")

    # Someone who chose a tab themselves finds it again for the next contact, unless that has nothing in it
    page.locator("#calls-tab").click()
    open_contact("Cleo", "Calls")
    open_contact("Ben", "Calls")
    expect(page.locator(CALL_LOG)).to_have_text("No call history")
    page.locator("#messages-tab").click()
    open_contact("Cleo", "Calls")
    page.locator("#messages-tab").click()
    expect(page.locator(CHAT)).to_have_text("No messages found")
    open_contact("Dana", "Calls")
    page.locator("#messages-tab").click()
    page.locator("#messages-tab").press("ArrowRight")
    _expect_tab(page, "Calls")
    open_contact("Ben", "Calls")


@pytest.mark.usefixtures("people")
def test_search_results_after_a_contact_with_only_calls(complete_page):
    page = complete_page
    _open(page, "Cleo")
    _expect_tab(page, "Calls")
    _search_everywhere(page, "Ada message 040")
    _expect_tab(page, "Messages")
    page.locator(f"{CHAT} .card").click()
    _expect_tab(page, "Messages")
    expect(page.locator(".highlight-pulse")).to_be_in_viewport()


@pytest.mark.usefixtures("people")
@pytest.mark.parametrize("import_more", [False, True], ids=["as it was", "after an import"])
def test_messages_that_loaded_behind_the_calls_open_at_the_newest(complete_page, admin, import_more):
    page = complete_page
    page.locator("#calls-tab").click()
    for name in "Ben", "Ada":
        _open(page, name)
        expect(page.locator(".message-row", has_text=f"{name} message")).to_have_count(50)
        _expect_tab(page, "Calls")
    if import_more:
        _import(admin, "sms", [_text(ADA, 200, "Ada", "Ada message 200")])
        with page.expect_response("**/api/calls/*"):
            page.evaluate("refreshPage()")
    page.locator("#messages-tab").click()
    page.evaluate(NEXT_FRAME)
    _expect_in_view(page, "Ada message 200" if import_more else "Ada message 119")
    expect(page.locator(".message-row")).to_have_count(50)


@pytest.mark.usefixtures("people")
def test_calls_that_loaded_behind_the_messages_open_at_the_first(complete_page, admin):
    page = complete_page
    _import(admin, "call", [_call(ADA, n, "Ada") for n in range(1, 60)])
    _open(page, "Cleo")
    _scroll(page, CALL_LOG, "Call 030")
    _open(page, "Ada")
    _expect_tab(page, "Messages")
    expect(page.locator(".call-item")).to_have_count(60)
    page.locator("#calls-tab").click()
    page.evaluate(NEXT_FRAME)
    _expect_in_view(page, "Call 000")


@pytest.mark.usefixtures("people")
def test_an_import_while_only_calls_are_open(complete_page, admin):
    page = complete_page
    _open(page, "Cleo")
    expect(page.locator(".call-item")).to_have_count(60)
    place = _scroll(page, CALL_LOG, "Call 030")
    _import(admin, "call", [_call(CLEO, 70, "Cleo"), _call(CLEO, -1, "Cleo")])
    _import(admin, "sms", [_text(CLEO, 300, "Cleo", "Hello from Cleo")])
    page.evaluate("refreshPage()")
    expect(page.locator(".call-item")).to_have_count(62)
    _expect_tab(page, "Calls")
    _expect_place(page, CALL_LOG, place)
    # Cleo has a message now, and with it a conversation
    row = page.locator(f"{CONTACTS} .active")
    expect(row).to_have_accessible_name(f"Cleo {CLEO} 1")
    row.click()
    _expect_tab(page, "Messages")
    expect(page.locator(".message-row")).to_contain_text(["Hello from Cleo"])


@pytest.mark.usefixtures("people")
@pytest.mark.parametrize("kind", ["csv", "pdf", "json", "media"])
def test_there_are_no_messages_to_export(complete_page, kind):
    page = complete_page
    _open(page, "Dana")
    expect(page.locator(".call-item")).to_have_count(1)
    page.get_by_role("button", name="Export").click()
    with page.expect_event("dialog") as dialog:
        page.locator(f"#export-{kind}").click()
    assert dialog.value.message == "Select a contact with messages first."
