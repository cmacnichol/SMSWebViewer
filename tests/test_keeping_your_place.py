"""When a sync or upload ends, the page adds what is new and otherwise stays as it was, however late the answers are."""

import time

import pytest
from playwright.sync_api import expect

from tests.support import ADA, BEN, CLEO, DANA, checked
from tests.test_switching_conversations import (
    CALLS,
    CONVERSATION,
    DAY,
    MESSAGES,
    NOON_ON_NEW_YEARS_DAY,
    RECORD_USED_ANSWERS,
    LateAnswer,
    _backup,
    _expect_jump,
    _expect_messages,
    _expect_open,
    _expect_results,
    _import,
    _open,
    _open_result,
    _search_everywhere,
    _text,
    answer_or_error,
    conversations,  # noqa: F401, imports the messages and calls for each test
)

DESKTOP, PHONE = {"width": 1280, "height": 800}, {"width": 390, "height": 844}
CHAT, CALL_LOG, CONTACTS = "#chat-window", "#calls-window", "#contact-list"
SYNCED = {"status": "success", "timestamp": "2024-01-01T12:00:00Z"}

# Bootstrap, which is out of reach, shows one tab at a time
TABS = ".tab-pane:not(.active) { display: none; }"
SWITCH_TABS = "document.querySelectorAll('.tab-pane').forEach(pane => pane.classList.toggle('active'))"

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEUlEQVR42mPQiDqBFTEMLQkAFKhSgeoBy7EAAAAASUVORK5CYII="

# The first row that can be seen in a list, or the one with this text, and how far it is from the top of the list
PLACE = """(list, text) => {
    const top = list.getBoundingClientRect().top;
    const rows = [...list.querySelectorAll(".message-row, .call-item, li")];
    const row = rows.find(row => text ? row.innerText === text : row.getBoundingClientRect().bottom > top);
    return [row.innerText, row.getBoundingClientRect().top - top];
}"""

# New messages slide into place
ALL_IN_PLACE = "document.getAnimations().every(animation => animation.playState === 'finished')"

NEXT_FRAME = "() => new Promise(done => requestAnimationFrame(() => setTimeout(done)))"


@pytest.fixture(params=[DESKTOP, PHONE], ids=["desktop", "phone"])
def page(page, request):
    page.set_viewport_size(request.param)
    page.clock.install()  # so that nobody has to wait for the page's timers
    page.add_init_script(RECORD_USED_ANSWERS)
    page.goto("/static/index.html")
    expect(page.locator("#contact-list li[data-address]")).to_have_count(3)
    return page


@pytest.fixture(autouse=True)
def dialogs(page):
    messages = []
    page.on("dialog", lambda dialog: (messages.append(dialog.message), dialog.accept()))
    return messages


def _is_phone(page):
    return page.viewport_size == PHONE


def _back(page):
    page.locator("#btn-mobile-back").click()


def _upload(page, admin, kind, records):
    name = "calls.xml" if kind == "call" else "sms.xml"
    file = {"name": name, "mimeType": "text/xml", "buffer": _backup(kind, records)}
    page.locator("#xml-upload-input").set_input_files(file)


def _sync(page, admin, kind, records):
    """Google Drive is out of reach, so import the records another way and tell the page that the sync has ended."""
    _import(admin, kind, records)
    page.route("**/api/sync", lambda route: route.fulfill(json={}))
    page.route("**/api/sync/status", lambda route: route.fulfill(json=SYNCED))
    with page.expect_response("**/api/sync"):
        page.locator("#sync-btn").click()
    page.evaluate(NEXT_FRAME)
    page.clock.run_for(2000)


import_more = pytest.mark.parametrize("import_more", [_upload, _sync], ids=["upload", "sync"])


def _scroll(page, selector, text):
    """Scroll until the row with this text is the first one in view, with a part of it cut off."""
    page.wait_for_function(ALL_IN_PLACE)
    row = page.locator(selector).locator(".message-row, .call-item, li").filter(has_text=text)
    row.evaluate("""row => {
        const list = row.closest("#chat-window, #calls-window, #contact-list");
        list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top + 10;
    }""")
    page.evaluate(NEXT_FRAME)
    place = _place(page, selector)
    assert text in place[0]
    return place


def _place(page, selector, text=None):
    return page.locator(selector).evaluate(PLACE, text)


