"""Two users who import the same backup each have their own complete copy."""

import shutil
import time

import pytest
from sqlalchemy import event, func, select

from app.core.database import async_session_maker, engine
from app.models import MMS, SMS, Call, MMSPart
from tests.conftest import REGULAR_USERNAME
from tests.support import ADA, BACKUPS, BEN, CLEO, checked, get_json, import_backup

EVERYTHING = {"total_sms": 11, "total_mms": 6, "total_calls": 9}


def _totals(client):
    stats = get_json(client, "/api/stats")
    return {name: stats[name] for name in EVERYTHING}


def _everything_readable(client):
    """All messages, attachments and calls the user can see, without the ids, which differ for each copy."""
    conversations = {}
    for contact in get_json(client, "/api/contacts"):
        address = contact["normalized_address"]
        if not address:
            continue  # named senders share a blank address, which can't be opened (#59)
        conversations[address] = messages = get_json(client, f"/api/conversations/{address}")
        for message in messages:
            message_id = message.pop("id")
            message["media_parts"] = [
                checked(client.get(f"/api/mms/{message_id}/media/{part['id']}")).content
                for part in message["media_parts"]
            ]
    calls = [
        {name: value for name, value in call.items() if name != "id"}
        for number in (BEN, CLEO)
        for call in get_json(client, f"/api/calls/{number}")
    ]
    return get_json(client, "/api/contacts"), conversations, calls


@pytest.fixture
def both_backups(admin_backup, regular_user):
    """The regular user has imported the backup the admin already imported. Returns what each import reported."""
    return import_backup(regular_user, "messages.xml"), import_backup(regular_user, "calls.xml")


def test_both_users_see_everything(admin, regular_user, both_backups):
    messages, calls = both_backups
    assert (messages["sms"], messages["mms"], calls["calls"]) == (11, 6, 9)
    assert _totals(admin) == _totals(regular_user) == EVERYTHING

    contacts, conversations, calls = _everything_readable(regular_user)
    assert (contacts, conversations, calls) == _everything_readable(admin)
    assert len(calls) == 9
    assert [bool(message["media_parts"]) for message in conversations[ADA]] == [False] * 4 + [True] * 2


def test_importing_again_adds_nothing_for_either_user(live_app, admin, regular_user, both_backups):
    before = live_app.run(_row_counts()), _everything_readable(admin)

    for client in (admin, regular_user):
        messages, calls = import_backup(client, "messages.xml"), import_backup(client, "calls.xml")
        assert (messages["sms"], messages["mms"], calls["calls"]) == (0, 0, 0)

    assert (live_app.run(_row_counts()), _everything_readable(admin)) == before


async def _row_counts():
    async with async_session_maker() as session:
        return [await session.scalar(select(func.count(model.id))) for model in (SMS, MMS, MMSPart, Call)]


def _delete_regular_user(admin):
    users = {user["username"]: user["id"] for user in get_json(admin, "/api/user/all")}
    checked(admin.delete(f"/api/user/{users[REGULAR_USERNAME]}"))


def test_deleting_one_user_leaves_the_others_copy(live_app, admin, regular_user, both_backups):
    before = _everything_readable(admin)
    sms, mms, parts, calls = live_app.run(_row_counts())

    _delete_regular_user(admin)

    assert _everything_readable(admin) == before
    # Exactly half is left, so nothing of the deleted user's remains either
    assert live_app.run(_row_counts()) == [sms // 2, mms // 2, parts // 2, calls // 2]


def test_deleting_a_user_never_loads_their_attachments(admin, regular_user, both_backups):
    """All of them together can be larger than the computer's memory."""
    statements = []

    def record(connection, cursor, statement, *_):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        _delete_regular_user(admin)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert [statement.split()[0] for statement in statements if "mms_parts" in statement] == ["DELETE"]


@pytest.fixture
def drive(monkeypatch):
    """Google Drive holds the main made-up backup. Returns the names of the files that were downloaded."""
    downloads = []

    async def credentials(*_):
        return None

    def download(service, file_name, destination, progress_callback):
        downloads.append(file_name)
        return shutil.copy(BACKUPS / file_name, destination) and destination

    def newest_file(service, folder, is_calls):
        return "calls.xml" if is_calls else "messages.xml", "2024-03-21T00:00:00.000Z"

    monkeypatch.setattr("app.services.gdrive.get_credentials", credentials)
    monkeypatch.setattr("app.services.gdrive.build", lambda *_, **__: None)
    monkeypatch.setattr("app.services.gdrive._resolve_newest_file", newest_file)
    monkeypatch.setattr("app.services.gdrive._download_file", download)
    return downloads


def _sync(client):
    checked(client.post("/api/gdrive/settings", json={"folder_id": "made-up-folder", "notify_on_failure": False}))
    checked(client.post("/api/sync"))
    deadline = time.monotonic() + 10
    while (sync := get_json(client, "/api/sync/status"))["status"] in ("never", "running"):
        assert time.monotonic() < deadline, f"The sync never finished: {sync}"
        time.sleep(0.05)
    assert sync["status"] == "success", sync


def test_both_users_can_sync_the_same_drive_backup(admin, regular_user, drive):
    _sync(admin)
    _sync(regular_user)

    assert _totals(admin) == _totals(regular_user) == EVERYTHING
    assert drive == ["messages.xml", "calls.xml"] * 2
