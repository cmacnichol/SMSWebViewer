"""The first sync after an upgrade, for which only the files that earlier versions haven't imported are new.

Earlier versions imported only the newest file, and saved its time. Upgrading removes the time for people who have to
read that file once more. The app is a real process here, as in Docker.
"""

import time

import pytest

from tests.support import ADA, checked, connect_drive, get_json
from tests.test_drive_backups import calls, day, messages, refused
from tests.test_drive_upgrade import KEY, Install
from tests.test_logging import google, start  # noqa: F401, fixtures
from tests.test_upgrade import UPGRADE_AND_DIE, _call, _message, database  # noqa: F401, the last one is a fixture

BEFORE = "7d3a0b5e9c12"
LAST_SYNC = "2024-03-03T03:00:00.123456+00:00"  # an hour after the third backup
SECOND_EVENING = 1709409600000  # 2024-03-02T20:00:00Z, between the second and the third
FOLDER = "made-up-folder"


class EarlierInstall(Install):
    """The admin of version 1.3.4 has a folder with a backup from each day. Give the time of the newest import.

    The newest message is from the 15th, or from the given time.
    """

    def fill(  # noqa: F811
        self, google, sms, calls_, status="success", owned=("sms", "calls"), folder=FOLDER, newest=None
    ):
        values = {"last_sms_modified": sms, "last_calls_modified": calls_, "gdrive_sync_folder_id": folder}
        values |= {"last_sync_status": status, "last_sync_time": LAST_SYNC}
        self.set(**values)
        if "sms" in owned:
            self.database.execute(_message("sms", 1001, "ada", "a1"))
        if "calls" in owned:
            self.database.execute(_call(1001, "ada", "a2"))
        if newest:
            self.database.execute(f"UPDATE sms SET date_ms = {newest}")
        google.put("sms notes", "", LAST_SYNC, kind="application/vnd.google-apps.document")
        for number in range(1, 6):
            google.put(f"sms-{number}.xml", messages(number), day(number))
            google.put(f"calls-{number}.xml", calls(number), day(number))

    def set(self, **values):
        changes = ", ".join(f"{name} = " + ("NULL" if value is None else f"'{value}'") for name, value in values.items())
        self.database.execute(f"UPDATE app_config SET {changes}")


@pytest.fixture
def install(start, google, tmp_path):  # noqa: F811
    return EarlierInstall(start, google, tmp_path)


def _sync(client, google):  # noqa: F811
    """Use Sync Now. Returns how it ended, and which files were downloaded."""
    google.downloads()
    before = get_json(client, "/api/sync/status")["timestamp"]
    checked(client.post("/api/sync"))
    deadline = time.monotonic() + 30
    while (sync := get_json(client, "/api/sync/status"))["status"] == "running" or sync["timestamp"] == before:
        assert time.monotonic() < deadline, "the sync never ended"
        time.sleep(0.05)
    return sync["status"], google.downloads()


def _files(sms=(), calls_=()):
    """The names of these files, from the oldest to the newest."""
    return [
        f"{kind}-{number}.xml"
        for number in range(1, 6)
        for kind, numbers in (("calls", calls_), ("sms", sms))
        if number in numbers
    ]


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        ({"sms": day(3), "calls_": day(4)}, _files([4, 5], [5])),
        ({"sms": day(5), "calls_": day(5)}, []),
        # The newest one has to be read once more. The two after the last sync are new
        ({"sms": None, "calls_": day(5)}, _files([3, 4, 5])),
        # Syncs have failed since the newest message, or 1.3.4 has saved that one is running after it has succeeded
        ({"sms": None, "calls_": day(5), "status": "error", "newest": SECOND_EVENING}, _files([2, 3, 4, 5])),
        ({"sms": None, "calls_": day(5), "status": "running", "newest": SECOND_EVENING}, _files([2, 3, 4, 5])),
        # The newest call is from later than the newest message, so fewer of the calls are read again
        ({"sms": None, "calls_": None, "status": "running", "newest": SECOND_EVENING}, _files([2, 3, 4, 5], [3, 4, 5])),
        # The newest message is from a time after the last sync, which can't be right
        ({"sms": None, "calls_": day(5), "status": "error"}, _files([3, 4, 5])),
        ({"sms": None, "calls_": day(5), "status": "error", "newest": 9 * 10**18}, _files([3, 4, 5])),
        ({"sms": None, "calls_": day(5), "status": "error", "newest": -(9 * 10**18)}, _files(range(1, 6))),
        # There never was a backup of the calls
        ({"sms": day(5), "calls_": None, "owned": ["sms"]}, _files([], range(1, 6))),
    ],
    ids=[
        "newer ones",
        "nothing new",
        "newest again",
        "failed since the newest message",
        "status is wrong",
        "status is wrong for both",
        "date is wrong",
        "date is far too late",
        "date is far too early",
        "first calls",
    ],
)
def test_the_first_sync_after_an_upgrade(install, google, before, expected):  # noqa: F811
    install.fill(google, **before)
    client = install.web_app(KEY)
    assert _sync(client, google) == ("success", expected)
    assert _sync(client, google) == ("success", [])

    # From now on, the date of a file doesn't matter
    google.put("sms-moved.xml", messages(9), "2023-01-01T02:00:00.000Z")
    assert _sync(client, google) == ("success", ["sms-moved.xml"])