def _expect_place(page, selector, place):
    page.evaluate(NEXT_FRAME)
    text, offset = place
    assert _place(page, selector, text)[1] == pytest.approx(offset, abs=1)


def _expect_in_view(page, text):
    """The list is scrolled to this row. Without its styling, the page itself can be scrolled anywhere."""
    row = page.locator(".message-row, .call-item, li").filter(has_text=text)
    expect(row).to_have_count(1)
    page.wait_for_function(
        """row => {
            const [inner, outer] = [row, row.parentElement].map(node => node.getBoundingClientRect());
            return inner.height && inner.top >= outer.top && inner.bottom <= outer.bottom;
        }""",
        arg=row.element_handle(),
    )


def _expect_panel(page, name):
    """A phone shows either the contacts or the conversation, a computer shows both."""
    expect(page.locator(CONTACTS)).to_be_visible(visible=name == "contacts" or not _is_phone(page))
    expect(page.locator(CHAT)).to_be_visible(visible=name == "conversation" or not _is_phone(page))


# ---- The conversation


@import_more
def test_reading_older_messages(page, admin, import_more):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    place = _scroll(page, CHAT, "Ada message 090")
    before = page.locator(CHAT).inner_html()

    refresh = LateAnswer(page, CONVERSATION["Ada"])
    new = [_text(ADA, "Before all", -1), _text(ADA, "In between", 79.5), _text(ADA, "Newest", 121)]
    import_more(page, admin, "sms", new)
    refresh.wait_for_request()
    assert page.locator(CHAT).inner_html() == before

    refresh.release()
    _expect_messages(page, [*MESSAGES["Ada"][70:80], "In between", *MESSAGES["Ada"][80:], "Newest"])
    _expect_place(page, CHAT, place)
    _expect_panel(page, "conversation")

    # The rest still appears when scrolling up, 50 messages at a time
    for oldest in ("Ada message 021", "Before all"):
        page.locator(CHAT).evaluate("list => { list.scrollTop = 0; }")
        expect(page.locator(".message-bubble > div:first-child").first).to_have_text(oldest)


@import_more
@pytest.mark.parametrize("name", ["Ada", "Cleo"], ids=["long", "short"])
def test_at_the_newest_message(page, admin, import_more, name):
    _open(page, name)
    _expect_open(page, name)
    refresh = LateAnswer(page, "/conversations/")
    new = [f"New message {n:03}" for n in range(1, 31)]
    address = ADA if name == "Ada" else CLEO
    import_more(page, admin, "sms", [_text(address, text, 130 + n) for n, text in enumerate(new)])
    refresh.release()
    _expect_messages(page, [*MESSAGES[name], *new][-50:])
    _expect_in_view(page, "New message 030")


def test_only_older_messages_are_new(page, admin):
    """Someone at the newest message still sees it, although one of the new messages is right above it."""
    _open(page, "Ada")
    _expect_open(page, "Ada")
    page.wait_for_function(ALL_IN_PLACE)
    place = _place(page, CHAT, page.locator(f"{CHAT} .message-row").last.inner_text())
    _upload(page, admin, "sms", [_text(ADA, "In between", 118.5), _text(ADA, "Before all", -1)])
    _expect_messages(page, [*MESSAGES["Ada"][71:119], "In between", MESSAGES["Ada"][119]])
    _expect_place(page, CHAT, place)


@import_more
def test_nothing_new(page, admin, import_more):
    """The page isn't touched at all, so nothing flashes and nothing loses its focus or selection."""
    _open(page, "Ada")
    _expect_open(page, "Ada")
    page.evaluate("""() => {
        window.changes = [];
        const observer = new MutationObserver(records => changes.push(...records.map(record => record.target.id)));
        for (const id of ["contact-list", "chat-window", "calls-window"]) {
            observer.observe(document.getElementById(id),
                { subtree: true, childList: true, attributes: true, characterData: true });
        }
    }""")
    contacts, calls = LateAnswer(page, "/contacts?"), LateAnswer(page, CALLS["Ada"])
    import_more(page, admin, "sms", [_text(ADA, "Ada message 001", 0)])
    contacts.release()
    calls.release()
    assert page.evaluate("changes") == []


