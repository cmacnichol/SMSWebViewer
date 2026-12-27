"""Who sent each message in a group. The backup says so in the addresses of a picture message, with type 137."""

import csv
import io
import re
import xml.etree.ElementTree as ET

import pytest
from playwright.sync_api import expect
from sqlalchemy import event, update

from app.core.database import async_session_maker, engine
from app.models import MMS, MMSPart
from app.services import pipeline
from tests.support import ADA, BEN, CLEO, DANA, ai_client, checked, get_json, import_record
from tests.test_csv_export import LONGEST
from tests.test_contact_cards import card, picture, text
from tests.test_drive_connection import _save_settings, _sync, alerts, user  # noqa: F401, some are fixtures
from tests.test_large_imports import _cut_off, _upload
from tests.test_pdf_export import PDF_STAND_IN

NOON = 1710504000000
ME = "+14155550100"
FINN = "+14155550103"  # in the group, but not in the phone's contacts
MEMBERS = [ADA, BEN, FINN]
GROUP = "~".join(MEMBERS)
NAMES = "Ada Example, Ben Sample, (Unknown)"
UNKNOWN = "Unknown sender"
SENDER, TO, CC, BCC = "137", "151", "130", "129"


def message(body="Hello", *senders, second=0, members=MEMBERS, names=NAMES, parts=None, others=(), **attributes):
    """A picture message as the backup app writes it. A sender of None is an entry without an address."""
    attributes = {
        "address": "~".join(members), "contact_name": names, "date": str(NOON + second * 1000), "msg_box": "1",
        "readable_date": "noon",
    } | attributes  # fmt: skip
    mms = ET.Element("mms", attributes)
    group = ET.SubElement(mms, "parts")
    for number, part in enumerate([text(body)] if parts is None else parts):
        ET.SubElement(group, "part", {"seq": str(number)} | part)
    addresses = ET.SubElement(mms, "addrs")
    for address, kind in [(ME, TO), *((sender, SENDER) for sender in senders), *others]:
        ET.SubElement(addresses, "addr", {"type": kind, "charset": "106"} | ({"address": address} if address else {}))
    return mms


def make_backup(*messages):
    backup = ET.Element("smses")
    backup.extend(messages)
    return ET.tostring(backup)


def upload(client, *messages):
    """Returns how many messages were new, and how many others got a sender."""
    answer = checked(_upload(client, make_backup(*messages))).json()
    return answer["mms"], answer["missing_senders"]


def conversation(client, address=GROUP):
    return get_json(client, f"/api/conversations/{address}")


def senders(client, address=GROUP):
    """The address of the sender of each message, in order. None if it isn't known."""
    return [found["sender"] and found["sender"]["address"] for found in conversation(client, address)]


async def _forget_senders():
    """Leave the messages as earlier versions stored them, once the database has been upgraded."""
    async with async_session_maker() as session:
        await session.execute(update(MMS).values(sender=None))
        await session.commit()


# ---- What is imported


@pytest.mark.usefixtures("admin_backup")
def test_received_messages_in_a_group_have_a_sender(admin):
    received, sent = conversation(admin)
    assert received["sender"] == {"address": BEN, "name": "Ben Sample"}
    assert sent["sender"] is None
    for address in (ADA, BEN):
        assert set(senders(admin, address)) == {None}  # these conversations are with one person


@pytest.mark.parametrize(
    ("in_the_backup", "sender"),
    [
        ([BEN], BEN),
        (["(415) 555-0102"], BEN),
        ([f" {BEN}/TYPE=PLMN "], BEN),
        (["alerts@example.com"], "alerts@example.com"),
        (["GOOGLE"], "GOOGLE"),
        (["262966"], "262966"),
        ([DANA], DANA),  # not a member
        ([ME], ME),  # a message that came from another phone with the same number
        # The same person, more than once
        ([BEN, BEN], BEN),
        ([BEN, "415-555-0102"], BEN),
        # An entry without an address says nothing about the other one
        ([BEN, None], BEN),
        (["null", BEN], BEN),
        # Nobody can tell
        ([], None),
        ([None], None),
        ([""], None),
        (["  "], None),
        (["null"], None),
        (["insert-address-token"], None),
        (["Insert-Address-Token"], None),
        (["insert-address-token/TYPE=PLMN"], None),
        (["---"], None),
        (["+"], None),
        ([BEN, ADA], None),
        ([BEN, ADA, BEN], None),
        ([f"{ADA}~{BEN}"], None),
    ],
    ids=str,
)
def test_what_counts_as_the_sender(admin, in_the_backup, sender):
    others = [(ADA, TO), (FINN, CC), (CLEO, BCC), (ADA, "1370"), (ADA, "null"), (ADA, "")]
    assert upload(admin, message("Hello", *in_the_backup, others=others)) == (1, 0)
    assert senders(admin) == [sender]


