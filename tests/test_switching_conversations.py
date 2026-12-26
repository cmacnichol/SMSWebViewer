"""The page shows the messages and calls of the selected contact, however late an earlier answer arrives."""

import time
import xml.etree.ElementTree as ET
from urllib.parse import quote

import pytest
from playwright.sync_api import expect

from tests.support import ADA, BEN, CLEO, checked

DAY = 24 * 60 * 60 * 1000
NOON_ON_NEW_YEARS_DAY = 1704110400000  # 2024, in UTC, so it is the same day in nearly every time zone

MESSAGES = {
    # More than the 50 that are shown at first
    "Ada": [f"Ada message {n:03}" for n in range(1, 121)],
    "Ben": [f"Ben message {n:03}" for n in range(1, 61)],
    "Cleo": [f"Cleo message {n:03}" for n in range(1, 4)],
}
CONVERSATION = {name: f"/conversations/{quote(address)}" for name, address in (("Ada", ADA), ("Ben", BEN))}
CALLS = {name: f"/calls/{quote(address)}" for name, address in (("Ada", ADA), ("Ben", BEN))}

answer_or_error = pytest.mark.parametrize("fails", [False, True], ids=["answer", "error"])
messages_or_calls = pytest.mark.parametrize("late", [CONVERSATION["Ada"], CALLS["Ada"]], ids=["messages", "calls"])

# Lets a test wait until the page has used an answer. A timer runs after everything the page does with it.
RECORD_USED_ANSWERS = """
    window.used = [];
    const { fetch } = window, { json } = Response.prototype;
    const record = (url) => setTimeout(() => used.push(new URL(url, location).href));
    window.fetch = (...args) => fetch(...args).catch(e => { record(args[0]); throw e; });
    Response.prototype.json = function () {
        return json.call(this).then(data => { record(this.url); return data; });
    };
"""

FAKE_PDF = """
    window.pdf = [];
    window.jspdf = { jsPDF: class {
        setFontSize() {}
        setTextColor() {}
        addPage() {}
        splitTextToSize(text) { return [text]; }
        text(text) { pdf.push(text); }
        save() {}
    } };
"""


def _backup(kind, records):
    backup = ET.Element("calls" if kind == "call" else "smses")
    for record in records:
        ET.SubElement(backup, kind, record)
    return ET.tostring(backup)


def _import(client, kind, records):
    checked(
        client.post(
            "/api/upload",
            files={"file": ("made-up.xml", _backup(kind, records), "text/xml")},
            data={"file_type": "calls" if kind == "call" else "sms"},
        )
    )


def _text(address, body, day):
    return {"address": address, "date": str(int(NOON_ON_NEW_YEARS_DAY + day * DAY)), "type": "1", "body": body}


@pytest.fixture(autouse=True)
def conversations(admin):
    for name, address in ("Ada", ADA), ("Ben", BEN), ("Cleo", CLEO):
        texts = [_text(address, body, day) | {"contact_name": name} for day, body in enumerate(MESSAGES[name])]
        _import(admin, "sms", texts)
        call = {"number": address, "date": "1704110400000", "type": "1", "duration": "5", "contact_name": name}
        _import(admin, "call", [call | {"readable_date": f"Call with {name}"}])


@pytest.fixture
def page(page):
    page.add_init_script(RECORD_USED_ANSWERS)
    page.add_init_script(FAKE_PDF)
    page.goto("/static/index.html")
    page.locator("#toggle-search").click()
    return page


