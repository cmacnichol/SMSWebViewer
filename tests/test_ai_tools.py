"""The AI (MCP) tools, called over the network with an API token."""

import base64
import time

import pytest

from tests.support import ADA, BACKUPS, BEN, DANA, ai_client, get_json

pytestmark = pytest.mark.usefixtures("admin_backup", "regular_user_backup")

ALL_DAYS = 365 * 100


@pytest.fixture
def ai(live_app, admin):
    """An AI assistant with the admin's own token, which is limited to the admin's messages."""
    return ai_client(live_app, admin)


@pytest.fixture
def regular_users_ai(live_app, regular_user):
    return ai_client(live_app, regular_user)


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer mcp_made_up"}], ids=["no token", "wrong token"])
def test_a_valid_token_is_required(anonymous, headers):
    assert anonymous.get("/mcp/sse/", headers=headers).status_code == 401
    assert anonymous.post("/mcp/messages/", headers=headers).status_code == 401


def test_a_revoked_token_stops_working(live_app, admin, anonymous):
    token = admin.post("/api/user/tokens", json={}).json()["token"]
    assert admin.delete("/api/user/tokens/all").status_code == 200
    assert anonymous.get("/mcp/sse/", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_all_tools_are_offered(ai):
    assert ai.tool_names() >= {
        "query_contacts",
        "search_messages",
        "get_conversation_context",
        "get_media_attachment",
        "get_call_stats",
        "get_recent_active_contacts",
        "get_messages_by_date_range",
        "get_database_stats",
        "get_conversation_text",
        "get_communication_frequency",
        "trigger_background_sync",
    }


def test_finding_contacts(ai):
    (ada,) = ai.records("query_contacts", search="Ada")
    assert (ada["normalized_address"], ada["contact_name"]) == (ADA, "Ada Example")
    assert ADA in {contact["normalized_address"] for contact in ai.records("get_recent_active_contacts", limit=50)}


def test_searching_messages(ai):
    (sms,) = ai.records("search_messages", query="lunch")
    assert (sms["address"], sms["direction"]) == (ADA, "received")
    (mms,) = ai.records("search_messages", query="this view")
    assert (mms["type"], mms["address"]) == ("mms", ADA)


def test_reading_a_conversation(ai):
    recent = ai.records("get_conversation_context", normalized_number=ADA, last_n=3)
    assert [message["body"] for message in recent] == ["Running ten minutes late", "Look at this view", None]

    text = ai.text("get_conversation_text", normalized_number=ADA, days=ALL_DAYS)
    assert "Ada Example: Are we still on for lunch?" in text
    assert "Me: Yes, see you at noon 🌮" in text

    one_day = ai.records(
        "get_messages_by_date_range",
        normalized_number=ADA,
        start_date_iso="2024-03-18T00:00:00Z",
        end_date_iso="2024-03-19T00:00:00Z",
    )
    assert [message["body"] for message in one_day] == ["Look at this view", None]


def test_opening_an_image(ai):
    message = ai.records("get_conversation_context", normalized_number=ADA)[-2]
    (attachment,) = message["attachments"]

    (image,) = ai.call("get_media_attachment", mms_id=attachment["mms_id"], part_id=attachment["part_id"])

    assert (image.type, image.mimeType) == ("image", "image/png")
    assert image.data in (BACKUPS / "messages.xml").read_text(encoding="utf-8")
    assert base64.b64decode(image.data).startswith(b"\x89PNG")


def test_statistics(ai):
    (calls,) = ai.records("get_call_stats", normalized_number=BEN)
    assert (calls["total_calls"], calls["incoming"], calls["outgoing"], calls["missed"]) == (7, 1, 1, 1)
    assert calls["total_duration_seconds"] == 215

    (frequency,) = ai.records("get_communication_frequency", normalized_number=ADA)
    assert frequency["monthly_message_count"] == {"2024-03": 6}

    (database,) = ai.records("get_database_stats")
    assert (database["total_sms"], database["total_mms"], database["total_calls"]) == (11, 6, 9)


def test_a_sync_can_be_started(ai, admin):
    # A folder is chosen but Google Drive isn't connected, so the sync stops before using the network
    settings = {"folder_id": "made-up-folder", "notify_on_failure": False}
    assert admin.post("/api/gdrive/settings", json=settings).status_code == 200
    assert get_json(admin, "/api/sync/status")["status"] == "never"

    ai.text("trigger_background_sync")

    deadline = time.monotonic() + 10
    while (status := get_json(admin, "/api/sync/status")["status"]) in ("never", "running"):
        assert time.monotonic() < deadline, f"The sync never finished: {status}"
        time.sleep(0.05)


def test_a_token_reads_only_its_owners_messages(ai, regular_users_ai):
    assert ai.records("search_messages", query="party") == []
    assert ai.records("get_conversation_context", normalized_number=DANA) == []
    assert ai.records("get_call_stats", normalized_number=DANA)[0]["total_calls"] == 0

    assert regular_users_ai.records("search_messages", query="lunch") == []
    adas = regular_users_ai.records("get_conversation_context", normalized_number=ADA)
    assert [message["body"] for message in adas] == ["Please keep the party secret"]


def test_a_token_opens_only_its_owners_attachments(ai, regular_users_ai):
    message = regular_users_ai.records("get_conversation_context", normalized_number=DANA)[-1]
    (attachment,) = message["attachments"]
    ids = {"mms_id": attachment["mms_id"], "part_id": attachment["part_id"]}

    assert regular_users_ai.call("get_media_attachment", **ids)[0].type == "image"
    assert "image" not in {block.type for block in ai.call("get_media_attachment", **ids)}


def test_an_admins_global_token_reads_everyones_messages(live_app, admin):
    everyones_ai = ai_client(live_app, admin, is_global=True)
    (database,) = everyones_ai.records("get_database_stats")
    assert (database["total_sms"], database["total_mms"], database["total_calls"]) == (13, 7, 10)
