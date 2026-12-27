"""Which files in the Google Drive folder a sync imports, and what happens if one of them can't be.

Google's real library runs here, and talks to a stand-in for Google that has the files a test puts there. What an
earlier version had imported is in test_drive_backups_upgrade.py, and problems with all of Google Drive are in
test_drive_connection.py.
"""

import errno
import io
import os
import zipfile

import pytest
from sqlalchemy import func, select

from app.core.database import async_session_maker
from app.models import DriveFile
from app.services import gdrive, pipeline
from tests.support import ADA, BEN, ai_client, checked, connect_drive, get_json
from tests.test_drive_connection import (  # noqa: F401, some are fixtures
    LOGIN_EXPIRED,
    NO_CONNECTION,
    SERVER_ERROR,
    _finished,
    _save_settings,
    _status,
    _sync,
    alerts,
    lost_locks,
    tokens_stay_secret,
    user,
)

NOON = 1710504000000
WORKS = "success", ""
DAMAGED = "<smses><sms"
ADVICE = (
    " Make a new backup on your phone to replace a damaged one, and delete the damaged one from the folder in Google "
    "Drive."
)
FAILED = "SMS Web Viewer Sync Failed"


def messages(*numbers):
    """A backup with one message for each number."""
    texts = "".join(f'<sms address="{ADA}" date="{NOON + n * 1000}" type="1" body="Message {n}" />' for n in numbers)
    return f"<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>\n<!-- Made up -->\n<smses>{texts}</smses>"


def calls(*numbers):
    records = "".join(f'<call number="{BEN}" date="{NOON + n * 1000}" type="1" duration="{n}" />' for n in numbers)
    return f"<calls>{records}</calls>"


def day(number):
    return f"2024-03-{number:02}T02:00:00.000Z"


def stored(client):
    """The numbers of the messages and calls that were imported."""
    texts = [int(message["body"].split()[1]) for message in get_json(client, f"/api/conversations/{ADA}")]
    return texts, sorted(call["duration"] for call in get_json(client, f"/api/calls/{BEN}"))


def one_failed(name, why, advice=""):
    return (
        f"1 backup couldn't be imported: {name} ({why}). Others aren't affected, and the next sync tries this one "
        f"again.{advice}"
    )


def refused(status, reason):
    return status, {"error": {"code": status, "message": "Made up", "errors": [{"reason": reason}]}}


@pytest.fixture
def synced(live_app, user, google):  # noqa: F811
    """Someone who has imported a messages backup and a calls backup from the first day."""
    google.put("sms-1.xml", messages(1), day(1))
    google.put("calls-1.xml", calls(1), day(1))
    assert _sync(live_app, user) == WORKS
    google.downloads()
    return user


# ---- Which files, and in which order ----


def test_every_backup_since_the_last_sync_is_imported(live_app, synced, google):
    for number in (3, 2, 4):
        google.put(f"sms-{number}.xml", messages(number), day(number))
        google.put(f"calls-{number}.xml", calls(number), day(number))
    assert _sync(live_app, synced) == WORKS
    names = [f"{kind}-{number}.xml" for number in (2, 3, 4) for kind in ("calls", "sms")]
    assert google.downloads() == names  # the oldest first
    assert stored(synced) == ([1, 2, 3, 4], [1, 2, 3, 4])
    stats = {"sms": 3, "mms": 0, "calls": 3, "missing_attachments": 0, "missing_senders": 0}
    assert get_json(synced, "/api/sync/status")["stats"] == stats

    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == []


def test_a_changed_backup_is_imported_again(live_app, synced, google):
    """The backup app can keep everything in one file, and adds to that."""
    google.put("sms-1.xml", messages(1, 2), day(2))
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == ["sms-1.xml"]
    assert stored(synced)[0] == [1, 2]


def test_backups_that_are_not_newer_than_the_last_one(live_app, synced, google):
    """Moving a file into the folder doesn't change its date, and several can have the same one."""
    google.put("sms-moved.xml", messages(2), "2023-01-01T02:00:00.000Z")
    google.put("sms-same-date.xml", messages(3), day(1))
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == ["sms-moved.xml", "sms-same-date.xml"]
    assert stored(synced)[0] == [1, 2, 3]


def test_a_folder_with_more_files_than_google_lists_at_once(live_app, synced, google):
    google.page_size = 2
    for number in range(2, 9):
        google.put(f"sms-{number}.xml", messages(number), day(2))
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == [f"sms-{number}.xml" for number in range(2, 9)]
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == []


