"""Contact cards, calendar items and other files whose type begins with "text/" are attachments of a message.

The backup app writes their content as data, and "null" where they would have a text.
"""

import base64
import io
import itertools
import json
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from playwright.sync_api import expect
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_maker, engine
from app.models import MMSPart
from app.services import pipeline
from tests.support import ADA, BACKUPS, BEN, ai_client, checked, get_json, import_backup, import_record
from tests.test_drive_connection import _finished, _save_settings, _sync, alerts, user  # noqa: F401, some are fixtures
from tests.test_large_imports import _cut_off, _upload
from tests.test_pdf_export import PDF_STAND_IN

NOON = 1710504000000
CARD = b"BEGIN:VCARD\r\nVERSION:2.1\r\nFN:Cleo Callonby\r\nTEL;CELL:+14155550199\r\nEND:VCARD\r\n"
EVENT = b"BEGIN:VCALENDAR\r\nVERSION:1.0\r\nBEGIN:VEVENT\r\nSUMMARY:Picnic\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
PICTURE = b"\x89PNG made up"
IN_THE_BACKUP = {
    name: base64.b64decode(ET.parse(BACKUPS / "messages.xml").find(f".//part[@name='{name}']").get("data"))
    for name in ("Cleo.vcf", "picnic.vcs")
}


def a_part(kind, data=None, **attributes):
    """What the backup app writes for a part. None leaves out an attribute."""
    attributes = {"ct": kind, "name": "null", "fn": "null", "text": "null"} | attributes
    if data is not None:
        attributes["data"] = data if isinstance(data, str) else base64.b64encode(data).decode()
    return {name: value for name, value in attributes.items() if value is not None}


def text(words):
    return a_part("text/plain", text=words)


def card(name="Cleo.vcf", data=CARD):
    return a_part("text/x-vCard", data, name=name)


def calendar_item(name="picnic.vcs", data=EVENT):
    return a_part("text/x-vCalendar", data, name=name)


def picture(data=PICTURE):
    return a_part("image/png", data)


LAYOUT = a_part("application/smil", text="<smil><body/></smil>")


def make_backup(*messages, address=ADA):
    """A backup of received picture messages, each given as the second it arrived in and a list of its parts."""
    backup = ET.Element("smses")
    for second, parts in messages:
        attributes = {"address": address, "date": str(NOON + second * 1000), "msg_box": "1", "readable_date": "noon"}
        group = ET.SubElement(ET.SubElement(backup, "mms", attributes), "parts")
        for number, part in enumerate(parts):
            ET.SubElement(group, "part", {"seq": str(number)} | part)
    return ET.tostring(backup)


def read(client, address=ADA):
    """The text of each message in a conversation, and its attachments with their names. Those that are shown have none."""
    return [
        (
            message["body"],
            [
                (part["file_name"], checked(client.get(f"/api/mms/{message['id']}/media/{part['id']}")).content)
                for part in message["media_parts"]
            ],
        )
        for message in get_json(client, f"/api/conversations/{address}")
        if message["source"] == "mms"
    ]


def upload(client, backup):
    """Returns how many messages were new, and how many attachments were added to others."""
    answer = checked(_upload(client, backup)).json()
    return answer["mms"], answer["missing_attachments"]


async def _forget_data():
    """Leave the attachments as earlier versions stored them, once the database has been upgraded."""
    async with async_session_maker() as session:
        await session.execute(update(MMSPart).where(MMSPart.content_type.like("text/%")).values(data=None))
        await session.commit()


async def _count_parts():
    async with async_session_maker() as session:
        return await session.scalar(select(func.count(MMSPart.id)))


# ---- What is imported


def test_cards_and_calendar_items_can_be_downloaded(admin, admin_backup):
    assert read(admin, BEN) == [(None, [item]) for item in IN_THE_BACKUP.items()]
    conversation = get_json(admin, f"/api/conversations/{BEN}")
    for (part,), message in ((message["media_parts"], message) for message in conversation if message["source"] == "mms"):
        assert part["display_type"] is None
        response = checked(admin.get(f"/api/mms/{message['id']}/media/{part['id']}"))
        # The browser must neither show nor run it
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-disposition"] == f"attachment; filename*=utf-8''{part['file_name']}"
        assert response.headers["x-content-type-options"] == "nosniff"


