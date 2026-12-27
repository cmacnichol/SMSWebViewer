"""Conversations can be read as they were written, in light and dark mode, on a computer and a phone."""

import re

import pytest
from playwright.sync_api import expect

from tests.support import ADA, checked, import_record
from tests.test_keeping_your_place import ALL_IN_PLACE, CHAT, DESKTOP, NEXT_FRAME, PHONE
from tests.test_switching_conversations import _backup, _import, _open, _search_everywhere, _text

# The parts of Bootstrap, which is out of reach, that these tests depend on
BOOTSTRAP = """
    :root { --bs-body-bg: #fff; --bs-body-color: #212529; --bs-link-color: #0d6efd; }
    [data-bs-theme=dark] { --bs-body-bg: #212529; --bs-body-color: #dee2e6; --bs-link-color: #6ea8fe; }
    a { color: var(--bs-link-color); }
    .modal-content, .card { background-color: var(--bs-body-bg); }
    .card { color: var(--bs-body-color); }
    .text-dark { color: #212529 !important; }
    .bg-warning { background-color: #ffc107; }
    .form-control { display: block; box-sizing: border-box; width: 100%; height: 31px; }
"""

# Every odd day has one message, every even day has five. Opening the conversation shows the last 50 of these
# 84 messages, which start in the middle of day 12.
MESSAGES = {f"Day {day:02}, message {n}": day for day in range(1, 29) for n in range(1, 6 if day % 2 == 0 else 2)}

DAY_NAMES = """days => days.map(day => new Date(Date.UTC(2024, 0, day, 12))
    .toLocaleDateString(undefined, { weekday: "long", year: "numeric", month: "short", day: "numeric" }))"""

# Scrolls until the message with this text is right below the date label at the top
SCROLL_BELOW_LABEL = """(list, text) => {
    const row = [...list.querySelectorAll(".message-row")].find(row => row.innerText.startsWith(text));
    const label = list.querySelector(".date-divider");
    list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top - label.offsetHeight;
}"""

SHOW_OTHER_LABELS = """(label, visibility) => {
    for (const other of document.querySelectorAll(".date-divider")) {
        if (other !== label) other.style.visibility = visibility;
    }
}"""

TOP = "(list, text) => [...list.children].find(row => row.innerText.startsWith(text)).getBoundingClientRect().top"

# The lowest contrast between text and what is behind it, as WCAG defines it, and that text
LOWEST_CONTRAST = """box => {
    const numbers = (color) => color.match(/[\\d.]+/g).map(Number);
    const luminance = (color) => numbers(color).slice(0, 3)
        .map(v => v / 255 <= 0.04045 ? v / 255 / 12.92 : ((v / 255 + 0.055) / 1.055) ** 2.4)
        .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
    const background = (node) => {
        const color = getComputedStyle(node).backgroundColor;
        return numbers(color)[3] === 0 ? background(node.parentElement) : color;
    };
    return [box, ...box.querySelectorAll("*")]
        .filter(node => node.offsetHeight && [...node.childNodes].some(c => c.nodeType === 3 && c.data.trim()))
        .map(node => {
            const [a, b] = [getComputedStyle(node).color, background(node)].map(luminance).sort((a, b) => b - a);
            return [(a + 0.05) / (b + 0.05), node.innerText];
        })
        .sort(([a], [b]) => a - b)[0];
}"""


@pytest.fixture
def page(page):
    page.on("dialog", lambda dialog: dialog.accept())
    page.route("**/bootstrap.min.css", lambda route: route.fulfill(body=BOOTSTRAP, content_type="text/css"))
    page.set_viewport_size(DESKTOP)
    return page


desktop_and_phone = pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])


# ---- Line breaks


@pytest.mark.parametrize(
    "body, shown",
    [
        ("Shopping:\n- milk\n- bread", "Shopping:\n- milk\n- bread"),
        ("Shopping:\r\n- milk\r\n- bread", "Shopping:\n- milk\n- bread"),
        ("Milk\n\n\n\nBread", "Milk\n\n\n\nBread"),
        ("<b>Milk</b>\n<br>\n&amp; bread", "<b>Milk</b>\n<br>\n&amp; bread"),
        ("Milk  and   bread", "Milk and bread"),
    ],
    ids=["line breaks", "Windows line breaks", "blank lines", "HTML", "no line breaks"],
)
def test_line_breaks(page, admin, body, shown):
    import_record(admin, "sms", address=ADA, date="1710504000000", type="1", body=body, contact_name="Ada")
    page.goto("/static/index.html")
    _open(page, "Ada")
    text = page.locator(f"{CHAT} .message-bubble > div:first-child")
    expect(text).to_have_text(body)
    assert text.inner_text().replace("\r", "") == shown

    page.locator("#toggle-search").click()
    page.locator("#conversation-search").fill("milk")
    expect(text.locator("mark")).to_have_text("milk", ignore_case=True)
    assert text.inner_text().replace("\r", "") == shown

    _search_everywhere(page, "milk")
    result = page.locator(f"{CHAT} .card .message-bubble")
    expect(result.locator("mark")).to_have_text("milk", ignore_case=True)
    assert result.inner_text().replace("\r", "") == shown