def test_at_the_oldest_message(page, admin):
    """Older messages are added by scrolling up, so there must be something to scroll up to."""
    _open(page, "Ben")
    _expect_open(page, "Ben")
    page.locator(CHAT).evaluate("list => { list.scrollTop = 0; }")
    _expect_messages(page, MESSAGES["Ben"])
    _scroll(page, CHAT, "Ben message 001")
    page.locator(CHAT).evaluate("list => { list.scrollTop = 0; }")
    place = _place(page, CHAT)

    older = [f"Older message {n:03}" for n in range(1, 71)]
    _upload(page, admin, "sms", [_text(BEN, text, n - 100) for n, text in enumerate(older)])
    _expect_messages(page, [*older[20:], *MESSAGES["Ben"]])
    _expect_place(page, CHAT, place)


def test_a_filtered_conversation(page, admin):
    _open(page, "Ada")
    page.locator("#toggle-search").click()
    page.locator("#conversation-search").fill("message 0")
    _expect_messages(page, MESSAGES["Ada"][49:99])
    place = _scroll(page, CHAT, "Ada message 070")

    new = [_text(ADA, "Added message 0", 60.5), _text(ADA, "Not a match", 60.6), _text(ADA, "Late message 0", 130)]
    _upload(page, admin, "sms", new)
    _expect_messages(page, [*MESSAGES["Ada"][49:61], "Added message 0", *MESSAGES["Ada"][61:99], "Late message 0"])
    _expect_place(page, CHAT, place)
    expect(page.locator("#conversation-search")).to_have_value("message 0")


def test_a_filter_without_matches(page, admin):
    _open(page, "Ada")
    page.locator("#toggle-search").click()
    page.locator("#conversation-search").fill("Surprise")
    expect(page.locator(CHAT)).to_have_text("No messages found")
    _upload(page, admin, "sms", [_text(ADA, "Surprise", 130)])
    _expect_messages(page, ["Surprise"])


def test_open_attachments_stay_open(page, admin):
    part = {"seq": "0", "ct": "image/png", "name": "made-up.png", "text": "null", "data": PNG}
    backup = _backup("mms", [{"address": ADA, "date": str(NOON_ON_NEW_YEARS_DAY + 90 * DAY + 1), "msg_box": "1"}])
    attributes = " ".join(f'{name}="{value}"' for name, value in part.items())
    backup = backup.replace(b" />", f"><parts><part {attributes} /></parts></mms>".encode())
    checked(admin.post("/api/upload", files={"file": ("made-up.xml", backup, "text/xml")}, data={"file_type": "sms"}))

    _open(page, "Ada")
    page.get_by_role("button", name="Load 1 Attachment(s)").click()
    image = page.locator(f"{CHAT} img")
    page.wait_for_function("image => image.complete && image.naturalWidth", arg=image.element_handle())
    before = image.element_handle()
    place = _scroll(page, CHAT, "Ada message 095")

    _upload(page, admin, "sms", [_text(ADA, "In between", 80.5), _text(ADA, "Newest", 121)])
    expect(page.get_by_text("Newest", exact=True)).to_have_count(1)
    _expect_place(page, CHAT, place)
    assert before.evaluate("image => image.isConnected && image.offsetHeight > 0")


@pytest.mark.parametrize("newest", [False, True], ids=["reading", "at the newest"])
def test_a_hidden_conversation(page, admin, newest):
    """It is behind the contacts on a phone, until that is turned sideways, or behind the calls on a computer."""
    page.add_style_tag(content=TABS)
    _open(page, "Ada")
    _expect_open(page, "Ada")
    place = None if newest else _scroll(page, CHAT, "Ada message 090")
    phone = _is_phone(page)
    _back(page) if phone else page.evaluate(SWITCH_TABS)
    expect(page.locator(CHAT)).to_be_hidden()

    calls = LateAnswer(page, CALLS["Ada"])
    _upload(page, admin, "sms", [_text(ADA, "In between", 79.5), _text(ADA, "Newest", 121)])
    calls.release()
    expect(page.locator(CHAT)).to_be_hidden()

    page.set_viewport_size(DESKTOP | {"height": PHONE["height"]}) if phone else page.evaluate(SWITCH_TABS)
    expect(page.get_by_text("Newest", exact=True)).to_have_count(1)
    if newest:
        _expect_in_view(page, "Newest")
    else:
        page.evaluate(NEXT_FRAME)
        assert _place(page, CHAT)[0] == place[0]