def test_messages_without_a_list_of_addresses(admin):
    without = message()
    without.remove(without.find("addrs"))
    assert upload(admin, without) == (1, 0)
    assert senders(admin) == [None]


@pytest.mark.parametrize("box", ["2", "3", "4", "5", "0"])
def test_only_received_messages_have_a_sender(admin, box):
    upload(admin, message("Hello", BEN, msg_box=box))
    assert senders(admin) == [None]


def test_texts_in_a_group(admin):
    """They have no list of addresses, so nobody can tell who sent them. The picture message has the same id as one."""
    upload(admin, message("A picture message", BEN))
    for kind, body in ("1", "Received"), ("2", "Sent"):
        import_record(admin, "sms", address=GROUP, date=str(NOON + 1), type=kind, body=body)
    assert senders(admin) == [BEN, None, None]
    assert {found["source"]: found["sender"] for found in get_json(admin, "/api/search/global", q="e")} == {
        "mms": {"address": BEN, "name": "Ben Sample"}, "sms": None,
    }  # fmt: skip
    assert [row[5:] for row in _export_csv(admin)[1:]] == [
        ["A picture message", "Ben Sample"], ["Received", UNKNOWN], ["Sent", ""],
    ]  # fmt: skip


def test_a_sender_has_the_same_name_as_in_the_list_of_members(admin):
    """Also if that comes from somewhere else than this message."""
    upload(admin, *(message(f"From {sender}", sender, second=n, names="") for n, sender in enumerate(MEMBERS)))
    import_record(admin, "sms", address="(415) 555-0101", date=str(NOON), type="1", body="Hi", contact_name="Ada Example")
    import_record(admin, "call", number=BEN, date=str(NOON), type="1", duration="5", contact_name="Ben Callonly")
    upload(admin, message("Later", second=9, names="Another Ada, Another Ben, Finn"))

    (group,) = [contact for contact in get_json(admin, "/api/contacts") if contact["is_group"]]
    members = {member["address"]: member for member in group["members"]}
    assert {member["name"] for member in members.values()} == {"Ada Example", "Ben Callonly", "Finn"}
    assert [found["sender"] for found in conversation(admin)] == [*(members[address] for address in MEMBERS), None]


def test_a_sender_who_is_not_a_member(admin, regular_user):
    """Their name comes from their own conversation or calls, if they have one there."""
    messages = [message(f"From {n}", sender, second=n) for n, sender in enumerate([CLEO, DANA, "GOOGLE"])]
    for client in admin, regular_user:
        upload(client, *messages)
    import_record(admin, "sms", address=DANA, date=str(NOON), type="1", body="Hi", contact_name="Dana Doe")
    import_record(admin, "call", number=CLEO, date=str(NOON), type="1", duration="5", contact_name="Cleo Callonly")
    found = [{"address": CLEO, "name": "Cleo Callonly"}, {"address": DANA, "name": "Dana Doe"}]
    assert [message["sender"] for message in conversation(admin)] == [*found, {"address": "GOOGLE", "name": None}]
    # Nobody sees a name that only someone else has
    assert [message["sender"]["name"] for message in conversation(regular_user)] == [None] * 3
    for result in get_json(admin, "/api/search/global", q="From"):
        assert result["sender"] in [message["sender"] for message in conversation(admin)]
    assert len(get_json(admin, f"/api/conversations/{GROUP}", search="From 1")) == 1


@pytest.mark.parametrize("parts", [None, [picture()]], ids=["text", "picture"])
@pytest.mark.parametrize(("others", "expected"), [((BEN,), BEN), ((ADA,), None), ((), None)], ids=["same", "other", "unknown"])
def test_messages_that_are_stored_as_one(admin, parts, others, expected):
    """The app can't tell them apart if they have the same text and arrive in the same second."""
    messages = [message("Yes", BEN, parts=parts), message("Yes", *others, parts=parts)]
    for new in (1, 0):
        assert upload(admin, *messages) == (new, 0)
        assert senders(admin) == [expected]