@desktop_and_phone
@pytest.mark.parametrize("word", ["https://example.com/" + "a" * 300, "o" * 300], ids=["link", "word"])
def test_long_words_stay_in_the_bubble(page, admin, size, word):
    body = f"Look:\n{word}\nmilk"
    import_record(admin, "sms", address=ADA, date="1710504000000", type="1", body=body, contact_name="Ada")
    page.set_viewport_size(size)
    page.goto("/static/index.html")
    _open(page, "Ada")
    page.locator(".message-row").wait_for()
    fits = "node => node.scrollWidth <= node.clientWidth"
    assert page.locator(CHAT).evaluate(fits) and page.locator(".message-bubble").evaluate(fits)
    if size == PHONE:
        page.locator("#btn-mobile-back").click()
    _search_everywhere(page, "milk")
    page.locator(".card").wait_for()
    assert page.locator(CHAT).evaluate(fits) and page.locator(".message-bubble").evaluate(fits)


# ---- Date labels


@pytest.fixture
def conversation(page, admin):
    texts = [_text(ADA, body, day - 1 + int(body[-1]) / 100) for body, day in MESSAGES.items()]
    _import(admin, "sms", [text | {"contact_name": "Ada"} for text in texts])
    page.goto("/static/index.html")


def _expect_labels(page, days):
    """There is one label for each of these days, and the first one is above all messages."""
    expect(page.locator(".date-divider")).to_have_text(page.evaluate(DAY_NAMES, list(days)))
    expect(page.locator(f"{CHAT} > :first-child")).to_have_class("date-divider")


def _expect_one_label_at_the_top(page, days):
    """Scroll to these days, and compare the label at the top with how it looks when there are no others."""
    page.wait_for_function(ALL_IN_PLACE)
    chat = page.locator(CHAT)
    chat.evaluate("list => list.scrollIntoView()")
    box = chat.bounding_box()
    for day in days:
        chat.evaluate(SCROLL_BELOW_LABEL, f"Day {day:02}, message 1")
        page.evaluate(NEXT_FRAME)
        [name] = page.evaluate(DAY_NAMES, [day])
        label = chat.get_by_text(name, exact=True).locator("..")
        height = label.bounding_box()["height"]
        at_the_top = "([x, y]) => document.elementFromPoint(x, y).closest('.date-divider')?.textContent"
        assert page.evaluate(at_the_top, [box["x"] + box["width"] / 2, box["y"] + 3]) == name

        # Without the round corners of the chat window
        top = {"x": box["x"] + 8, "y": box["y"], "width": box["width"] - 16, "height": height}
        with_others = page.screenshot(clip=top)
        label.evaluate(SHOW_OTHER_LABELS, "hidden")
        assert page.screenshot(clip=top) == with_others, f"Something else shows behind the label for {name}"
        label.evaluate(SHOW_OTHER_LABELS, "visible")


@desktop_and_phone
@pytest.mark.usefixtures("conversation")
def test_date_labels_while_scrolling(page, size):
    page.set_viewport_size(size)
    _open(page, "Ada")
    _expect_labels(page, range(12, 29))
    _expect_one_label_at_the_top(page, [*range(22, 12, -1), *range(13, 23)])

    # Older messages appear without moving the ones that are in view, and without a second label for day 12
    chat = page.locator(CHAT)
    chat.evaluate("list => { list.scrollTop = 1; }")
    page.evaluate(NEXT_FRAME)
    before = chat.evaluate(TOP, "Day 12, message 4")
    chat.evaluate("list => { list.scrollTop = 0; }")
    _expect_labels(page, range(1, 29))
    page.wait_for_function(ALL_IN_PLACE)
    assert chat.evaluate(TOP, "Day 12, message 4") == pytest.approx(before + 1, abs=1)
    _expect_one_label_at_the_top(page, [*range(12, 1, -1), *range(2, 23)])


@pytest.mark.usefixtures("conversation")
def test_date_labels_after_opening_a_search_result(page):
    _search_everywhere(page, "Day 16, message 3")
    page.locator(".card").click()
    page.wait_for_function("""() => {
        const boxes = [".highlight-pulse", "#chat-window"].map(s => document.querySelector(s)?.getBoundingClientRect());
        return boxes[0] && Math.abs((boxes[0].top + boxes[0].bottom - boxes[1].top - boxes[1].bottom) / 2) < 30;
    }""")
    _expect_labels(page, range(8, 29))
    _expect_one_label_at_the_top(page, [*range(16, 8, -1), *range(9, 23)])


@pytest.mark.usefixtures("conversation")
def test_date_labels_after_a_search_in_the_conversation(page):
    _open(page, "Ada")
    page.locator("#toggle-search").click()
    page.locator("#conversation-search").fill("message 1")
    _expect_labels(page, range(1, 29))
    page.locator("#conversation-search").fill("message 5")
    _expect_labels(page, range(2, 29, 2))