@pytest.mark.parametrize("message, rows", [("071", 100), ("090", 50)], ids=["to the top", "part of the way"])
def test_a_conversation_that_is_hidden_while_it_scrolls(page, message, rows):
    """The page only hears about the last bit of scrolling when the conversation is hidden already.

    It must end up where it does if it stays visible. Older messages are added above only if that is the top.
    """
    page.add_style_tag(content=TABS)
    phone = _is_phone(page)
    hide = "document.getElementById('btn-mobile-back').click()" if phone else SWITCH_TABS
    row = page.locator(".message-row").filter(has_text=f"Ada message {message}")

    def scroll(then=""):
        _open(page, "Ada")
        _expect_open(page, "Ada")
        page.wait_for_function(ALL_IN_PLACE)
        row.evaluate(
            """(row, then) => new Promise(heard => {
                const list = row.parentElement;
                list.addEventListener("scroll", heard, { once: true });
                if (row === list.querySelector(".message-row")) list.scrollTop = 0;
                else row.scrollIntoView();
                eval(then);
            })""",
            then,
        )

    def place():
        expect(page.locator(".message-row")).to_have_count(rows)
        page.wait_for_function(ALL_IN_PLACE)
        return row.evaluate("row => row.getBoundingClientRect().top - row.parentElement.getBoundingClientRect().top")

    scroll()
    expected = place()
    if phone:
        _back(page)
    _open(page, "Ben")
    _expect_open(page, "Ben")
    if phone:
        _back(page)

    scroll(then=hide)
    expect(page.locator(CHAT)).to_be_hidden()
    page.set_viewport_size(DESKTOP | {"height": PHONE["height"]}) if phone else page.evaluate(SWITCH_TABS)
    expect(page.locator(CHAT)).to_be_visible()
    assert place() == pytest.approx(expected, abs=1)


# ---- The two panels of a phone


@import_more
def test_the_contacts_stay_on_the_screen(page, admin, import_more):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    if _is_phone(page):
        _back(page)
    refresh, calls = LateAnswer(page, CONVERSATION["Ada"]), LateAnswer(page, CALLS["Ada"])
    import_more(page, admin, "sms", [_text(ADA, "Newest", 121)])
    refresh.release()
    calls.release()
    _expect_panel(page, "contacts")
    expect(page.locator(".contact-count").first).to_have_text("121")

    _open(page, "Ada")
    _expect_in_view(page, "Newest")


def test_going_back_while_a_conversation_loads(page, admin):
    first = LateAnswer(page, CONVERSATION["Ada"])
    _open(page, "Ada")
    first.wait_for_request()
    if _is_phone(page):
        _back(page)
    calls = LateAnswer(page, CALLS["Ada"])
    _upload(page, admin, "sms", [_text(ADA, "Newest", 121)])
    calls.release()
    first.release()
    _expect_panel(page, "contacts")
    _expect_messages(page, [*MESSAGES["Ada"][-49:], "Newest"])


# ---- A refresh at the same time as something else


@answer_or_error
def test_opening_another_contact_during_a_refresh(page, admin, fails):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    refresh = LateAnswer(page, CONVERSATION["Ada"], fails)
    _upload(page, admin, "sms", [_text(ADA, "Newest", 121)])
    refresh.wait_for_request()
    if _is_phone(page):
        _back(page)
    _open(page, "Ben")
    _expect_open(page, "Ben")
    refresh.release()
    _expect_open(page, "Ben")


@pytest.mark.parametrize("late", ["/conversations/", "/calls/"], ids=["messages", "calls"])
def test_a_failed_refresh(page, admin, late):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    place = _scroll(page, CHAT, "Ada message 090")
    refresh = LateAnswer(page, late, fails=True)
    _upload(page, admin, "call" if late == "/calls/" else "sms", [])
    refresh.release()
    _expect_open(page, "Ada")
    _expect_place(page, CHAT, place)