@pytest.mark.parametrize("stored", ["never", "without senders", "with a sender"])
@pytest.mark.parametrize(
    ("first", "others", "expected"),
    [(BEN, [BEN], BEN), (BEN, [ADA], None), (BEN, [None], None), (None, [ADA], None), (BEN, [ADA, BEN], None)],
    ids=["same", "other", "then unknown", "unknown first", "first one again"],
)
def test_messages_that_are_stored_as_one_from_different_batches(
    live_app, admin, monkeypatch, first, others, expected, stored
):
    """A backup that isn't sorted by date can have them far apart. The result is the same as if they were together."""
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 5)
    messages = [message("Yes", first)]
    for number, sender in enumerate(others):
        messages += [message(f"Later {number}", BEN, second=10 * number + n + 1) for n in range(6)]
        messages.append(message("Yes", sender))
    count = 1 + 6 * len(others)
    if stored != "never":
        upload(admin, message("Yes", BEN))  # as if an earlier import had been cut short
    if stored == "without senders":
        live_app.run(_forget_senders())

    named = stored == "without senders" and expected is not None
    assert upload(admin, *messages) == (count if stored == "never" else count - 1, int(named))
    assert senders(admin) == [expected] + [BEN] * (count - 1)
    assert upload(admin, *messages) == (0, 0)
    assert senders(admin) == [expected] + [BEN] * (count - 1)


def test_messages_without_a_text_from_different_seconds(admin):
    upload(admin, *(message(None, sender, second=n, parts=[picture()]) for n, sender in enumerate([BEN, ADA])))
    assert senders(admin) == [BEN, ADA]


# ---- Importing again, when an earlier version stored messages without their sender

SEVERAL = [
    message("One", BEN),
    message("Two", "(415) 555-0101", second=1),
    message("Nobody knows", "insert-address-token", second=2),
    message("From someone else", DANA, second=3),
    message("Mine", "insert-address-token", second=4, msg_box="2"),
    message(None, FINN, second=5, parts=[picture(), card()]),
]
OF_SEVERAL = [BEN, ADA, None, DANA, None, FINN]


def test_importing_again_fills_in_the_senders(live_app, admin):
    assert upload(admin, *SEVERAL) == (6, 0)
    complete = conversation(admin)
    assert senders(admin) == OF_SEVERAL
    live_app.run(_forget_senders())
    assert senders(admin) == [None] * 6

    for added in (4, 0, 0):
        assert upload(admin, *SEVERAL) == (0, added)
        assert conversation(admin) == complete  # the same messages with the same ids and attachments


def test_a_sender_that_is_stored_stays(live_app, admin):
    upload(admin, message("One", BEN), message("Two", ADA, second=1))
    assert upload(admin, message("One", ADA), message("Two", second=1)) == (0, 0)
    assert senders(admin) == [BEN, ADA]


def test_a_backup_that_does_not_know_the_sender_changes_nothing(live_app, admin):
    upload(admin, message("One", BEN))
    live_app.run(_forget_senders())
    assert upload(admin, message("One", BEN, ADA)) == upload(admin, message("One")) == (0, 0)
    assert senders(admin) == [None]
    # A later one may know it
    assert upload(admin, message("One", BEN)) == (0, 1)
    assert senders(admin) == [BEN]


def test_only_ones_own_messages_are_filled_in(live_app, admin, regular_user):
    for client in admin, regular_user:
        upload(client, message("One", BEN))
    live_app.run(_forget_senders())
    assert upload(regular_user, message("One", BEN)) == (0, 1)
    assert (senders(regular_user), senders(admin)) == ([BEN], [None])
    assert upload(admin, message("One", BEN)) == (0, 1)
    assert senders(admin) == [BEN]


def test_filling_in_goes_on_after_an_import_that_was_cut_short(live_app, admin, monkeypatch):
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 5)
    whole = [message(f"Number {n}", BEN if n % 2 else ADA, second=n) for n in range(20)]
    upload(admin, *whole)
    complete = conversation(admin)
    live_app.run(_forget_senders())

    response = _upload(admin, _cut_off(make_backup(*whole), 13))
    assert response.status_code == 500
    assert "was added (0 SMS and 0 MMS, 10 missing sender(s)), and won't be stored twice" in response.json()["detail"]
    assert senders(admin) == [ADA, BEN] * 5 + [None] * 10

    for added in (10, 0):
        assert upload(admin, *whole) == (0, added)
        assert conversation(admin) == complete