class LateAnswer:
    """Holds back the answer to the page's next request for this address, until the test releases it."""

    def __init__(self, page, address, fails=False):
        self._page = page
        self._fails = fails
        self._route = self._answer = None
        page.route(lambda url: address in url, self._hold_first)

    def _hold_first(self, route):
        if self._route:
            route.fallback()
        else:
            self._route = route
            self._answer = None if self._fails else route.fetch()

    def wait_for_request(self):
        deadline = time.monotonic() + 30
        while not (self._answer or self._route and self._fails):
            assert time.monotonic() < deadline, "The page didn't make the request"
            self._page.wait_for_timeout(5)  # Playwright only reports requests during its own calls

    def release(self):
        """Let the answer through and wait until the page has dealt with it."""
        self.wait_for_request()
        url = self._route.request.url
        times_used = "url => used.filter(u => u === url).length"
        before = self._page.evaluate(times_used, url)
        self._route.abort() if self._fails else self._route.fulfill(response=self._answer)
        self._page.wait_for_function(f"([url, before]) => ({times_used})(url) > before", arg=[url, before])


def _open(page, name):
    page.locator("#contact-list li").filter(has_text=name).click()


def _search_everywhere(page, text):
    page.locator("#global-search").fill(text)
    page.locator("#global-search").press("Enter")


def _open_result(page, body):
    _search_everywhere(page, body)
    page.locator("#chat-window .card").filter(has_text=body).click()


def _expect_messages(page, bodies):
    expect(page.locator("#chat-window .message-bubble > div:first-child")).to_have_text(bodies)


def _expect_open(page, name, bodies=None):
    """This contact is selected, and nobody else's messages or calls are shown."""
    expect(page.locator("#contact-list .active .contact-name")).to_have_text(name)
    _expect_messages(page, bodies or MESSAGES[name][-50:])
    expect(page.locator("#calls-window")).to_have_text(f"IncomingCall with {name}5s")


def _expect_jump(page, body):
    expect(page.locator("#chat-window .highlight-pulse > div:first-child")).to_have_text(body)
    expect(page.locator("#chat-window").get_by_text(body)).to_be_in_viewport()


def _expect_results(page, *bodies):
    """Search results are shown, and no contact is selected."""
    expect(page.locator("#chat-window .card .message-bubble")).to_have_text(bodies)
    expect(page.locator("#chat-window .message-row")).to_have_count(0)
    expect(page.locator("#contact-list .active")).to_have_count(0)
    expect(page.locator("#calls-window")).to_have_text("Select a contact to view call history")


@messages_or_calls
@answer_or_error
def test_opening_another_contact(page, late, fails):
    ada = LateAnswer(page, late, fails)
    _open(page, "Ada")
    ada.wait_for_request()
    _open(page, "Ben")
    _expect_open(page, "Ben")
    ada.release()
    _expect_open(page, "Ben")


def test_opening_several_contacts(page):
    ada, ben = LateAnswer(page, CONVERSATION["Ada"]), LateAnswer(page, CONVERSATION["Ben"])
    _open(page, "Ada")
    _open(page, "Ben")
    _open(page, "Cleo")
    ben.release()
    ada.release()
    _expect_open(page, "Cleo")


@messages_or_calls
@answer_or_error
def test_returning_to_a_contact(page, late, fails):
    """Both answers are for the selected contact, but the first one is still out of date."""
    first = LateAnswer(page, late, fails)
    _open(page, "Ada")
    first.wait_for_request()
    _open(page, "Ben")
    _expect_open(page, "Ben")
    _open(page, "Ada")
    _expect_open(page, "Ada")
    page.locator("#conversation-search").fill("message 01")
    first.release()
    _expect_open(page, "Ada", MESSAGES["Ada"][9:19])


@answer_or_error
@pytest.mark.parametrize("name", ["Ada", "Ben"])
def test_opening_a_search_result_while_a_conversation_loads(page, name, fails):
    late = LateAnswer(page, CONVERSATION[name], fails)
    _open(page, name)
    late.wait_for_request()
    _open_result(page, "Ada message 005")
    _expect_jump(page, "Ada message 005")
    late.release()
    _expect_open(page, "Ada", MESSAGES["Ada"])
    expect(page.get_by_text("Ada message 005")).to_be_in_viewport()


@answer_or_error
def test_opening_a_contact_while_a_search_result_loads(page, fails):
    ada = LateAnswer(page, CONVERSATION["Ada"], fails)
    _open_result(page, "Ada message 005")
    _open(page, "Ben")
    _expect_open(page, "Ben")
    ada.release()
    _expect_open(page, "Ben")