@pytest.mark.parametrize("load_fails", [False, True], ids=["load works", "load fails"])
@pytest.mark.parametrize("refresh_fails", [False, True], ids=["refresh works", "refresh fails"])
@pytest.mark.parametrize("refresh_first", [False, True], ids=["load first", "refresh first"])
def test_a_refresh_while_a_conversation_loads(page, admin, load_fails, refresh_fails, refresh_first):
    refresh = LateAnswer(page, CONVERSATION["Ada"], refresh_fails)
    load = LateAnswer(page, CONVERSATION["Ada"], load_fails)  # gets the first request
    _open(page, "Ada")
    load.wait_for_request()
    _upload(page, admin, "sms", [_text(ADA, "Newest", 121)])
    refresh.wait_for_request()
    for answer in (refresh, load) if refresh_first else (load, refresh):
        answer.release()

    if refresh_fails and load_fails:
        expect(page.locator(CHAT)).to_have_text("Failed to load messages")
    else:
        messages = MESSAGES["Ada"] if refresh_fails else [*MESSAGES["Ada"], "Newest"]
        _expect_open(page, "Ada", messages[-50:])
        _expect_in_view(page, messages[-1])


@answer_or_error
def test_a_refresh_during_the_jump_to_a_search_result(page, admin, fails):
    refresh = LateAnswer(page, CONVERSATION["Ada"], fails)
    load = LateAnswer(page, CONVERSATION["Ada"])
    _open_result(page, "Ada message 040")
    load.wait_for_request()
    new = [f"New message {n:03}" for n in range(1, 41)]
    texts = [_text(ADA, text, 130 + n) for n, text in enumerate(new)]
    _upload(page, admin, "sms", [_text(ADA, "In between", 20.5), *texts])
    refresh.wait_for_request()
    load.release()
    page.locator(".highlight-pulse").wait_for()  # the page is scrolling now
    refresh.release()

    messages = MESSAGES["Ada"][14:]
    _expect_messages(page, messages if fails else [*messages[:7], "In between", *messages[7:], *new])
    _expect_jump(page, "Ada message 040")
    page.wait_for_function(
        """row => {
            const [a, b] = [row, row.parentElement].map(node => node.getBoundingClientRect());
            return Math.abs((a.top + a.bottom) / 2 - (b.top + b.bottom) / 2) < 20;  // in the middle
        }""",
        arg=page.locator(".message-row", has_text="Ada message 040").element_handle(),
    )


@pytest.mark.parametrize("search_first", [False, True], ids=["refresh, then search", "search, then refresh"])
def test_a_refresh_with_search_results(page, admin, search_first):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    if _is_phone(page):
        _back(page)
    refresh = None if search_first else LateAnswer(page, CONVERSATION["Ada"])
    contacts = LateAnswer(page, "/contacts?")
    steps = [
        lambda: _search_everywhere(page, "Ben message 002"),
        lambda: _upload(page, admin, "sms", [_text(ADA, "Newest", 121)]),
    ]
    for step in steps if search_first else reversed(steps):
        step()
        if step is steps[1]:
            contacts.wait_for_request()
    expect(page.locator("#chat-window .card")).to_have_count(1)
    contacts.release()
    if refresh:
        refresh.release()
    _expect_results(page, "Ben message 002")
    _expect_panel(page, "conversation")


# ---- The calls


def _call(day, name, number=ADA):
    date = str(NOON_ON_NEW_YEARS_DAY + day * DAY)
    return {"number": number, "date": date, "type": "1", "duration": "5", "readable_date": name}


def test_the_call_log(page, admin):
    _import(admin, "call", [_call(n, f"Call {n:03}") for n in range(1, 61)])
    _open(page, "Ada")
    expect(page.locator(".call-item")).to_have_count(61)
    place = _scroll(page, CALL_LOG, "Call 030")
    before = page.locator(CALL_LOG).inner_html()

    refresh = LateAnswer(page, CALLS["Ada"])
    _upload(page, admin, "call", [_call(-1, "Oldest call"), _call(100, "Newest call")])
    refresh.wait_for_request()
    assert page.locator(CALL_LOG).inner_html() == before
    refresh.release()
    expect(page.locator(".call-item")).to_have_count(63)
    _expect_place(page, CALL_LOG, place)

    page.locator(CALL_LOG).evaluate("list => { list.scrollTop = list.scrollHeight; }")
    _upload(page, admin, "call", [_call(101, "Even newer call")])
    _expect_in_view(page, "Even newer call")