def test_a_backup_that_is_not_sorted(live_app, admin, monkeypatch):
    """The same message can come again in a later batch."""
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 5)
    others = [message(f"Number {n}", second=n) for n in range(1, 9)]
    backup = [message("Twice", BEN), *others, message("Twice", BEN)]
    assert upload(admin, *backup) == (9, 0)
    live_app.run(_forget_senders())
    for added in (1, 0):
        assert upload(admin, *backup) == (0, added)
        assert senders(admin) == [BEN] + [None] * 8


async def _forget_details():
    await _forget_senders()
    async with async_session_maker() as session:
        await session.execute(update(MMSPart).where(MMSPart.content_type.like("text/x-%")).values(data=None))
        await session.commit()


def test_the_answer_says_what_was_filled_in(live_app, admin):
    first = _upload(admin, make_backup(*SEVERAL)).json()
    assert first == {
        "message": "SMS/MMS ingested successfully", "sms": 0, "mms": 6, "missing_attachments": 0, "missing_senders": 0,
    }  # fmt: skip
    added = "added to messages that were already here."
    for forget, attachments, what in [
        (_forget_senders, 0, "4 missing sender(s)"),
        (_forget_details, 1, "1 missing attachment(s) and 4 missing sender(s)"),
    ]:
        live_app.run(forget())
        assert _upload(admin, make_backup(*SEVERAL)).json() == {
            "message": f"SMS/MMS ingested successfully. {what} {added}",
            "sms": 0, "mms": 0, "missing_attachments": attachments, "missing_senders": 4,
        }  # fmt: skip


def test_a_sync_says_what_was_filled_in(live_app, user, alerts):  # noqa: F811
    _save_settings(user, notify_on_success=True)
    assert _sync(live_app, user) == ("success", "")
    complete = conversation(user)
    alerts.clear()
    live_app.run(_forget_senders())
    counts = []
    for _ in range(2):
        assert _sync(live_app, user) == ("success", "")
        counts.append(get_json(user, "/api/sync/status")["stats"])
    nothing = {"sms": 0, "mms": 0, "calls": 0, "missing_attachments": 0, "missing_senders": 0}
    assert counts == [nothing | {"missing_senders": 1}, nothing]
    added = "Successfully synced 0 SMS, 0 MMS, and 0 calls. Added 1 missing sender(s) to earlier messages."
    assert [words for _, words in alerts] == [added]
    assert conversation(user) == complete


def test_only_messages_with_a_sender_are_compared(admin):
    """Other backups are imported as fast as before."""
    alone = [message(f"Text {n}", ADA, second=n, members=[ADA], names="Ada") for n in range(50)]
    in_groups = [message(f"Text {n}", BEN, second=100 + n) for n in range(3)]
    upload(admin, *alone, *in_groups)
    changes = []

    def record(connection, cursor, statement, parameters, *_):
        if "mms" in statement and not statement.startswith("SELECT mms.hash \n"):
            changes.append((statement, str(parameters)))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert upload(admin, *alone) == (0, 0)
        assert changes == []
        assert upload(admin, *alone, *in_groups) == (0, 0)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    ((statement, parameters),) = changes
    assert statement.startswith("SELECT") and len(re.findall(r"\b[0-9a-f]{64}\b", parameters)) == 3


# ---- Exports


def _export_csv(client, address=GROUP):
    exported = checked(client.get(f"/api/export/csv/{address}"))
    return list(csv.reader(io.StringIO(exported.text, newline=""), delimiter="\t"))


def test_the_csv_export_has_a_column_for_the_sender(admin):
    long = "x" * LONGEST
    upload(
        admin,
        message("From Ben", BEN),
        message("From Finn", FINN, second=1),
        message("From whom?", second=2),
        message("Mine", BEN, second=3, msg_box="2"),
        message(f"{long}and more", ADA, second=4),
        message("From the outside", "=SUM(1)", second=5),
    )
    header, *rows = _export_csv(admin)
    # Scripts can rely on the place of the other columns
    assert header == ["Name", "Phone", "Date", "Type", "Source", "Message", "Sender"]
    assert [row[3:] for row in rows] == [
        ["Received", "MMS", "From Ben", "Ben Sample"],
        ["Received", "MMS", "From Finn", f"'{FINN}"],
        ["Received", "MMS", "From whom?", "Unknown sender"],
        ["Sent", "MMS", "Mine", ""],
        ["Received", "MMS", long, "Ada Example", "and more"],
        ["Received", "MMS", "From the outside", "'=SUM(1)"],
    ]