@pytest.mark.parametrize("newer", [50, 60], ids=["not yet loaded", "partly loaded"])
def test_the_same_day_of_another_year(page, admin, newer):
    """March 15 was a Friday in both years. Opening the conversation shows the last 50 messages."""
    noon = {2019: 1552651200000, 2024: 1710504000000}
    times = [noon[2019] + n for n in range(5)] + [noon[2024] + n for n in range(newer)]
    texts = [{"address": ADA, "contact_name": "Ada", "type": "1", "body": "Hi", "date": str(time)} for time in times]
    _import(admin, "sms", texts)
    page.goto("/static/index.html")
    _open(page, "Ada")
    labels = page.locator(".date-divider")
    expect(labels).to_have_text([re.compile("Fri.*2024")])
    page.wait_for_function(ALL_IN_PLACE)

    page.locator(CHAT).evaluate("list => { list.scrollTop = 0; }")
    expect(page.locator(".message-row")).to_have_count(len(times))
    expect(labels).to_have_text([re.compile("Fri.*2019"), re.compile("Fri.*2024")])
    shown = page.locator(f"{CHAT} > *").evaluate_all("rows => rows.map(row => row.className.split(' ')[0])")
    assert shown == ["date-divider", *["message-row"] * 5, "date-divider", *["message-row"] * newer]


@pytest.mark.usefixtures("conversation")
def test_a_message_behind_the_date_label(page):
    """It can't be seen, so a refresh keeps the first message below the label in its place instead."""
    _open(page, "Ada")
    page.locator(".message-row").first.wait_for()
    page.wait_for_function(ALL_IN_PLACE)
    chat = page.locator(CHAT)
    chat.evaluate(SCROLL_BELOW_LABEL, "Day 20, message 3")
    before = chat.evaluate(TOP, "Day 20, message 3")

    backup = _backup("sms", [_text(ADA, "In between", 19.025)])
    page.locator("#xml-upload-input").set_input_files({"name": "sms.xml", "mimeType": "text/xml", "buffer": backup})
    expect(page.get_by_text("In between", exact=True)).to_have_count(1)
    page.evaluate(NEXT_FRAME)
    assert chat.evaluate(TOP, "Day 20, message 3") == pytest.approx(before, abs=1)


@pytest.mark.usefixtures("conversation")
def test_the_keyboard_focus_is_never_behind_the_date_label(page):
    def add_attachments(route):
        messages = route.fetch().json()
        media = {"source": "mms", "has_media": True, "media_parts": [{"id": 1, "content_type": "image/png"}]}
        route.fulfill(json=[message | media for message in messages])

    page.route("**/api/conversations/*", add_attachments)
    _open(page, "Ada")
    page.locator(".message-row button").last.focus()
    for _ in range(20):
        page.keyboard.press("Shift+Tab")
        button = page.locator(".message-row button:focus")
        assert button.evaluate("""button => {
            const { x, y } = button.getBoundingClientRect();
            return document.elementFromPoint(x + 5, y + 5) === button;
        }""")


# ---- The search bar on a phone


@pytest.mark.usefixtures("conversation")
def test_the_search_bar_on_a_phone(page):
    page.set_viewport_size(PHONE)
    _open(page, "Ada")
    page.locator("#toggle-search").click()
    bar, tabs = page.locator("#search-bar-container"), page.locator("#content-tabs")
    page.wait_for_function(ALL_IN_PLACE)
    last_field = bar.locator("input").last.bounding_box()
    assert last_field["y"] + last_field["height"] <= tabs.bounding_box()["y"]
    expect(bar.locator("input")).to_have_count(3)


# ---- Dark mode


def _switch_mode(page, background):
    page.locator("#dark-mode-toggle").click()
    expect(page.locator("body")).to_have_css("background-color", background)
    page.wait_for_function(ALL_IN_PLACE)


@pytest.mark.usefixtures("conversation")
def test_dark_mode(page, admin):
    checked(admin.post("/api/user/tokens", json={"description": "Made-up token", "is_global": True}))
    page.goto("/static/index.html")
    dialogs = page.locator(".modal-content")
    expect(dialogs).to_have_count(5)
    for dialog in "#tokensModal", "#userManagementModal", "#settingsModal":
        page.locator(dialog).dispatch_event("show.bs.modal")
    page.get_by_text("Created: ").wait_for()
    page.get_by_text("Total Calls").wait_for()
    _search_everywhere(page, "Day 16")
    expect(page.locator(".card")).to_have_count(5)
    light = [box.evaluate("box => getComputedStyle(box).backgroundColor") for box in dialogs.all()]

    _switch_mode(page, "rgb(18, 18, 18)")
    for box in [*dialogs.all(), *page.locator(".card").all()]:
        expect(box).to_have_css("background-color", "rgb(30, 30, 30)")
        contrast, text = box.evaluate(LOWEST_CONTRAST)
        assert contrast >= 4.5, text

    page.reload()
    expect(page.locator("body")).to_have_css("background-color", "rgb(18, 18, 18)")
    expect(dialogs.first).to_have_css("background-color", "rgb(30, 30, 30)")

    _switch_mode(page, "rgb(248, 249, 250)")
    assert [box.evaluate("box => getComputedStyle(box).backgroundColor") for box in dialogs.all()] == light