def test_the_placeholder_appears_nowhere(live_app, admin, admin_backup):
    assert get_json(admin, "/api/search/global", q="null") == []
    assert get_json(admin, f"/api/conversations/{BEN}", search="null") == []
    csv_export = checked(admin.get(f"/api/export/csv/{BEN}")).content.decode("utf-16")
    assert "null" not in csv_export and csv_export.count("[Media]") == 2
    assert [message["body"] for message in get_json(admin, f"/api/export/json/{BEN}")] == ["Fish & chips tonight?", None, None]

    ai = ai_client(live_app, admin)
    assert ai.records("search_messages", query="null") == []
    assert "null" not in ai.text("get_conversation_text", normalized_number=BEN, days=36500)
    messages = ai.records("get_conversation_context", normalized_number=BEN)
    assert [message["body"] for message in messages] == ["Fish & chips tonight?", None, None]
    for message in messages[1:]:
        (attachment,) = message["attachments"]
        ids = {name: attachment[name] for name in ("mms_id", "part_id")}
        assert "null" not in ai.text("get_media_attachment", **ids)


def test_the_media_export_has_them(admin, admin_backup):
    response = checked(admin.get(f"/api/export/media/{BEN}"))
    with zipfile.ZipFile(io.BytesIO(response.content)) as export:
        files = {Path(name).suffix: export.read(name) for name in export.namelist()}
    assert files == {Path(name).suffix: data for name, data in IN_THE_BACKUP.items()}


@pytest.mark.parametrize(
    ("parts", "body", "attachments"),
    [
        ([card()], None, [("Cleo.vcf", CARD)]),
        ([LAYOUT, text("Her number"), card()], "Her number", [("Cleo.vcf", CARD)]),
        ([card(), text("Her number"), text("Call her")], "Her number\nCall her", [("Cleo.vcf", CARD)]),
        ([picture(), card()], None, [(None, PICTURE), ("Cleo.vcf", CARD)]),
        (
            [card(), text("All of it"), picture(), calendar_item(), card("Dan.vcf", b"Dan")],
            "All of it",
            [("Cleo.vcf", CARD), (None, PICTURE), ("picnic.vcs", EVENT), ("Dan.vcf", b"Dan")],
        ),
    ],
    ids=["alone", "with text", "before two texts", "with a picture", "several"],
)
def test_messages_with_a_card(admin, parts, body, attachments):
    backup = make_backup((0, parts))
    assert upload(admin, backup) == (1, 0)
    assert read(admin) == [(body, attachments)]
    assert upload(admin, backup) == (0, 0)
    assert read(admin) == [(body, attachments)]


@pytest.mark.parametrize(
    ("part", "body", "data"),
    [
        # Every type counts, however it is written
        (a_part("text/calendar; charset=utf-8", EVENT), None, EVENT),
        (a_part("TEXT/X-VCARD", CARD), None, CARD),
        (a_part("Text/x-vCard;charset=UTF-8", CARD, text=None), None, CARD),
        (a_part("text/plain", b"A file"), None, b"A file"),
        (a_part("text/html", b"<p>Hi"), None, b"<p>Hi"),
        (a_part("text/x-vcard", CARD, text=""), None, CARD),
        (a_part("text/x-vcard", CARD, text=None), None, CARD),
        # Text that is really there comes first
        (a_part("text/plain", CARD, text="Hello"), "Hello", None),
        (a_part("text/plain", CARD, text=" "), " ", None),
        (a_part("text/plain", text="Null"), "Null", None),
        # Nothing at all
        (a_part("text/plain"), None, None),
        (a_part("text/plain", text=""), None, None),
        (a_part("text/x-vcard", "null"), None, None),
        (a_part("image/png", "null"), None, None),
        (a_part("text/x-vcard", ""), None, None),
        # Broken
        (a_part("text/x-vcard", "QkVHSU4"), None, None),
        (a_part("text/x-vcard", "Größe"), None, None),
        (a_part("text/x-vcard", "!"), None, None),
    ],
    ids=lambda value: str(value)[:60] if isinstance(value, dict) else "",
)
def test_what_counts_as_text_and_as_an_attachment(admin, part, body, data):
    assert upload(admin, make_backup((0, [part]))) == (1, 0)
    ((stored_body, attachments),) = read(admin)
    assert (stored_body, [content for _, content in attachments]) == (body, [data] if data else [])