@pytest.mark.usefixtures("admin_backup")
def test_ordinary_exports_do_not_change(admin):
    header, *rows = _export_csv(admin, ADA)
    assert header == ["Name", "Phone", "Date", "Type", "Source", "Message"]
    assert {len(row) for row in rows} == {6}
    for exported in get_json(admin, f"/api/export/json/{ADA}"):
        assert set(exported) == {"name", "phone", "date", "timestamp", "type", "source", "body"}


@pytest.mark.usefixtures("admin_backup")
def test_the_json_export_has_the_sender(admin):
    upload(admin, message("From whom?"), message("From Dana", DANA, second=1))
    exported = {found["body"]: found["sender"] for found in get_json(admin, f"/api/export/json/{GROUP}")}
    assert exported == {
        "Who is bringing snacks?": {"address": BEN, "name": "Ben Sample"},
        "I will bring the snacks": None,
        "From whom?": None,
        "From Dana": {"address": DANA, "name": None},
    }


# ---- AI tools


def test_ai_tools_say_who_sent_a_message(live_app, admin):
    upload(
        admin,
        message("Snacks from Ben", BEN),
        message("Snacks from Finn", FINN, second=1),
        message("Snacks from whom?", second=2),
        message("My snacks", second=3, msg_box="2"),
        message("Snacks from Dana", DANA, second=4),
        message("Just us", ADA, second=5, members=[ADA], names="Ada Example"),
    )
    import_record(admin, "sms", address=DANA, date=str(NOON), type="1", body="Hi", contact_name="Dana Doe")
    ai = ai_client(live_app, admin)
    expected = {
        "Snacks from Ben": {"address": BEN, "name": "Ben Sample"},
        "Snacks from Finn": {"address": FINN, "name": None},
        "Snacks from whom?": None,
        "Snacks from Dana": {"address": DANA, "name": "Dana Doe"},
    }
    days = {"start_date_iso": "2024-03-01T00:00:00Z", "end_date_iso": "2024-04-01T00:00:00Z"}
    for tool, more in ("get_conversation_context", {}), ("get_messages_by_date_range", days):
        _, *messages = ai.records(tool, normalized_number=GROUP, **more)
        assert {found["body"]: found["sender"] for found in messages if "sender" in found} == expected
        assert [found["body"] for found in messages if "sender" not in found] == ["My snacks"]
        (alone,) = ai.records(tool, normalized_number=ADA, **more)
        assert "sender" not in alone
    found = ai.records("search_messages", query="s")
    assert {message["body"]: message["sender"] for message in found if "sender" in message} == expected
    assert {message["body"] for message in found if "sender" not in message} == {"My snacks", "Just us"}

    _, *lines = ai.text("get_conversation_text", normalized_number=GROUP, days=365 * 100).split("\n")
    assert [line.partition("] ")[2] for line in lines] == [
        "Ben Sample: Snacks from Ben",
        f"{FINN}: Snacks from Finn",
        "Unknown sender: Snacks from whom?",
        "Me: My snacks",
        "Dana Doe: Snacks from Dana",
    ]


def test_a_global_token_reads_the_senders_of_all_users(live_app, admin, regular_user):
    upload(admin, message("From Ben", BEN))
    upload(regular_user, message("From Ada", ADA))
    ai = ai_client(live_app, admin, is_global=True)
    _, *messages = ai.records("get_conversation_context", normalized_number=GROUP)
    assert {found["body"]: found["sender"]["address"] for found in messages} == {"From Ben": BEN, "From Ada": ADA}


# ---- On the page


def _open_group(page):
    page.goto("/static/index.html")
    page.locator("#contact-list .group-names").click()
    expect(page.locator(".message-row").first).to_be_visible()


TEXT = ".message-bubble > div:not(.message-sender)"


def _rows(page):
    """Each message with the sender that can be seen above it, if any, and whether it is drawn as one with the last."""
    return [
        (
            row.locator(TEXT).first.inner_text(),
            "".join(row.locator(".message-sender:not(.visually-hidden)").all_inner_texts()) or None,
            "clustered" in row.get_attribute("class"),
        )
        for row in page.locator(".message-row").all()
    ]