def test_something_else_is_newer_than_the_newest_backup(install, google):  # noqa: F811
    install.fill(google, sms=None, calls_=day(5))
    google.put("sms-3.zip", "PK", "2024-03-03T02:30:00.000Z", kind="application/zip")
    assert _sync(install.web_app(KEY), google) == ("success", _files([3, 4, 5]))


def test_someone_who_only_uploaded_backups_before_the_upgrade(install, google):  # noqa: F811
    install.fill(google, sms=None, calls_=None, status="never")
    install.set(last_sync_time=None)
    newest_first = _files([5], [5]) + _files(range(1, 5), range(1, 5))
    assert _sync(install.web_app(KEY), google) == ("success", newest_first)


@pytest.mark.parametrize("folder", [FOLDER, None], ids=["never imported", "no folder"])
def test_someone_for_whom_nothing_was_imported(install, google, folder):  # noqa: F811
    """What they upload before their first sync makes no difference."""
    install.fill(google, sms=None, calls_=None, owned=(), folder=folder)
    client = install.web_app(KEY)
    upload = {"files": {"file": ("sms-9.xml", messages(9))}, "data": {"file_type": "sms"}}
    checked(client.post("/api/upload", **upload))
    checked(client.post("/api/gdrive/settings", json={"folder_id": FOLDER}))
    newest_first = _files([5], [5]) + _files(range(1, 5), range(1, 5))
    assert _sync(client, google) == ("success", newest_first)
    assert _sync(client, google) == ("success", [])
    assert len(get_json(client, f"/api/conversations/{ADA}")) == 6


def test_the_first_sync_after_an_upgrade_fails(install, google):  # noqa: F811
    install.fill(google, sms=None, calls_=day(5))
    client = install.web_app(KEY)
    google.drive_error = refused(500, "backendError")
    assert _sync(client, google) == ("error", [])
    google.drive_error = None
    google.file_errors["sms-3.xml"] = refused(500, "backendError")
    assert _sync(client, google) == ("error", _files([3, 4, 5]))
    google.file_errors.clear()
    assert _sync(client, google) == ("success", _files([3]))


def test_changing_the_folder_before_the_first_sync_and_back(install, google):  # noqa: F811
    install.fill(google, sms=day(4), calls_=day(5))
    google.put("sms-other.xml", messages(8), day(1), folder="other-folder")
    client = install.web_app(KEY)
    checked(client.post("/api/gdrive/settings", json={"folder_id": "other-folder"}))
    assert _sync(client, google) == ("success", ["sms-other.xml"])
    checked(client.post("/api/gdrive/settings", json={"folder_id": FOLDER}))
    assert _sync(client, google) == ("success", _files([5]))


def test_messages_from_before_there_were_accounts(install, google):  # noqa: F811
    """They have no owner until the app has started."""
    install.fill(google, sms=None, calls_=day(5))
    install.database.execute(*(f"UPDATE {table} SET user_id = NULL" for table in ("app_config", "sms", "calls")))
    client = install.web_app(KEY)
    assert _sync(client, google) == ("success", _files([3, 4, 5]))


def test_going_back_and_upgrading_again(install, google):  # noqa: F811
    install.fill(google, sms=day(4), calls_=None, owned=["sms"])
    client = install.web_app(KEY)
    assert _sync(client, google) == ("success", _files([5], range(1, 6)))
    install.web.stop()
    result = install.database.alembic("downgrade", BEFORE)
    assert result.returncode == 0, result.stderr
    client = install.web_app(KEY)
    assert _sync(client, google) == ("success", _files([5], [5]))
    connect_drive(client)


def _filled(database):  # noqa: F811
    result = database.alembic("upgrade", BEFORE)
    assert result.returncode == 0, result.stderr
    database.execute(
        "INSERT INTO users (id, username, role) VALUES ('ada', 'admin', 'admin'), ('ben', 'ben', 'user')",
        "INSERT INTO app_config (id, user_id, sync_schedule, gdrive_sync_folder_id, last_sms_modified,"
        " last_calls_modified, last_sync_status, last_sync_time, notify_on_success, notify_on_failure) VALUES"
        f" (1, 'ada', 'manual', 'x', NULL, NULL, 'success', '{LAST_SYNC}', false, true),"
        f" (2, 'ben', 'manual', 'x', '{day(1)}', NULL, 'error', '{LAST_SYNC}', false, true)",
        _message("sms", 1, "ada", "a1"),
    )
    return database.contents()


@pytest.mark.parametrize("statement", ["ALTER TABLE app_config", "CREATE TABLE drive_files", "UPDATE app_config"])
def test_an_interrupted_upgrade_changes_nothing_and_can_start_again(database, statement):  # noqa: F811
    before = _filled(database)
    assert database.python(UPGRADE_AND_DIE, statement).returncode == 9
    assert database.contents() == before

    database.start_app()
    columns = "earlier_sync_folder_id, earlier_sms_time, earlier_calls_time, last_sms_modified, last_calls_modified"
    assert database.execute(f"SELECT {columns} FROM app_config ORDER BY id") == [
        ("x", LAST_SYNC, LAST_SYNC, None, ""),
        ("x", None, None, day(1), ""),  # nothing depends on the time of a sync that failed
    ]
    result = database.alembic("downgrade", BEFORE)
    assert result.returncode == 0, result.stderr
    assert database.contents() == before