def test_an_ordinary_text_can_be_null(admin):
    import_record(admin, "sms", address=ADA, date=str(NOON), type="1", body="null")
    (message,) = get_json(admin, f"/api/conversations/{ADA}")
    assert message["body"] == "null"
    assert len(get_json(admin, "/api/search/global", q="null")) == 1


@pytest.mark.parametrize(
    ("part", "name"),
    [
        (card("Cleo Callonby"), "Cleo Callonby.vcf"),
        (a_part("text/x-vcard", CARD), "attachment_{id}.vcf"),
        (a_part("text/vcard", CARD, name=None, fn=None), "attachment_{id}.vcf"),
        (a_part("TEXT/DIRECTORY; profile=vCard", CARD, name=""), "attachment_{id}.vcf"),
        (a_part("text/calendar; charset=utf-8", EVENT), "attachment_{id}.ics"),
        (a_part("text/x-vCalendar", EVENT), "attachment_{id}.vcs"),
        (a_part("text/x-vCard", CARD, fn="Cleo.vcf", cl="other.vcf"), "Cleo.vcf"),
        (a_part("text/x-vCard", CARD, cl="Cleo.vcf"), "Cleo.vcf"),
        (a_part("text/x-vCard", CARD, cl="null"), "attachment_{id}.vcf"),
        (card("../\N{RIGHT-TO-LEFT OVERRIDE}<b>.vcf"), "__b_.vcf"),
    ],
    ids=lambda value: repr(value)[:80],
)
def test_file_names(admin, part, name):
    upload(admin, make_backup((0, [part])))
    ((part,),) = [message["media_parts"] for message in get_json(admin, f"/api/conversations/{ADA}")]
    assert part["file_name"] == name.format(id=part["id"])


@pytest.mark.parametrize("card_first", [True, False])
def test_a_card_and_a_picture_of_the_same_second(admin, card_first):
    """Without a text, these look the same to the app, as two pictures do. It stores them as one message."""
    messages = [(0, [card()]), (0, [picture()])]
    backup = make_backup(*(messages if card_first else reversed(messages)))
    attachments = [("Cleo.vcf", CARD), (None, PICTURE)]
    expected = [(None, attachments if card_first else attachments[::-1])]
    for new in (1, 0, 0):
        assert upload(admin, backup) == (new, 0)
        assert read(admin) == expected


# ---- The page


def test_the_page_offers_them_as_downloads(page, admin, admin_backup):
    page.add_init_script(PDF_STAND_IN)
    page.goto("/static/index.html")
    page.locator(f"#contact-list li[data-address='{BEN}']").click()
    buttons = page.get_by_role("button", name="Load 1 Attachment(s)")
    expect(buttons).to_have_count(2)
    expect(page.locator("#chat-window")).not_to_contain_text("null")
    page.locator("#export-pdf").dispatch_event("click")
    pdf = str(page.evaluate("pdf"))
    assert "Fish & chips tonight?" in pdf and "null" not in pdf
    buttons.first.click()
    buttons.first.click()

    links = page.locator("#chat-window .message-media-container a")
    expect(links).to_have_text(["Download Cleo.vcf (text/x-vCard)", "Download picnic.vcs (text/x-vCalendar)"])
    address = page.url
    for link, (name, data) in zip(links.all(), IN_THE_BACKUP.items(), strict=True):
        with page.expect_download() as download:
            link.click()
        assert download.value.suggested_filename == name
        assert Path(download.value.path()).read_bytes() == data
    assert page.url == address and len(page.context.pages) == 1


