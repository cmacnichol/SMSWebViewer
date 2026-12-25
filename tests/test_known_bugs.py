"""What should happen, for bugs that have their own tickets.

Each test is expected to fail today. When its bug is fixed it passes, which fails the run until the
marker is removed, so a fix can't be forgotten here.
"""

import pytest

from tests.support import ADA, BEN, CLEO, get_json, import_backup

pytestmark = pytest.mark.usefixtures("admin_backup")


def known_bug(ticket: str):
    return pytest.mark.xfail(raises=AssertionError, strict=True, reason=ticket)


def _addresses(client):
    return {contact["normalized_address"] for contact in get_json(client, "/api/contacts")}


@known_bug("#35: a second user importing the same backup gets nothing")
def test_two_users_can_import_the_same_backup(regular_user):
    messages = import_backup(regular_user, "messages.xml")
    assert (messages["sms"], messages["mms"]) == (11, 6)


@known_bug("#48: numbers that only have calls are missing from the contact list")
def test_a_number_with_only_calls_is_a_contact(admin):
    assert CLEO in _addresses(admin)


@known_bug("#59: named senders lose their name and share one blank address")
def test_named_senders_have_their_own_threads(admin):
    assert {"GOOGLE", "Verizon", "BANK24", "alerts@example.com"} <= _addresses(admin)


@known_bug("#60: the members' numbers of a group are run together into one")
def test_a_group_is_not_one_long_number(admin):
    (message,) = get_json(admin, "/api/search/global", q="bringing snacks")
    assert message["normalized_address"] != "+141555501011415555010214155550103"


@known_bug("#61: contact cards and calendar items are thrown away on import")
def test_a_contact_card_can_be_downloaded(admin):
    conversation = get_json(admin, f"/api/conversations/{BEN}")
    kinds = {part["content_type"].lower() for message in conversation for part in message["media_parts"]}
    assert {"text/x-vcard", "text/x-vcalendar"} <= kinds
