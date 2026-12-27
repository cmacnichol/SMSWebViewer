"""Drafts and messages that failed or weren't sent look different from sent ones, with the same words everywhere."""

import csv
import io

import pytest
from playwright.sync_api import expect

from tests.support import ADA, ai_client, checked, get_json
from tests.test_keeping_your_place import CHAT, DESKTOP, PHONE
from tests.test_reading_conversations import BOOTSTRAP, LOWEST_CONTRAST
from tests.test_switching_conversations import _import, _open, _search_everywhere

MINUTE = 60 * 1000
NOON = 1710504000000  # March 15, 2024, in UTC

# What Android calls inbox, sent, draft, outbox, failed and queued, and a number that it doesn't use
SMS = {1: "Received", 2: "Sent", 3: "Draft", 4: "Not sent", 5: "Failed", 6: "Not sent", 9: "Unknown status"}
MMS = {1: "Received", 2: "Sent", 3: "Draft", 4: "Not sent", 5: "Failed", 9: "Unknown status"}
MESSAGES = [(f"Text {number}", status) for number, status in SMS.items()] + [
    (f"Picture {number}", status) for number, status in MMS.items()
]
MARKED = [(body, status) for body, status in MESSAGES if status not in ("Received", "Sent")]


@pytest.fixture(autouse=True)
def backup(admin):
    common = {"address": ADA, "contact_name": "Ada", "readable_date": "Mar 15, 2024"}
    texts = [
        common | {"type": str(number), "body": f"Text {number}", "date": str(NOON + number * MINUTE)} for number in SMS
    ]
    _import(admin, "sms", texts)
    pictures = "".join(
        f"""<mms address="{ADA}" contact_name="Ada" readable_date="Mar 15, 2024" msg_box="{number}"
            date="{NOON + (100 + number) * MINUTE}">
            <parts><part ct="text/plain" text="Picture {number}"/></parts></mms>"""
        for number in MMS
    )
    file = {"file": ("made-up.xml", f"<smses>{pictures}</smses>".encode(), "text/xml")}
    checked(admin.post("/api/upload", files=file, data={"file_type": "sms"}))


def test_in_the_web_api(admin):
    for messages in (
        get_json(admin, f"/api/conversations/{ADA}"),
        reversed(get_json(admin, "/api/search/global", q="e")),
    ):
        messages = list(messages)
        assert [(message["body"], message["status"]) for message in messages] == MESSAGES
        assert [message["type"] for message in messages] == [*SMS, *MMS]  # as before


def test_in_the_csv_export(admin):
    text = checked(admin.get(f"/api/export/csv/{ADA}")).text
    rows = csv.DictReader(io.StringIO(text, newline=""), delimiter="\t")
    assert [(row["Message"], row["Type"]) for row in rows] == MESSAGES


def test_in_the_ai_tools(live_app, admin):
    ai = ai_client(live_app, admin)
    dates = {"start_date_iso": "2024-03-01T00:00:00Z", "end_date_iso": "2024-04-01T00:00:00Z"}
    for messages in (
        ai.records("search_messages", query="e"),
        ai.records("get_conversation_context", normalized_number=ADA),
        ai.records("get_messages_by_date_range", normalized_number=ADA, **dates),
    ):
        assert {message["body"]: message["status"] for message in messages} == dict(MESSAGES)
        directions = {message["body"]: message["direction"] for message in messages}  # as before
        assert directions == {body: "received" if status == "Received" else "sent" for body, status in MESSAGES}

    lines = ai.text("get_conversation_text", normalized_number=ADA, days=365 * 100).splitlines()
    speakers = {"Received": "Ada", "Sent": "Me"}
    assert lines == [f"[Mar 15, 2024] {speakers.get(status, f'Me ({status})')}: {body}" for body, status in MESSAGES]


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
@pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_on_the_page(page, size, dark):
    page.route("**/bootstrap.min.css", lambda route: route.fulfill(body=BOOTSTRAP, content_type="text/css"))
    page.add_init_script(f"localStorage.setItem('darkMode', {str(dark).lower()})")
    page.set_viewport_size(size)
    page.goto("/static/index.html")

    def expect_marks(message, with_time):
        expect(page.locator(message)).to_have_count(len(MESSAGES))
        for body, status in MESSAGES:
            box = page.locator(message).filter(has=page.get_by_text(body, exact=True))
            mark = box.locator(".message-status")
            if (body, status) not in MARKED:
                expect(mark).to_have_count(0)
                continue
            expect(mark).to_have_text(status)
            mark.scroll_into_view_if_needed()
            expect(mark).to_be_in_viewport()
            assert mark.evaluate(LOWEST_CONTRAST)[0] >= 4.5
            assert status in box.aria_snapshot()  # what a screen reader is told
        if with_time:  # a normal message has its text and its time, and nothing else
            sent = page.locator(message).filter(has=page.get_by_text("Text 2", exact=True))
            parts = sent.locator(".message-bubble > *").all()
            assert [part.get_attribute("class") for part in parts] == [None, "message-time"]

    _open(page, "Ada")
    expect_marks(".message-row", with_time=True)
    if size == PHONE:
        page.locator("#btn-mobile-back").click()
    _search_everywhere(page, "e")
    expect_marks(f"{CHAT} .card", with_time=False)
    for body, status in ("Text 1", "Received"), ("Text 2", "Sent"):
        card = page.locator(".card").filter(has=page.get_by_text(body, exact=True))
        expect(card.locator(".small.text-muted")).to_have_text(f" {status}")
