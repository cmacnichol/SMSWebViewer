"""Importing a backup, then reading its contacts, conversations and calls."""

import base64
import xml.etree.ElementTree as ET

import pytest

from tests.support import ADA, BACKUPS, BEN, CLEO, get_json, import_backup

pytestmark = pytest.mark.usefixtures("admin_backup")


def _contacts(client, **params):
    return {contact["normalized_address"]: contact for contact in get_json(client, "/api/contacts", **params)}


def test_importing_reports_everything_in_the_backup(admin, admin_backup):
    messages, calls = admin_backup
    assert (messages["sms"], messages["mms"]) == (11, 6)
    assert calls["calls"] == 9

    stats = get_json(admin, "/api/stats")
    assert (stats["total_sms"], stats["total_mms"], stats["total_calls"]) == (11, 6, 9)


def test_importing_the_same_files_again_adds_nothing(admin):
    def everything_readable():
        return [
            get_json(admin, path)
            for path in ("/api/stats", "/api/contacts", f"/api/conversations/{ADA}", f"/api/calls/{BEN}")
        ]

    before = everything_readable()
    messages = import_backup(admin, "messages.xml")
    calls = import_backup(admin, "calls.xml")

    assert (messages["sms"], messages["mms"], calls["calls"]) == (0, 0, 0)
    assert everything_readable() == before


def test_contacts_show_name_message_count_and_latest_activity(admin):
    contacts = _contacts(admin)

    ada = contacts[ADA]  # her number is written two ways in the backup
    assert (ada["display_name"], ada["message_count"]) == ("Ada Example", 6)
    assert ada["last_message_date"] == 1710763260000
    latest = [contact["last_message_date"] or contact["last_call_date"] for contact in contacts.values()]
    assert latest == sorted(latest, reverse=True)


def test_contacts_can_be_searched_and_filtered(admin):
    assert ADA in _contacts(admin, search="ada ex")
    assert BEN not in _contacts(admin, search="ada ex")
    assert BEN in _contacts(admin, search="5550102")

    named, unknown = _contacts(admin, filter="named"), _contacts(admin, filter="unknown")
    assert ADA in named and ADA not in unknown
    assert "+14155550103" in unknown and "+14155550103" not in named


def test_a_conversation_is_in_order_with_drafts_and_failed_texts(admin):
    conversation = get_json(admin, f"/api/conversations/{ADA}")

    assert [(message["source"], message["type"], message["body"]) for message in conversation] == [
        ("sms", 1, "Are we still on for lunch?"),
        ("sms", 2, "Yes, see you at noon 🌮"),
        ("sms", 3, "Should I bring the"),  # draft
        ("sms", 5, "Running ten minutes late"),  # failed
        ("mms", 1, "Look at this view"),
        ("mms", 2, None),  # a picture with no text
    ]


def test_a_conversation_can_be_searched(admin):
    found = get_json(admin, f"/api/conversations/{ADA}", search="LUNCH")
    assert [message["body"] for message in found] == ["Are we still on for lunch?"]


def test_an_image_can_be_opened(admin):
    original = ET.parse(BACKUPS / "messages.xml").find(".//part[@name='view.png']").get("data")
    (message,) = get_json(admin, f"/api/conversations/{ADA}", search="view")
    (image,) = message["media_parts"]

    response = admin.get(f"/api/mms/{message['id']}/media/{image['id']}")

    assert response.headers["content-type"] == "image/png"
    assert response.content == base64.b64decode(original)


@pytest.mark.parametrize("text", ["Fish & chips", "bringing snacks", "G-000000"], ids=["sms", "group", "named sender"])
def test_global_search_finds_messages(admin, text):
    (found,) = get_json(admin, "/api/search/global", q=text)
    assert text in found["body"]


def test_every_call_type_is_kept(admin):
    calls = get_json(admin, f"/api/calls/{BEN}")
    assert [(call["type"], call["duration"]) for call in calls] == [
        (1, 125),  # incoming
        (2, 60),  # outgoing
        (3, 0),  # missed
        (4, 30),  # voicemail
        (5, 0),  # rejected
        (6, 0),  # blocked
        (7, 0),  # answered elsewhere
    ]


def test_calls_are_kept_for_a_number_with_no_texts(admin):
    assert [call["duration"] for call in get_json(admin, f"/api/calls/{CLEO}")] == [45, 15]