def test_the_first_sync_imports_everything_and_starts_with_the_newest(live_app, user, google):  # noqa: F811
    for number in (1, 2, 3):
        google.put(f"sms-{number}.xml", messages(number), day(number))
        google.put(f"calls-{number}.xml", calls(number), day(number))
    assert _sync(live_app, user) == WORKS
    assert google.downloads() == [
        *("calls-3.xml", "sms-3.xml"),
        *("calls-1.xml", "sms-1.xml", "calls-2.xml", "sms-2.xml"),
    ]
    assert stored(user) == ([1, 2, 3], [1, 2, 3])


def test_changing_the_folder_and_back(live_app, synced, google):
    google.put("sms-2.xml", messages(2), day(2), folder="other-folder")
    google.put("sms-3.xml", messages(3), "2023-01-01T02:00:00.000Z", folder="other-folder")
    _save_settings(synced, folder_id="other-folder")
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == ["sms-2.xml", "sms-3.xml"]

    _save_settings(synced)
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == []


def test_everyone_gets_their_own_copy(live_app, synced, regular_user, admin, google):
    """Two people can have connected the same Google account."""
    connect_drive(regular_user)
    _save_settings(regular_user)
    google.downloads()
    assert _sync(live_app, regular_user) == WORKS
    assert google.downloads() == ["calls-1.xml", "sms-1.xml"]
    assert stored(regular_user) == stored(synced) == ([1], [1])

    checked(admin.delete(f"/api/user/{get_json(regular_user, '/api/user/me')['id']}"))
    assert live_app.run(_remembered()) == 2


async def _remembered():
    async with async_session_maker() as session:
        return await session.scalar(select(func.count()).select_from(DriveFile))


def test_the_content_decides_what_a_file_is(live_app, synced, google):
    google.put("sms-and-calls.xml", calls(2), day(2))
    google.put("calls-renamed.xml", messages(3), day(3))
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == ["sms-and-calls.xml", "calls-renamed.xml"]
    assert stored(synced) == ([1, 3], [1, 2])


@pytest.mark.usefixtures("lost_locks")
def test_two_syncs_at_once(live_app, synced, google):
    google.put("sms-2.xml", messages(2), day(2))
    go_on = google.hold("sms-2.xml")
    for _ in range(2):
        checked(synced.post("/api/sync"))
    while google.requests.count("sms-2.xml") < 2:
        google.wait_for_requests(len(google.requests) + 1)
    google.answer_new_requests()
    go_on.set()
    assert _finish(live_app, synced) == WORKS
    assert stored(synced)[0] == [1, 2]


def _finish(app, client):
    app.run(_finished())
    return _status(client)


def test_the_status_says_which_backup_it_is_at(live_app, synced, google):
    for number in (2, 3):
        google.put(f"sms-{number}.xml", messages(number), day(number))
    go_on = google.hold("sms-3.xml")
    checked(synced.post("/api/sync"))
    google.wait_for("sms-3.xml")
    status = get_json(synced, "/api/sync/status")
    assert (status["status"], status["stats"]) == (
        "running",
        {"progress": 0, "progress_type": "SMS", "backup": 2, "backups": 2},
    )
    go_on.set()
    assert _finish(live_app, synced) == WORKS


# ---- Backups that fail ----


def _too_large_for_the_disk(monkeypatch):
    ingest = pipeline.ingest_sms_mms_file

    async def fail(backup, *args):
        if b"Message 2" in backup.read():
            raise OSError(errno.ENOSPC, "no space")
        backup.seek(0)
        return await ingest(backup, *args)

    monkeypatch.setattr(pipeline, "ingest_sms_mms_file", fail)
    return lambda: monkeypatch.setattr(pipeline, "ingest_sms_mms_file", ingest)