@answer_or_error
def test_opening_a_contact_while_a_search_runs(page, fails):
    search = LateAnswer(page, "/search/global", fails)
    _search_everywhere(page, "Ada message 005")
    _open(page, "Ben")
    _expect_open(page, "Ben")
    search.release()
    _expect_open(page, "Ben")


@messages_or_calls
@answer_or_error
def test_searching_while_a_conversation_loads(page, late, fails):
    ada = LateAnswer(page, late, fails)
    _open(page, "Ada")
    ada.wait_for_request()
    _search_everywhere(page, "Ben message 002")
    expect(page.locator("#chat-window .card")).to_have_count(1)
    ada.release()
    _expect_results(page, "Ben message 002")


@answer_or_error
def test_searching_again_while_a_search_runs(page, fails):
    first = LateAnswer(page, "/search/global", fails)
    _search_everywhere(page, "Ada message 005")
    _search_everywhere(page, "Ben message 002")
    _expect_results(page, "Ben message 002")
    first.release()
    _expect_results(page, "Ben message 002")


@pytest.mark.parametrize(
    "field, value, bodies",
    [
        ("#conversation-search", "message 01", MESSAGES["Ben"][9:19]),
        ("#search-start-date", "2024-02-28", MESSAGES["Ben"][58:]),
        ("#search-end-date", "2024-01-02", MESSAGES["Ben"][:2]),
    ],
    ids=["text", "start date", "end date"],
)
def test_filtering_while_messages_load(page, field, value, bodies):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    ben = LateAnswer(page, CONVERSATION["Ben"])
    _open(page, "Ben")
    page.locator(field).fill(value)
    ben.release()
    _expect_open(page, "Ben", bodies)
    expect(page.locator(field)).to_have_value(value)
    expect(page.locator("mark")).to_have_text(["message 01"] * 10 if value == "message 01" else [])


def test_opening_another_contact_clears_the_filter(page):
    """It is cleared at once, so that nothing typed afterwards is lost."""
    fields = {"#conversation-search": "Ada", "#search-start-date": "2024-01-02", "#search-end-date": "2024-01-03"}
    _open(page, "Ada")
    _expect_open(page, "Ada")
    for field, value in fields.items():
        page.locator(field).fill(value)
    _expect_messages(page, MESSAGES["Ada"][1:3])

    ben = LateAnswer(page, CONVERSATION["Ben"])
    _open(page, "Ben")
    for field in fields:
        expect(page.locator(field)).to_have_value("")
    ben.release()
    _expect_open(page, "Ben")


@pytest.mark.parametrize("loading", [True, False], ids=["loading", "failed"])
@pytest.mark.parametrize("action", ["nothing", "search", "date", "scroll", "pdf"])
def test_the_previous_messages_are_gone(page, loading, action):
    dialogs = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.accept()))
    _open(page, "Ada")
    _expect_open(page, "Ada")
    ben = LateAnswer(page, CONVERSATION["Ben"], fails=True)
    _open(page, "Ben")
    if not loading:
        ben.release()

    if action == "search":
        page.locator("#conversation-search").fill("Ada")
    elif action == "date":
        page.locator("#search-start-date").fill("2024-01-02")
    elif action == "scroll":
        page.locator("#chat-window").dispatch_event("scroll")
    elif action == "pdf":
        page.locator("#export-pdf").dispatch_event("click")  # its menu needs Bootstrap to open
        assert dialogs == ["Select a contact with messages first."]
    # Replacing a long conversation scrolls to the top, which the page is told of when it next draws
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => setTimeout(done)))")

    assert page.evaluate("pdf") == []
    expect(page.locator("#chat-window .message-row")).to_have_count(0)
    expect(page.locator("#chat-window")).to_contain_text("Loading messages" if loading else "Failed to load messages")