def test_the_page_shows_who_sent_each_message(complete_page, admin):
    upload(
        admin,
        message("One", BEN),
        message("Two", BEN, second=1),
        message("Three", BEN, second=2),
        message("Four", ADA, second=3),
        message("Five", FINN, second=4),
        message("Six", second=5),
        message("Seven", second=6),
        message("Eight", FINN, second=7),
        message("Nine", second=8, msg_box="2"),
        message("Ten", second=9, msg_box="2"),
        message("Eleven", FINN, second=10),
        message("Twelve", FINN, second=200),
        message("Thirteen", DANA, second=201),
    )
    _open_group(complete_page)
    assert _rows(complete_page) == [
        ("One", "Ben Sample", False),
        ("Two", None, True),
        ("Three", None, True),
        ("Four", "Ada Example", False),
        ("Five", FINN, False),
        ("Six", UNKNOWN, False),
        ("Seven", UNKNOWN, False),  # it may be someone else
        ("Eight", FINN, False),
        ("Nine", None, False),
        ("Ten", None, True),
        ("Eleven", FINN, False),
        ("Twelve", FINN, False),
        ("Thirteen", DANA, False),
    ]
    # A screen reader says it for every message
    expect(complete_page.locator(".message-row.incoming .message-sender")).to_have_text(
        ["Ben Sample"] * 3 + ["Ada Example", FINN, UNKNOWN, UNKNOWN, FINN, FINN, FINN, DANA]
    )


def test_a_name_comes_again_after_a_date_label(complete_page, admin):
    midnight = complete_page.evaluate("new Date(2024, 2, 15).getTime()")  # where the browser is
    upload(admin, *(message(f"Text {n}", BEN, date=str(midnight + n * 1000)) for n in range(-2, 2)))
    _open_group(complete_page)
    expect(complete_page.locator(".date-divider")).to_have_count(2)
    assert _rows(complete_page) == [
        ("Text -2", "Ben Sample", False),
        ("Text -1", None, True),
        ("Text 0", "Ben Sample", False),
        ("Text 1", None, True),
    ]


def test_other_conversations_look_the_same(complete_page, admin):
    alone = {"members": [ADA], "names": "Ada Example"}
    upload(admin, message("One", ADA, **alone), message("Two", second=1, **alone))
    complete_page.goto("/static/index.html")
    complete_page.locator("#contact-list .contact-name").click()
    expect(complete_page.locator(".message-row")).to_have_count(2)
    assert _rows(complete_page) == [("One", None, False), ("Two", None, True)]
    expect(complete_page.locator(".message-sender")).to_have_count(0)


def test_a_name_from_a_backup_is_plain_text(page, admin):
    name = "<img src=x onerror=alert(1)> & Co"
    upload(admin, message("Hello", ADA, names=f"{name}, Ben Sample, Finn"))
    _open_group(page)
    expect(page.locator(".message-sender")).to_have_text(name)
    page.locator("#global-search").fill("Hello")
    page.locator("#global-search").press("Enter")
    expect(page.locator(".card")).to_contain_text(f"Received from {name}")


def test_searching_in_a_group(complete_page, admin):
    """The name of a sender finds what they sent."""
    page = complete_page
    upload(
        admin,
        message("Snacks?", BEN),
        message("Who else? Ben?", ADA, second=1),
        message("Me", BEN, second=2),
        message("And me", BEN, second=3),
        message("From whom?", second=4),
        message("Sent to Ben", second=5, msg_box="2"),
    )
    _open_group(page)
    page.locator("#toggle-search").click()
    page.locator("#conversation-search").fill("ben")
    expect(page.locator(".message-row")).to_have_count(5)
    assert _rows(page) == [
        ("Snacks?", "Ben Sample", False),
        ("Who else? Ben?", "Ada Example", False),
        ("Me", "Ben Sample", False),
        ("And me", None, True),
        ("Sent to Ben", None, False),
    ]
    expect(page.locator(".message-sender:not(.visually-hidden) mark")).to_have_text(["Ben", "Ben"])
    page.locator("#conversation-search").fill("and me")
    expect(page.locator(".message-row")).to_have_count(1)
    assert _rows(page) == [("And me", "Ben Sample", False)]
    page.locator("#conversation-search").fill("unknown")
    expect(page.locator("#chat-window")).to_have_text(re.compile("No messages found"))