def test_the_page_says_that_only_attachments_were_added(page):
    stats = {"sms": 0, "mms": 0, "calls": 0, "missing_attachments": 2}
    status = {"status": "success", "timestamp": "2024-01-01T12:00:00Z", "error": None, "stats": stats}
    page.route("**/api/sync/status", lambda route: route.fulfill(json=status))
    page.goto("/static/index.html")
    expect(page.locator("#sync-stats")).to_have_text("(0 SMS, 0 MMS, 0 calls, 2 missing attachment(s) added)")

    status["stats"] = stats | {"missing_attachments": 0}
    page.reload()
    expect(page.locator("#sync-stats")).to_have_text("(0 SMS, 0 MMS, 0 calls)")


# ---- Importing again, when an earlier version stored messages without the attachments

SEVERAL = make_backup(
    (0, [card()]),
    (1, [LAYOUT, text("Two"), card("A.vcf", b"A"), card("B.vcf", b"B")]),
    (2, [picture(), calendar_item()]),
    (3, [text("No attachment")]),
    (4, [card("C.vcf", b"C"), a_part("text/x-vcard", "QkVHSU4", name="broken.vcf"), card("D.vcf", b"D")]),
)


def test_importing_again_adds_what_is_missing(live_app, admin):
    assert upload(admin, SEVERAL) == (5, 0)
    complete, count = read(admin), live_app.run(_count_parts())
    assert [len(attachments) for _, attachments in complete] == [1, 2, 2, 0, 2]
    live_app.run(_forget_data())
    assert [len(attachments) for _, attachments in read(admin)] == [0, 0, 1, 0, 0]

    for added in (6, 0):
        assert upload(admin, SEVERAL) == (0, added)
        assert read(admin) == complete
        assert live_app.run(_count_parts()) == count
    # What was broken in one backup can come from another
    repaired = SEVERAL.replace(b'"QkVHSU4"', b'"QkVHSU4="')
    assert upload(admin, repaired) == (0, 1)
    assert read(admin)[4][1] == [("C.vcf", b"C"), ("broken.vcf", b"BEGIN"), ("D.vcf", b"D")]
    assert live_app.run(_count_parts()) == count
    # And a broken one doesn't take anything away
    assert upload(admin, SEVERAL) == (0, 0)
    assert len(read(admin)[4][1]) == 3


def test_a_message_that_never_had_the_part(live_app, admin):
    """An earlier backup can have had only the picture of these two messages of the same second."""
    upload(admin, make_backup((0, [picture()])))
    backup = make_backup((0, [picture()]), (0, [card()]))
    for added in (1, 0):
        assert upload(admin, backup) == (0, added)
        assert read(admin) == [(None, [(None, PICTURE), ("Cleo.vcf", CARD)])]


def test_the_answer_says_what_was_added(live_app, admin):
    backup = make_backup((0, [card()]))
    assert _upload(admin, backup).json()["message"] == "SMS/MMS ingested successfully"
    live_app.run(_forget_data())
    message = "SMS/MMS ingested successfully. 1 missing attachment(s) added to messages that were already here."
    counts = {"sms": 0, "mms": 0, "missing_attachments": 1, "missing_senders": 0}
    assert _upload(admin, backup).json() == {"message": message, **counts}


@pytest.mark.parametrize("notify", [True, False])
def test_a_sync_says_what_was_added(live_app, user, alerts, notify):  # noqa: F811
    _save_settings(user, notify_on_success=notify)
    assert _sync(live_app, user) == ("success", "")
    alerts.clear()
    live_app.run(_forget_data())
    counts = []
    for _ in range(2):
        assert _sync(live_app, user) == ("success", "")
        counts.append(get_json(user, "/api/sync/status")["stats"])
    nothing = {"sms": 0, "mms": 0, "calls": 0, "missing_attachments": 0, "missing_senders": 0}
    assert counts == [nothing | {"missing_attachments": 2}, nothing]
    added = "Successfully synced 0 SMS, 0 MMS, and 0 calls. Added 2 missing attachment(s) to earlier messages."
    assert [words for _, words in alerts] == [added] * notify
    assert read(user, BEN) == [(None, [item]) for item in IN_THE_BACKUP.items()]


