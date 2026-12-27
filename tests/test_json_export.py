"""Exporting a conversation as JSON, which other programs read."""

from datetime import datetime, timezone

import pytest

from tests.support import ADA, get_json, import_record


def _import_message(client, date, body="Hello"):
    text = {"readable_date": "Mar 15, 2024 12:00:00 PM", "contact_name": "Ada Example"}
    import_record(client, "sms", address=ADA, date=str(date), type="1", body=body, **text)


@pytest.mark.usefixtures("admin_backup")
def test_each_message_has_an_exact_time(admin):
    exported = get_json(admin, f"/api/export/json/{ADA}")
    times = [message.pop("timestamp") for message in exported]
    assert times == [
        "2024-03-15T12:00:00.000Z",
        "2024-03-15T12:01:00.000Z",
        "2024-03-15T12:02:00.000Z",
        "2024-03-15T12:03:00.000Z",
        "2024-03-18T12:00:00.000Z",
        "2024-03-18T12:01:00.000Z",
    ]
    common = {"name": "Ada Example", "phone": ADA}
    received = {"date": "Mar 15, 2024 12:00:00 PM", "type": 1, "source": "sms", "body": "Are we still on for lunch?"}
    picture = {"date": "Mar 18, 2024 12:01:00 PM", "type": 2, "source": "mms", "body": None}
    assert (exported[0], exported[-1]) == (common | received, common | picture)


@pytest.mark.parametrize("date", [1710504000001, 1710504000999, 1, -1, 951782400123])
def test_no_millisecond_is_lost(admin, date):
    _import_message(admin, date)
    [message] = get_json(admin, f"/api/export/json/{ADA}")
    time = datetime.fromisoformat(message["timestamp"])
    assert time.tzinfo == timezone.utc
    assert round(time.timestamp() * 1000) == date
    assert message["timestamp"].endswith(f"{date % 1000:03}Z")


@pytest.mark.parametrize("date", [10**18, -(10**18)])
def test_a_date_that_cannot_be_real(admin, date):
    """It doesn't keep the rest of the conversation from being exported."""
    _import_message(admin, date, body="When was this?")
    _import_message(admin, 1710504000000)
    messages = get_json(admin, f"/api/export/json/{ADA}")
    assert {message["body"]: message["timestamp"] for message in messages} == {
        "When was this?": None,
        "Hello": "2024-03-15T12:00:00.000Z",
    }