@pytest.mark.parametrize("problem", ["damaged", "empty", "refused", "server error", "disk"])
def test_one_backup_fails(live_app, synced, google, alerts, monkeypatch, problem):  # noqa: F811
    for number in (2, 3):
        google.put(f"sms-{number}.xml", messages(number), day(number))
    google.put("calls-3.xml", calls(3), day(3))
    repair = google.file_errors.clear
    if problem in ("damaged", "empty"):
        google.put("sms-2.xml", DAMAGED if problem == "damaged" else "", day(2))
        expected = one_failed("sms-2.xml", "damaged or incomplete", ADVICE)

        def repair():
            google.put("sms-2.xml", messages(2), day(2))
    elif problem == "refused":
        google.file_errors["sms-2.xml"] = refused(403, "cannotDownloadAbusiveFile")
        expected = one_failed("sms-2.xml", "Google Drive answered with error 403 (cannotDownloadAbusiveFile)")
    elif problem == "server error":
        google.file_errors["sms-2.xml"] = SERVER_ERROR
        expected = one_failed("sms-2.xml", "Google Drive answered with error 500 (backendError)")
    else:
        repair = _too_large_for_the_disk(monkeypatch)
        expected = one_failed("sms-2.xml", f"OSError: {os.strerror(errno.ENOSPC)}, see the app's log")

    assert _sync(live_app, synced) == ("error", f"{expected} An alert was sent.")
    assert google.downloads() == ["sms-2.xml", "calls-3.xml", "sms-3.xml"]
    assert stored(synced) == ([1, 3], [1, 3])
    stats = get_json(synced, "/api/sync/status")["stats"]
    assert (stats["sms"], stats["calls"]) == (1, 1)

    # Only that one is tried again, along with a new one, and that is no reason for another alert
    google.put("sms-4.xml", messages(4), day(4))
    assert _sync(live_app, synced) == ("error", f"{expected} An alert was sent.")
    assert google.downloads() == ["sms-2.xml", "sms-4.xml"]
    user_id = get_json(synced, "/api/user/me")["id"]
    assert alerts == [(FAILED, f"Sync failed for user {user_id}:\n{expected}")]

    repair()
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == ["sms-2.xml"]
    assert stored(synced)[0] == [1, 2, 3, 4]


def test_several_backups_fail(live_app, synced, google, alerts):  # noqa: F811
    for number in range(2, 8):
        google.put(f"sms-{number}.xml", DAMAGED, day(number))
    google.file_errors["sms-3.xml"] = SERVER_ERROR
    status, error = _sync(live_app, synced)
    assert error == (
        "6 backups couldn't be imported: sms-2.xml (damaged or incomplete), sms-3.xml (Google Drive answered with "
        "error 500 (backendError)), sms-4.xml (damaged or incomplete) and 3 more. Others aren't affected, and the "
        f"next sync tries these again.{ADVICE} An alert was sent."
    )
    # Deleting them ends it
    google.files = {name: file for name, file in google.files.items() if name in ("sms-1.xml", "calls-1.xml")}
    assert _sync(live_app, synced) == WORKS
    assert len(alerts) == 1


def test_a_success_alert_is_sent_although_another_backup_failed(live_app, synced, google, alerts):  # noqa: F811
    _save_settings(synced, notify_on_success=True)
    google.put("sms-2.xml", DAMAGED, day(2))
    google.put("sms-3.xml", messages(3), day(3))
    _sync(live_app, synced)
    _sync(live_app, synced)
    assert [title for title, _ in alerts] == [FAILED, "SMS Web Viewer Sync"]
    assert alerts[1][1] == "Successfully synced 1 SMS, 0 MMS, and 0 calls."


def test_an_assistant_is_told_which_backup_failed(live_app, synced, google):
    google.put("sms-2.xml", DAMAGED, day(2))
    google.put("sms-3.zip", "PK\x03\x04", day(3))
    _sync(live_app, synced)
    (stats,) = ai_client(live_app, synced).records("get_database_stats")
    assert "sms-2.xml (damaged or incomplete)" in stats["sync_status"]
    assert stats["sync_status"].endswith("Skipped, because it isn't an XML backup: sms-3.zip")


def _login_expires(google):
    google.logins.clear()
    google.access_tokens.clear()


def _no_connection(google):
    google.cut_off = True


def _too_many_requests(google):
    google.drive_error = refused(403, "userRateLimitExceeded")


@pytest.mark.parametrize("breaks", [_login_expires, _no_connection, _too_many_requests])
def test_problems_with_all_files_end_the_sync(live_app, synced, google, alerts, breaks, monkeypatch):  # noqa: F811
    """What was imported before that isn't downloaded again."""
    ingest = pipeline.ingest_sms_mms_file

    async def ingest_and_break(*args):
        await ingest(*args)
        breaks(google)

    monkeypatch.setattr(pipeline, "ingest_sms_mms_file", ingest_and_break)
    for number in (2, 3, 4):
        google.put(f"sms-{number}.xml", messages(number), day(number))
    status, error = _sync(live_app, synced)
    reason = {
        _login_expires: gdrive.LOGIN_EXPIRED,
        _no_connection: f"{NO_CONNECTION} An alert was sent.",
        _too_many_requests: "Google Drive answered with error 403 (userRateLimitExceeded). The app's log has the "
        "details. An alert was sent.",
    }[breaks]
    assert (status, error) == ("error", reason)
    assert google.downloads() == ["sms-2.xml", "sms-3.xml"]
    assert len(alerts) == 1

    monkeypatch.setattr(pipeline, "ingest_sms_mms_file", ingest)
    google.cut_off, google.drive_error = False, None
    if breaks == _login_expires:
        assert alerts == [LOGIN_EXPIRED]
        connect_drive(synced)
        google.downloads()
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == ["sms-3.xml", "sms-4.xml"]
    assert stored(synced)[0] == [1, 2, 3, 4]