def test_pdf_export(page):
    _open(page, "Ada")
    _open(page, "Ben")
    _expect_open(page, "Ben")
    page.locator("#export-pdf").dispatch_event("click")
    text = page.evaluate("pdf")
    assert text[1:3] == ["Contact: Ben", f"Number: {BEN}"]
    assert [line for line in text if "message" in line] == MESSAGES["Ben"]


@pytest.mark.parametrize("state", ["results", "no results", "running", "failed"])
def test_filtering_while_search_results_are_shown(page, state):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    if state in ("running", "failed"):
        search = LateAnswer(page, "/search/global", fails=True)
    _search_everywhere(page, "Nobody wrote this" if state == "no results" else "Ben message 002")
    if state == "failed":
        search.release()
    elif state == "results":
        expect(page.locator("#chat-window .card")).to_have_count(1)
    elif state == "no results":
        expect(page.locator("#chat-window")).to_contain_text("No messages found matching")
    before = page.locator("#chat-window").inner_html()

    page.locator("#conversation-search").fill("Ada")
    page.locator("#search-start-date").fill("2024-01-02")
    assert page.locator("#chat-window").inner_html() == before
    _expect_results(page, *(["Ben message 002"] if state == "results" else []))


def test_opening_a_search_result_in_a_filtered_conversation(page):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    page.locator("#conversation-search").fill("message 12")
    page.locator("#search-start-date").fill("2024-04-01")
    _expect_messages(page, MESSAGES["Ada"][-1:])

    _open_result(page, "Ada message 005")
    _expect_jump(page, "Ada message 005")
    _expect_open(page, "Ada", MESSAGES["Ada"])
    expect(page.locator("#conversation-search")).to_have_value("")
    expect(page.locator("#search-start-date")).to_have_value("")


def test_filtering_while_a_search_result_loads(page):
    ada = LateAnswer(page, CONVERSATION["Ada"])
    _open_result(page, "Ada message 005")
    page.locator("#conversation-search").fill("message 00")
    ada.release()
    _expect_jump(page, "Ada message 005")
    _expect_open(page, "Ada", MESSAGES["Ada"][:9])


def _upload(page, admin, text):
    page.on("dialog", lambda dialog: dialog.accept())
    file = {"name": "made-up.xml", "mimeType": "text/xml", "buffer": _backup("sms", [text])}
    page.locator("#xml-upload-input").set_input_files(file)


def _sync(page, admin, text):
    """Google Drive is out of reach, so import the message another way and tell the page that the sync has ended."""
    _import(admin, "sms", [text])
    page.route("**/api/sync", lambda route: route.fulfill(json={}))
    status = {"status": "success", "timestamp": "2024-01-01T12:00:00Z"}
    page.route("**/api/sync/status", lambda route: route.fulfill(json=status))
    page.locator("#sync-btn").click()


import_more = pytest.mark.parametrize("import_more", [_upload, _sync])


@import_more
def test_an_import_keeps_the_filter(page, admin, import_more):
    _open(page, "Ada")
    _expect_open(page, "Ada")
    page.locator("#conversation-search").fill("message 12")
    page.locator("#search-end-date").fill("2024-12-31")
    _expect_messages(page, ["Ada message 120"])

    import_more(page, admin, _text(ADA, "Ada message 121", day=121))
    _expect_open(page, "Ada", ["Ada message 120", "Ada message 121"])
    expect(page.locator("#conversation-search")).to_have_value("message 12")
    expect(page.locator("#search-end-date")).to_have_value("2024-12-31")


@import_more
def test_an_import_while_a_search_result_loads(page, admin, import_more):
    first = LateAnswer(page, CONVERSATION["Ada"])
    _open_result(page, "Ada message 005")
    import_more(page, admin, _text(ADA, "Ada message 121", day=121))
    _expect_jump(page, "Ada message 005")
    first.release()
    _expect_open(page, "Ada", [*MESSAGES["Ada"], "Ada message 121"])
    expect(page.get_by_text("Ada message 005")).to_be_in_viewport()