def test_a_hidden_call_log(page, admin):
    _import(admin, "call", [_call(n, f"Call {n:03}") for n in range(1, 61)])
    page.add_style_tag(content=TABS)
    page.evaluate(SWITCH_TABS)
    _open(page, "Ada")
    expect(page.locator(".call-item")).to_have_count(61)
    place = _scroll(page, CALL_LOG, "Call 030")
    page.evaluate(SWITCH_TABS)

    calls = LateAnswer(page, CALLS["Ada"])
    _upload(page, admin, "call", [_call(-1, "Oldest call"), _call(100, "Newest call")])
    calls.release()
    expect(page.locator(CALL_LOG)).to_be_hidden()
    page.evaluate(SWITCH_TABS)
    expect(page.locator(".call-item")).to_have_count(63)
    _expect_place(page, CALL_LOG, place)


def test_the_first_calls(page, admin):
    """They start at the oldest one, as when opening a contact."""
    _import(admin, "sms", [_text(DANA, "Hello", 1) | {"contact_name": "Dana"}])
    page.reload()
    _open(page, "Dana")
    expect(page.locator(CALL_LOG)).to_have_text("No call history")
    _upload(page, admin, "call", [_call(n, f"Call {n:03}", DANA) for n in range(1, 61)])
    _expect_in_view(page, "Call 001")


# ---- The contacts


@pytest.fixture
def many_contacts(page, admin):
    people = [f"Person {n:02}" for n in range(1, 61)]
    texts = [_text(f"+141555502{n:02}", "Hello", -n) | {"contact_name": name} for n, name in enumerate(people, 1)]
    _import(admin, "sms", texts)
    page.reload()
    expect(page.locator(".contact-name")).to_have_text(["Ada", "Ben", "Cleo", *people])


@import_more
@pytest.mark.usefixtures("many_contacts")
def test_the_contact_list(page, admin, import_more):
    """A new message moves its contact to the top of the list."""
    _scroll(page, CONTACTS, "Person 30")
    # The one that has the keyboard focus, one further down, and the first one in view
    for day, name, first_to_stay in (200, "Person 31", 30), (201, "Person 50", 30), (202, "Person 30", 32):
        address = f"+141555502{name[-2:]}"
        place = _place(page, CONTACTS, f"Person {first_to_stay}\n+141555502{first_to_stay}\n1")
        contacts = LateAnswer(page, "/contacts?")
        import_more(page, admin, "sms", [_text(address, "Newest", day) | {"contact_name": name}])
        contacts.wait_for_request()
        page.locator(f"{CONTACTS} li", has_text="Person 31").evaluate("row => row.focus({ preventScroll: true })")
        contacts.release()
        expect(page.locator(".contact-name").first).to_have_text(name)
        _expect_place(page, CONTACTS, place)
        expect(page.locator(f"{CONTACTS} :focus .contact-name")).to_have_text("Person 31")

    page.locator(CONTACTS).evaluate("list => { list.scrollTop = 0; }")
    import_more(page, admin, "sms", [_text(BEN, "Newest", 300) | {"contact_name": "Ben"}])
    expect(page.locator(".contact-name").first).to_have_text("Ben")
    _expect_in_view(page, "Ben")


@pytest.mark.usefixtures("many_contacts")
def test_going_back_to_the_contact_list(page, admin):
    place = _scroll(page, CONTACTS, "Person 30")
    _open(page, "Person 32")
    _expect_messages(page, ["Hello"])
    contacts = LateAnswer(page, "/contacts?")
    _upload(page, admin, "sms", [_text("+14155550250", "Newest", 200) | {"contact_name": "Person 50"}])
    contacts.release()
    if _is_phone(page):
        _back(page)
    expect(page.locator(".contact-name").first).to_have_text("Person 50")
    _expect_place(page, CONTACTS, place)
    expect(page.locator(f"{CONTACTS} .active .contact-name")).to_have_text("Person 32")


def _expect_contacts(page, *names):
    expect(page.locator(".contact-name")).to_have_text(names)


def _search_contacts(page, text):
    page.locator("#contact-search").fill(text)
    page.clock.run_for(300)


@answer_or_error
def test_searching_contacts_again(page, fails):
    first, second = LateAnswer(page, "/contacts?search=A", fails), LateAnswer(page, "/contacts?search=Ben")
    _search_contacts(page, "A")
    first.wait_for_request()
    _search_contacts(page, "Ben")
    second.release()
    _expect_contacts(page, "Ben")
    first.release()
    _expect_contacts(page, "Ben")