def test_a_backup_that_disappears_before_it_is_downloaded(live_app, synced, google, alerts):  # noqa: F811
    """The backup app can delete old ones."""
    for number in (2, 3):
        google.put(f"sms-{number}.xml", messages(number), day(number))
    google.file_errors["sms-2.xml"] = refused(404, "notFound")
    assert _sync(live_app, synced) == WORKS
    assert stored(synced)[0] == [1, 3]
    assert alerts == []


def test_a_backup_that_changes_before_it_is_downloaded(live_app, synced, google):
    google.put("sms-2.xml", messages(2), day(2))
    go_on = google.hold("list")
    checked(synced.post("/api/sync"))
    google.wait_for("list")
    second = google.hold("sms-2.xml")
    go_on.set()
    google.wait_for("sms-2.xml")
    google.put("sms-2.xml", messages(2, 3), day(3))
    google.answer_new_requests()
    second.set()
    assert _finish(live_app, synced) == WORKS
    google.downloads()
    assert _sync(live_app, synced) == WORKS
    assert google.downloads() == ["sms-2.xml"]
    assert stored(synced)[0] == [1, 2, 3]


# ---- Files that aren't backups ----


def _zip():
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w") as archive:
        archive.writestr("sms-2.xml", messages(2))
    return file.getvalue()


def test_other_files_are_skipped(live_app, synced, google, alerts):  # noqa: F811
    google.put("sms-2.zip", _zip(), day(2), kind="application/zip")
    google.put("SMS list.html", "<!DOCTYPE html><html><body>Hi</body></html>", day(2), kind="text/html")
    google.put("sms-notes.xml", "<notes />", day(2))
    google.put("calls I made", "", day(2), kind="application/vnd.google-apps.document")
    google.put("sms folder", "", day(2), kind="application/vnd.google-apps.folder")
    google.put("my-sms", messages(3), day(3))
    google.put("asmsb.xml", messages(4), day(3))  # the word doesn't begin with "sms"
    skipped = "Skipped, because they aren't XML backups: SMS list.html, calls I made, sms-2.zip and 1 more"
    asked = ["SMS list.html", "sms-2.zip", "sms-notes.xml", "my-sms"]
    for expected in (asked, []):
        assert _sync(live_app, synced) == WORKS
        assert google.downloads() == expected
        assert get_json(synced, "/api/sync/status")["stats"]["skipped"] == skipped
    assert stored(synced)[0] == [1, 3]
    assert alerts == []

    google.files = {name: file for name, file in google.files.items() if name.endswith("1.xml")}
    assert _sync(live_app, synced) == WORKS
    assert "skipped" not in get_json(synced, "/api/sync/status")["stats"]


def test_a_large_file_that_is_not_a_backup_is_not_downloaded_to_the_end(live_app, synced, google, monkeypatch):
    download = gdrive.MediaIoBaseDownload
    monkeypatch.setattr(gdrive, "MediaIoBaseDownload", lambda *args: download(*args, chunksize=10))
    google.put("sms-2.zip", _zip(), day(2))
    google.put("sms-3.xml", messages(3), day(3))  # where the backup begins only after several blocks
    assert _sync(live_app, synced) == WORKS
    assert "more of sms-2.zip" not in google.requests
    assert stored(synced)[0] == [1, 3]


def test_names_are_shown_as_text_on_one_line(live_app, synced, google):
    google.put("sms <b>1</b>\n2.zip", "PK", day(2))
    google.put("sms-" + "x" * 200, "PK", day(2))
    _sync(live_app, synced)
    skipped = get_json(synced, "/api/sync/status")["stats"]["skipped"]
    assert skipped == f"Skipped, because they aren't XML backups: sms <b>1</b> 2.zip, sms-{'x' * 56}…{'x' * 60}"