def test_global_search_shows_the_sender(page, admin):
    upload(
        admin,
        message("Hello from Ben", BEN),
        message("Hello from whom?", second=-1),
        message("Hello from me", second=-2, msg_box="2"),
        message("Hello from Ada", ADA, second=-3, members=[ADA], names="Ada Example"),
    )
    page.goto("/static/index.html")
    page.locator("#global-search").fill("Hello from")
    page.locator("#global-search").press("Enter")
    expect(page.locator(".card-body > .small")).to_have_text(
        ["Received from Ben Sample", "Received from an unknown sender", "Sent", "Received"]
    )


def test_the_open_group_shows_senders_that_an_import_adds(complete_page, live_app, admin):
    """What someone is reading stays where it is, although the names take up space."""
    page = complete_page
    people = [ADA, BEN, FINN, FINN, None]
    messages = [message(f"Text {n:02}", *filter(None, [people[n % 5]]), second=n) for n in range(40)]
    upload(admin, *messages)
    live_app.run(_forget_senders())
    _open_group(page)
    expect(page.locator(".message-sender")).to_have_text([UNKNOWN] * 40)
    page.wait_for_function("document.getAnimations().every(animation => animation.playState === 'finished')")
    # From the top of the list to a message in the middle, which the date label covers in part
    distance = """() => {
        const row = [...document.querySelectorAll(".message-row")].find(row => row.innerText.includes("Text 20"));
        return row.getBoundingClientRect().top - row.parentElement.getBoundingClientRect().top;
    }"""
    page.locator("#chat-window").evaluate("(list, distance) => { list.scrollTop += distance - 10; }", page.evaluate(distance))
    assert page.evaluate(distance) == pytest.approx(10, abs=1)

    assert upload(admin, *messages) == (0, 32)
    page.evaluate("refreshPage()")
    names = {ADA: "Ada Example", BEN: "Ben Sample", FINN: FINN, None: UNKNOWN}
    expect(page.locator(".message-sender")).to_have_text([names[person] for person in people] * 8)
    assert _rows(page)[2:4] == [("Text 02", FINN, False), ("Text 03", None, True)]
    assert page.evaluate(distance) == pytest.approx(10, abs=1)


def test_a_name_that_an_import_changes(page, admin):
    upload(admin, message("Hello", FINN))
    _open_group(page)
    expect(page.locator(".message-sender")).to_have_text(FINN)
    import_record(admin, "sms", address=FINN, date=str(NOON), type="1", body="Hi", contact_name="Finn Found")
    page.evaluate("refreshPage()")
    expect(page.locator(".message-sender")).to_have_text("Finn Found")


def test_the_pdf_names_the_senders(page, admin):
    long_name = "Maximilian " * 20
    upload(
        admin,
        message("One", BEN),
        message("Two", second=1),
        message("Three", second=2, msg_box="2"),
        message("Four", ADA, second=3, names=f"{long_name}, Ben Sample, Finn Жук"),
        message("Five", FINN, second=4),
        message("Six", second=5, msg_box="3"),
    )
    page.add_init_script(PDF_STAND_IN)
    _open_group(page)
    page.locator("#export-pdf").dispatch_event("click")
    lines = [line for of_page in page.evaluate("pdf") for line, _ in of_page]
    text = "\n".join(lines)
    assert "\n1. Received from Ben Sample (noon)\nOne\n" in text
    assert "\n2. Received from an unknown sender (noon)\nTwo\n3. Sent (noon)\nThree\n" in text
    assert f"4. Received from {long_name.strip()} (noon)" in "".join(lines)  # on several lines
    assert "\n5. Received from Finn [?] (noon)\nFive\n6. Draft (noon)\nSix" in text


def test_the_page_says_that_only_senders_were_added(page):
    stats = {"sms": 0, "mms": 0, "calls": 0, "missing_attachments": 0, "missing_senders": 3}
    status = {"status": "success", "timestamp": "2024-01-01T12:00:00Z", "error": None, "stats": stats}
    page.route("**/api/sync/status", lambda route: route.fulfill(json=status))
    page.goto("/static/index.html")
    expect(page.locator("#sync-stats")).to_have_text("(0 SMS, 0 MMS, 0 calls, 3 missing sender(s) added)")