@pytest.mark.parametrize("changes", ["text", "filter"])
def test_an_answer_for_an_earlier_contact_search(page, changes):
    """It isn't shown either while the answer for the current text and filter is still on its way."""
    addresses = ("/contacts?search=A", "/contacts?search=Ben") if changes == "text" else ("=unknown", "=named")
    first, second = [LateAnswer(page, address) for address in addresses]
    _search_contacts(page, "A") if changes == "text" else page.locator("#contact-filter").select_option("unknown")
    first.wait_for_request()
    _search_contacts(page, "Ben") if changes == "text" else page.locator("#contact-filter").select_option("named")
    second.wait_for_request()
    first.release()
    _expect_contacts(page, "Ada", "Ben", "Cleo")
    second.release()
    _expect_contacts(page, *(["Ben"] if changes == "text" else ["Ada", "Ben", "Cleo"]))


@answer_or_error
def test_changing_the_contact_filter_again(page, fails):
    late = LateAnswer(page, "filter=unknown", fails)
    page.locator("#contact-filter").select_option("unknown")
    late.wait_for_request()
    page.locator("#contact-filter").select_option("named")
    late.release()
    _expect_contacts(page, "Ada", "Ben", "Cleo")


@pytest.mark.parametrize("search_fails, refresh_fails", [(False, False), (False, True), (True, False)])
def test_a_refresh_during_a_contact_search(page, admin, search_fails, refresh_fails):
    refresh = LateAnswer(page, "/contacts?", refresh_fails)
    search = LateAnswer(page, "/contacts?", search_fails)
    _search_contacts(page, "Ben")
    search.wait_for_request()
    _upload(page, admin, "sms", [_text(BEN, "Newest", 121) | {"contact_name": "Ben"}])
    refresh.release()
    search.release()
    _expect_contacts(page, "Ben")
    expect(page.locator(".contact-count")).to_have_text("60" if refresh_fails else "61")


# ---- The end of a sync


@pytest.fixture
def requests(page):
    requests = []
    page.on("request", lambda request: requests.append(request.url.split("/api/")[-1].split("/")[0].split("?")[0]))
    return requests


@pytest.mark.parametrize("status, alerts", [("error", ["Sync failed: Made-up error"]), ("success", [])])
def test_slow_answers_about_a_sync(page, dialogs, requests, status, alerts):
    held = []
    page.route("**/api/sync", lambda route: route.fulfill(json={}))
    page.route("**/api/sync/status", held.append)
    _open(page, "Ada")
    _expect_open(page, "Ada")
    requests.clear()

    with page.expect_response("**/api/sync"):
        page.locator("#sync-btn").click()
    for status_now in "running", status:
        page.evaluate(NEXT_FRAME)
        page.clock.run_for(7000)
        deadline = time.monotonic() + 10
        while not held:
            assert time.monotonic() < deadline
            page.wait_for_timeout(5)
        page.evaluate(NEXT_FRAME)
        assert len(held) == 1  # it waits for the answer before it asks again
        with page.expect_response("**/api/sync/status"):
            held.pop().fulfill(json=SYNCED | {"status": status_now, "error": "Made-up error"})
    expect(page.locator("#sync-btn")).to_be_enabled()
    page.clock.run_for(7000)
    page.wait_for_function("used.filter(url => url.includes('/calls/')).length === 2")

    assert dialogs == alerts
    assert sorted(requests) == ["calls", "contacts", "conversations", "sync", "sync", "sync"]


def test_unusable_answers_about_a_sync(page, admin, dialogs, requests):
    answers = [
        lambda route: route.abort(),
        lambda route: route.fulfill(status=500, body="Made-up error"),
        lambda route: route.fulfill(body="<p>Made-up web page</p>"),
        lambda route: route.fulfill(json=None),
        lambda route: route.fulfill(json={}),
        lambda route: route.fulfill(json={"status": "running"}),
        lambda route: route.fulfill(json=SYNCED),
    ]
    page.route("**/api/sync", lambda route: route.fulfill(json={}))
    page.route("**/api/sync/status", lambda route: answers.pop(0)(route))
    _import(admin, "sms", [_text(ADA, "Newest", 121)])
    requests.clear()
    page.locator("#sync-btn").click()
    while answers:
        expect(page.locator("#sync-btn")).to_be_disabled()
        page.clock.run_for(500)
    expect(page.locator(".contact-count").first).to_have_text("121")
    expect(page.locator("#sync-btn")).to_be_enabled()
    page.clock.run_for(7000)
    assert dialogs == []
    assert requests == ["sync"] * 8 + ["contacts"]