def test_each_user_gets_their_own(live_app, admin, regular_user):
    backup = make_backup((0, [card()]))
    assert [upload(client, backup) for client in (admin, regular_user)] == [(1, 0)] * 2
    live_app.run(_forget_data())
    assert upload(regular_user, backup) == (0, 1)
    assert read(regular_user) == [(None, [("Cleo.vcf", CARD)])]
    assert read(admin) == [(None, [])]
    assert upload(admin, backup) == (0, 1)
    assert read(admin) == read(regular_user)


def test_an_import_that_was_cut_short(live_app, admin, monkeypatch):
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 5)
    whole = make_backup(*((second, [card(f"{second}.vcf", bytes([65 + second]))]) for second in range(20)))
    assert upload(admin, whole) == (20, 0)
    complete, count = read(admin), live_app.run(_count_parts())
    live_app.run(_forget_data())

    response = _upload(admin, _cut_off(whole, 13))
    assert response.status_code == 500
    assert "was added (0 SMS and 0 MMS, 10 missing attachment(s)), and won't be stored twice" in response.json()["detail"]
    assert [len(attachments) for _, attachments in read(admin)] == [1] * 10 + [0] * 10
    assert "Nothing new was added this time." in _upload(admin, _cut_off(whole, 13)).json()["detail"]

    for added in (10, 0):
        assert upload(admin, whole) == (0, added)
        assert (read(admin), live_app.run(_count_parts())) == (complete, count)


def test_a_backup_that_is_not_sorted(live_app, admin, monkeypatch):
    """Two messages of the same second are stored as one, but come in different batches."""
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 5)
    others = [(second, [picture(bytes([second]))]) for second in range(1, 9)]
    backup = make_backup((0, [card()]), *others, (0, [card("Dan.vcf", b"Dan")]), (0, [card()]))
    assert upload(admin, backup)[0] == 9
    complete, count = read(admin), live_app.run(_count_parts())
    assert complete[0] == (None, [("Cleo.vcf", CARD), ("Dan.vcf", b"Dan")])
    live_app.run(_forget_data())
    for added in (2, 0):
        assert upload(admin, backup) == (0, added)
        assert (read(admin), live_app.run(_count_parts())) == (complete, count)


def test_overlapping_imports_add_each_attachment_once(live_app, admin, monkeypatch, tmp_path):
    """The other import saves the attachments after this one has seen that they are missing."""
    upload(admin, SEVERAL)
    complete, count = read(admin), live_app.run(_count_parts())
    live_app.run(_forget_data())
    user_id, execute, updates, added = get_json(admin, "/api/user/me")["id"], AsyncSession.execute, itertools.count(), []
    (tmp_path / "backup.xml").write_bytes(SEVERAL)

    async def import_it():
        async def forget(stats):
            pass

        progress = pipeline.Progress(forget)
        with (tmp_path / "backup.xml").open("rb") as file:
            await pipeline.ingest_sms_mms_file(file, user_id, progress)
        added.append(progress.added["missing_attachments"])

    async def execute_after_the_other(session, statement, *args, **kwargs):
        if statement.is_update and statement.table.name == "mms_parts" and next(updates) == 0:
            await import_it()
        return await execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", execute_after_the_other)
    live_app.run(import_it())
    assert added == [6, 6]
    assert (read(admin), live_app.run(_count_parts())) == (complete, count)


def test_backups_without_such_items_are_not_compared(admin):
    """Only messages that have something to fill in cost more than before."""
    others = make_backup(*((second, [LAYOUT, text(f"Text {second}"), picture()]) for second in range(50)))
    with_card = make_backup((0, [LAYOUT, text("Text 0"), picture()]), (99, [picture(bytes(5000)), card()]))
    upload(admin, others)
    upload(admin, with_card)
    statements = []

    def record(connection, cursor, statement, parameters, *_):
        if "mms_parts" in statement:
            statements.append((statement, str(parameters)))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert upload(admin, others) == (0, 0)
        assert statements == []
        assert upload(admin, with_card) == (0, 0)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    ((statement, parameters),) = statements
    assert statement.startswith("SELECT") and "text/x-vCard" in parameters and "image/png" not in parameters
