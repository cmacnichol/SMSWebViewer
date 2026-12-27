"""Syncs when something is wrong with Google Drive: what is saved, who is alerted, and when schedules wait.

Google's real library runs here, and talks to a stand-in for Google. Alerts are recorded just before they would be
sent. test_notifications.py covers the sending.
"""

import asyncio
import contextlib
import gc
import logging
import os
import tempfile
import threading
import time
import weakref
from datetime import datetime, timedelta, timezone

import pytest
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import OperationalError

from app import worker
from app.core import sync_lock
from app.core.database import async_session_maker, engine
from app.models import AppConfig
from app.services import gdrive, notifier, pipeline
from tests.conftest import SANDBOX
from tests.support import ai_client, answer_from_google, checked, connect_drive, get_json

LOGIN_EXPIRED = (
    "SMS Web Viewer - Action Required",
    "Your Google login has expired or was withdrawn, so scheduled syncs are paused. "
    "Open SMS Web Viewer and reconnect Google Drive in Settings.",
)
SERVER_ERROR = (500, {"error": {"code": 500, "message": "Internal Error", "errors": [{"reason": "backendError"}]}})
WRONG_SECRET = (401, {"error": "invalid_client", "error_description": "Unauthorized"})
UNREACHABLE = "http://127.0.0.1:1"


@pytest.fixture(autouse=True)
def tokens_stay_secret(caplog):
    caplog.set_level(logging.INFO)
    yield
    assert "made-up-login" not in caplog.text
    assert "made-up-access" not in caplog.text
    assert "made-up-client-secret" not in caplog.text


@pytest.fixture
def alerts(monkeypatch):
    """The alerts that were sent, as (title, text)."""
    sent = []

    async def record(title, body, notification_urls):
        sent.append((title, body))

    monkeypatch.setattr(notifier, "send_notification", record)
    return sent


@pytest.fixture
def user(live_app, admin, google, alerts):
    """Someone who has connected Google Drive, chosen a folder and turned alerts on."""
    connect_drive(admin)
    _save_settings(admin)
    google.requests.clear()
    return admin


def _save_settings(client, **changes):
    settings = {"folder_id": "made-up-folder", "notification_urls": "json://made-up", "notify_on_failure": True}
    checked(client.post("/api/gdrive/settings", json=settings | changes))


def _user_id(client):
    return get_json(client, "/api/user/me")["id"]


def _status(client):
    """How the last sync ended, and why it failed."""
    sync = get_json(client, "/api/sync/status")
    return sync["status"], sync["error"]


def _connected(client):
    return get_json(client, "/api/auth/status")["connected"]


async def _finished():
    """Wait until no sync is running and no progress or alert is on its way."""
    names = ("_sync_and_release", "show", "send_notification", "record")
    while tasks := [task for task in asyncio.all_tasks() if task.get_coro().__name__ in names]:
        await asyncio.wait(tasks)


def _sync(app, client):
    """Use Sync Now, and return how it ended."""
    checked(client.post("/api/sync"))
    app.run(_finished())
    return _status(client)


async def _change_saved(user_id, **values):
    async with async_session_maker() as session:
        await session.execute(update(AppConfig).where(AppConfig.user_id == user_id).values(**values))
        await session.commit()


# ---- The login ----


def _token_refused(app, client, google):
    google.access_tokens.clear()


def _token_known_to_be_expired(app, client, google):
    app.run(_change_saved(_user_id(client), gdrive_token_expiry=1))


def _no_token(app, client, google):
    app.run(_change_saved(_user_id(client), gdrive_access_token=None, gdrive_token_expiry=None))


@pytest.mark.parametrize("why", [_token_refused, _token_known_to_be_expired, _no_token])
def test_a_renewed_login_is_saved(live_app, user, google, alerts, why):
    why(live_app, user, google)
    assert _sync(live_app, user) == ("success", "")
    assert _sync(live_app, user) == ("success", "")
    assert google.requests.count("token") == 1
    assert alerts == []


@pytest.mark.parametrize("why", [_token_refused, _token_known_to_be_expired, _no_token])
def test_an_expired_login_gives_one_alert(live_app, user, google, alerts, why):
    google.logins.clear()
    why(live_app, user, google)
    assert _sync(live_app, user) == ("error", gdrive.LOGIN_EXPIRED)
    assert not _connected(user)

    assert _sync(live_app, user) == ("error", gdrive.NOT_CONNECTED)
    assert alerts == [LOGIN_EXPIRED]


def test_a_login_that_expires_between_the_two_downloads(live_app, user, google, alerts, monkeypatch):
    ingest = pipeline.ingest_sms_mms_file

    async def withdraw_and_ingest(*args):
        google.logins.clear()
        google.access_tokens.clear()
        return await ingest(*args)

    monkeypatch.setattr(pipeline, "ingest_sms_mms_file", withdraw_and_ingest)
    assert _sync(live_app, user) == ("error", gdrive.LOGIN_EXPIRED)
    assert google.requests == ["list", "list", "messages.xml", "calls.xml", "token"]
    assert alerts == [LOGIN_EXPIRED]


def test_an_expired_login_found_while_listing_folders(live_app, user, google, alerts):
    assert get_json(user, "/api/gdrive/folders") == [{"id": "made-up-folder", "name": "Backups"}]
    google.logins.clear()
    google.access_tokens.clear()
    response = user.get("/api/gdrive/folders")
    assert (response.status_code, response.json()["detail"]) == (500, gdrive.LOGIN_EXPIRED)
    assert not _connected(user)
    assert _sync(live_app, user) == ("error", gdrive.NOT_CONNECTED)
    assert alerts == [LOGIN_EXPIRED]


def test_a_later_expiry_gives_another_alert(live_app, user, google, alerts):
    for _ in range(2):
        google.logins.clear()
        google.access_tokens.clear()
        assert _sync(live_app, user) == ("error", gdrive.LOGIN_EXPIRED)
        connect_drive(user)
    assert alerts == [LOGIN_EXPIRED] * 2


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (WRONG_SECRET, "Google refused to renew the login (invalid_client). The owner of this app should check"),
        ((502, "<html>Bad Gateway</html>"), "Google couldn't renew the login because of a problem on its side."),
        ((400, {"error": {"code": 400}}), "Google couldn't renew the login because of a problem on its side."),
    ],
)
def test_other_problems_with_renewing_do_not_disconnect_anyone(live_app, user, google, alerts, answer, reason):
    google.access_tokens.clear()
    google.login_error = answer
    for _ in range(2):
        status, error = _sync(live_app, user)
        assert (status, error[: len(reason)]) == ("error", reason)
    assert _connected(user)
    ((title, text),) = alerts
    assert (title, reason in text) == ("SMS Web Viewer Sync Failed", True)

    google.login_error = None
    assert _sync(live_app, user) == ("success", "")


# ---- Disconnecting and reconnecting while a sync is running ----


@pytest.fixture(params=["expired login", "other failure"])
def sync_about_to_fail(request, live_app, user, google):
    """A sync that is waiting for Google, which will give it bad news. Call it to let that happen."""
    answer_now = google.hold()
    if request.param == "expired login":
        live_app.run(_change_saved(_user_id(user), gdrive_token_expiry=1))
    checked(user.post("/api/sync"))
    google.wait_for_requests(1)
    google.answer_new_requests()
    first_login = set(google.logins)

    def fail():
        google.logins -= first_login
        google.drive_error = SERVER_ERROR
        answer_now.set()
        live_app.run(_finished())
        google.drive_error = None

    return fail


def test_disconnecting_during_a_sync_gives_no_alert(user, alerts, sync_about_to_fail):
    checked(user.post("/api/auth/disconnect"))
    sync_about_to_fail()
    assert _status(user) == ("error", gdrive.NOT_CONNECTED)
    assert alerts == []


def test_an_old_sync_does_not_affect_a_new_login(live_app, user, google, alerts, sync_about_to_fail):
    connect_drive(user)
    sync_about_to_fail()
    assert _status(user) == ("error", pipeline.RECONNECTED)
    assert _connected(user)
    assert alerts == []
    assert _sync(live_app, user) == ("success", "")


# ---- Alerts about other failures ----


def _drive_is_broken(google):
    google.drive_error = SERVER_ERROR


def _google_is_unreachable(google):
    google.url = UNREACHABLE


def _downloads_are_cut_off(google):
    google.cut_off = True  # the library's error says how many bytes had arrived, which is different each time


def _works(google):
    google.url = f"http://127.0.0.1:{google.server_port}"
    google.drive_error, google.cut_off = None, False


NO_CONNECTION = "Google can't be reached. Check the internet connection of the computer the app runs on."
BROKEN = "Google Drive answered with error 500 (backendError). The app's log has the details."


@pytest.mark.parametrize(
    ("breaks", "reason"),
    [(_drive_is_broken, BROKEN), (_downloads_are_cut_off, NO_CONNECTION)],
)
def test_the_same_failure_gives_one_alert_until_a_sync_succeeds(live_app, user, google, alerts, breaks, reason):
    alert = ("SMS Web Viewer Sync Failed", f"Sync failed for user {_user_id(user)}:\n{reason}")
    for expected in ([alert], [alert, alert]):
        breaks(google)
        assert [_sync(live_app, user), _sync(live_app, user)] == [("error", f"{reason} An alert was sent.")] * 2
        assert alerts == expected
        _works(google)
        assert _sync(live_app, user) == ("success", "")
    assert _connected(user)


def test_a_different_failure_gives_another_alert(live_app, user, google, alerts):
    for breaks in (_drive_is_broken, _google_is_unreachable, _downloads_are_cut_off):
        _works(google)
        breaks(google)
        assert _sync(live_app, user)[0] == "error"
    assert [text.splitlines()[1] for _, text in alerts] == [BROKEN, NO_CONNECTION]


@pytest.mark.parametrize("off", [{"notify_on_failure": False}, {"notification_urls": None}])
def test_alerts_that_are_turned_on_later(live_app, user, google, alerts, off):
    _save_settings(user, **off)
    _drive_is_broken(google)
    assert _sync(live_app, user) == ("error", BROKEN)
    assert alerts == []

    _save_settings(user)
    assert [_sync(live_app, user), _sync(live_app, user)] == [("error", f"{BROKEN} An alert was sent.")] * 2
    assert len(alerts) == 1


@pytest.fixture
def lost_locks(monkeypatch):
    """Several syncs of one user can run at once. That is only possible when the connection that holds a lock breaks."""
    monkeypatch.setattr(pipeline, "sync_lock", lambda user_id: contextlib.nullcontext())


@pytest.mark.usefixtures("lost_locks")
@pytest.mark.parametrize("expired", [True, False])
def test_syncs_that_fail_at_the_same_time_give_one_alert(live_app, user, google, alerts, expired):
    """They only have the database to agree with each other."""
    answer_now = google.hold()
    if expired:
        google.logins.clear()
        live_app.run(_change_saved(_user_id(user), gdrive_token_expiry=1))
    else:
        google.drive_error = SERVER_ERROR
    for _ in range(4):
        checked(user.post("/api/sync"))
    google.wait_for_requests(4)
    answer_now.set()
    live_app.run(_finished())
    assert len(alerts) == 1
    assert _connected(user) is not expired


def test_errors_that_contain_messages_are_not_repeated(live_app, user, alerts, monkeypatch):
    errors = iter([ValueError("Dear Ada"), ValueError("Dear Ben")])

    async def fail(*_):
        raise next(errors)

    monkeypatch.setattr(pipeline, "ingest_sms_mms_file", fail)
    assert _sync(live_app, user) == _sync(live_app, user)
    assert "messages.xml (ValueError, see the app's log)" in _status(user)[1]
    assert len(alerts) == 1
    assert "Dear" not in alerts[0][1]


def test_an_alert_is_sent_when_nothing_can_be_saved(live_app, user, google, alerts, monkeypatch):
    """As when a backup fills the disk. The database can't remember the alert then, so the app itself has to."""
    ingest = pipeline.ingest_sms_mms_file

    def refuse(connection, cursor, statement, *_):
        if statement.startswith(("INSERT", "UPDATE")):
            raise OperationalError(statement, None, Exception("disk is full"))

    async def fill_the_disk_and_ingest(*args):
        event.listen(engine.sync_engine, "before_cursor_execute", refuse)
        return await ingest(*args)

    monkeypatch.setattr(pipeline, "ingest_sms_mms_file", fill_the_disk_and_ingest)
    try:
        _sync(live_app, user)
        _sync(live_app, user)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", refuse)
    ((title, text),) = alerts
    assert (title, "(OperationalError)" in text) == ("SMS Web Viewer Sync Failed", True)

    monkeypatch.setattr(pipeline, "ingest_sms_mms_file", ingest)
    assert _sync(live_app, user) == ("success", "")


def test_a_damaged_backup(live_app, user, google, alerts, monkeypatch, tmp_path):
    monkeypatch.setattr("tests.support.BACKUPS", tmp_path)
    (tmp_path / "calls.xml").write_text("<calls />")
    for text in ("<smses><sms", "<smses>\n<sms/>\n<sms"):
        (tmp_path / "messages.xml").write_text(text)
        status, error = _sync(live_app, user)
        assert (status, "messages.xml (damaged or incomplete)" in error) == ("error", True)
    assert len(alerts) == 1


# ---- What isn't set up ----


def test_syncing_without_google_drive(live_app, admin, google, alerts):
    assert _sync(live_app, admin) == ("error", gdrive.NOT_CONNECTED)  # nothing was ever saved for this user
    _save_settings(admin)
    assert _sync(live_app, admin) == ("error", gdrive.NOT_CONNECTED)
    connect_drive(admin)
    checked(admin.post("/api/auth/disconnect"))
    assert _sync(live_app, admin) == ("error", gdrive.NOT_CONNECTED)
    assert alerts == []


def test_syncing_without_a_folder(live_app, admin, google, alerts, caplog):
    connect_drive(admin)
    _save_settings(admin, folder_id="")
    google.requests.clear()
    for options in ({}, {"scheduled": True}):
        live_app.run(pipeline.run_ingestion_pipeline(_user_id(admin), **options))
        assert _status(admin) == ("error", gdrive.NO_FOLDER)
    assert (alerts, google.requests) == ([], [])
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_an_assistant_is_told_why_a_sync_failed(live_app, admin, google, alerts):
    assistant = ai_client(live_app, admin)
    assistant.text("trigger_background_sync")
    live_app.run(_finished())
    (stats,) = assistant.records("get_database_stats")
    assert stats["sync_status"].endswith(f" failed: {gdrive.NOT_CONNECTED}")
    assert alerts == []


# ---- Syncs that overlap or are cut short ----

# test_interrupted_syncs.py kills real processes. Here, a status that says "running" while there is no sync stands
# for one that was cut short. Earlier versions left that behind too.


def _cut_short(app, client):
    app.run(_change_saved(_user_id(client), last_sync_status="running", last_sync_time="2024-01-01T00:00:00+00:00"))


def test_an_interruption_between_two_failures_gives_no_alert(live_app, user, google, alerts):
    _drive_is_broken(google)
    failed = _sync(live_app, user)
    _cut_short(live_app, user)
    assert _status(user) == ("error", pipeline.INTERRUPTED)
    assert _sync(live_app, user) == failed
    assert len(alerts) == 1


def test_a_sync_of_someone_else_makes_no_difference(live_app, user, regular_user, google):
    _save_settings(regular_user)
    _cut_short(live_app, regular_user)
    answer_now = google.hold()
    checked(user.post("/api/sync"))
    google.wait_for_requests(1)
    assert _status(regular_user) == ("error", pipeline.INTERRUPTED)
    answer_now.set()
    live_app.run(_finished())


async def _saved_status(user_id):
    """What another copy of the app, which hasn't started the sync itself, goes by."""
    async with async_session_maker() as session:
        return await session.scalar(select(AppConfig.last_sync_status).where(AppConfig.user_id == user_id))


@pytest.mark.usefixtures("lost_locks")
def test_an_earlier_sync_does_not_end_a_later_one(live_app, user, google, alerts):
    first = google.hold()
    checked(user.post("/api/sync"))
    google.wait_for_requests(1)
    second = google.hold()
    checked(user.post("/api/sync"))
    google.wait_for_requests(2)

    google.answer_new_requests()
    google.drive_error = SERVER_ERROR
    first.set()
    live_app.run(_one_sync_left())
    assert live_app.run(_saved_status(_user_id(user))) == "running"
    google.drive_error = None
    second.set()
    live_app.run(_finished())
    assert _status(user) == ("success", "")
    assert alerts == []


async def _one_sync_left():
    while len([task for task in asyncio.all_tasks() if task.get_coro().__name__ == "_sync_and_release"]) > 1:
        await asyncio.sleep(0.01)


def test_late_progress_does_not_reopen_a_finished_sync(live_app, user, monkeypatch):
    make_callback, callbacks = pipeline.make_progress_callback, []

    def keep_callback(*args):
        callbacks.append(make_callback(*args))
        return callbacks[-1]

    monkeypatch.setattr(pipeline, "make_progress_callback", keep_callback)
    assert _sync(live_app, user) == ("success", "")
    before = get_json(user, "/api/sync/status")
    for callback in callbacks:
        callback(50)
    live_app.run(_finished())
    assert get_json(user, "/api/sync/status") == before


@pytest.mark.parametrize("started_by", ["page", "assistant"])
def test_a_running_sync_is_not_thrown_away(live_app, user, monkeypatch, started_by):
    """Python can throw away a task that waits for something that nothing else refers to."""
    ingest, waiting = pipeline.ingest_sms_mms_file, []

    async def wait_and_ingest(*args):
        go_on = asyncio.get_running_loop().create_future()
        waiting.append(weakref.ref(go_on))
        await go_on
        return await ingest(*args)

    async def go_on():
        future = waiting[0]()
        assert future, "the sync was thrown away"
        future.set_result(None)

    monkeypatch.setattr(pipeline, "ingest_sms_mms_file", wait_and_ingest)
    if started_by == "page":
        checked(user.post("/api/sync"))
    else:
        ai_client(live_app, user).text("trigger_background_sync")
    while not waiting:
        time.sleep(0.01)
    gc.collect()
    live_app.run(go_on())
    live_app.run(_finished())
    assert _status(user) == ("success", "")


def test_a_failure_is_logged_once(live_app, user, google, caplog):
    _drive_is_broken(google)
    _sync(live_app, user)
    gc.collect()
    assert [record.name for record in caplog.records if record.levelno >= logging.ERROR] == ["app.services.pipeline"]


@pytest.mark.skipif(engine.dialect.name == "sqlite", reason="SQLite has no connection that can break")
def test_a_sync_takes_its_lock_again_when_the_connection_breaks(live_app, user, google, monkeypatch):
    monkeypatch.setattr(sync_lock, "CHECK_SECONDS", 0.05)
    # Other test runs can use the same server
    this_database = "(SELECT oid FROM pg_database WHERE datname = current_database())"
    locks = f"FROM pg_locks WHERE classid = {sync_lock.POSTGRES_LOCK_ID} AND database = {this_database}"

    async def query(sql):
        async with engine.connect() as connection:
            return (await connection.execute(text(sql))).scalars().all()

    answer_now = google.hold()
    checked(user.post("/api/sync"))
    google.wait_for_requests(1)
    (first_connection,) = live_app.run(query(f"SELECT pid {locks}"))
    live_app.run(query(f"SELECT pg_terminate_backend(pid) {locks}"))
    deadline = time.monotonic() + 10
    while live_app.run(query(f"SELECT pid {locks}")) in ([], [first_connection]):
        assert time.monotonic() < deadline, "the lock was not taken again"
        time.sleep(0.05)
    answer_now.set()
    live_app.run(_finished())
    assert _status(user) == ("success", "")
    assert live_app.run(query(f"SELECT pid {locks}")) == []


# ---- Downloaded files ----


def test_a_failed_download_leaves_no_file(live_app, user, google, monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _downloads_are_cut_off(google)
    assert _sync(live_app, user) == ("error", f"{NO_CONNECTION} An alert was sent.")
    assert [*tmp_path.iterdir(), *SANDBOX.glob("*backup.xml")] == []


def test_files_that_earlier_versions_left_behind(live_app, user):
    """They were called this, in /tmp. A new one could belong to an earlier version that is still running."""
    old, new, not_ours = [
        SANDBOX / name
        for name in (f"{_user_id(user)}_sms_backup.xml", f"{_user_id(user)}_calls_backup.xml", "holiday_sms_backup.xml")
    ]
    two_days_ago = time.time() - 2 * 24 * 60 * 60
    for file in (old, new, not_ours):
        file.write_text("<smses>")
        if file != new:
            os.utime(file, (two_days_ago, two_days_ago))
    try:
        assert _sync(live_app, user) == ("success", "")
        assert [file.exists() for file in (old, new, not_ours)] == [False, True, True]
    finally:
        for file in (old, new, not_ours):
            file.unlink(missing_ok=True)


# ---- Schedules ----


@pytest.fixture
def scheduler(live_app, monkeypatch):
    """The worker's scheduler, running for real next to the app."""
    monkeypatch.setattr(worker, "_current_schedules", {})
    scheduler = AsyncIOScheduler(timezone="UTC")

    async def start():
        scheduler.start()

    async def stop():
        scheduler.shutdown()

    live_app.run(start())
    monkeypatch.setattr(worker, "scheduler", scheduler)
    yield scheduler
    live_app.run(stop())


def _check_schedules(app, scheduler):
    """Do what the worker does every minute. Returns when the only job runs next, or None if there is none."""
    app.run(worker.sync_schedules_from_db())
    jobs = scheduler.get_jobs()
    assert len(jobs) <= 1
    return jobs[0].next_run_time if jobs else None


def _reach_the_scheduled_time(app, scheduler):
    """Make the job due now, and wait until the scheduler has run it."""

    async def run():
        ended = asyncio.Event()
        scheduler.add_listener(lambda _: ended.set(), EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
        (job,) = scheduler.get_jobs()
        job.modify(next_run_time=datetime.now(timezone.utc))
        await asyncio.wait_for(ended.wait(), 20)

    app.run(run())


def test_a_schedule_waits_while_disconnected(live_app, user, google, alerts, scheduler):
    _save_settings(user, sync_schedule="0 2 * * *")
    assert _check_schedules(live_app, scheduler)
    _reach_the_scheduled_time(live_app, scheduler)
    before = get_json(user, "/api/sync/status")
    assert before["status"] == "success"

    checked(user.post("/api/auth/disconnect"))
    google.requests.clear()
    _reach_the_scheduled_time(live_app, scheduler)  # before the worker has looked again
    assert _check_schedules(live_app, scheduler) is None
    assert _check_schedules(live_app, scheduler) is None

    connect_drive(user)
    google.requests.clear()
    next_run = _check_schedules(live_app, scheduler)
    assert next_run > datetime.now(timezone.utc)  # not at once, although it missed a run
    assert (next_run.hour, next_run.minute) == (2, 0)
    assert get_json(user, "/api/sync/status") == before
    assert google.requests == []

    _reach_the_scheduled_time(live_app, scheduler)
    after = get_json(user, "/api/sync/status")
    assert (after["status"], after["timestamp"] > before["timestamp"]) == ("success", True)
    assert alerts == []


def test_a_schedule_waits_after_the_login_expired(live_app, user, google, alerts, scheduler):
    _save_settings(user, sync_schedule="*/5 * * * *")
    _check_schedules(live_app, scheduler)
    google.logins.clear()
    google.access_tokens.clear()
    _reach_the_scheduled_time(live_app, scheduler)
    expired = get_json(user, "/api/sync/status")
    assert expired["error"] == gdrive.LOGIN_EXPIRED

    google.requests.clear()
    _reach_the_scheduled_time(live_app, scheduler)
    assert get_json(user, "/api/sync/status") == expired
    assert _check_schedules(live_app, scheduler) is None
    assert google.requests == []
    assert alerts == [LOGIN_EXPIRED]

    connect_drive(user)
    assert _check_schedules(live_app, scheduler) - datetime.now(timezone.utc) <= timedelta(minutes=5)
    _reach_the_scheduled_time(live_app, scheduler)
    assert _status(user) == ("success", "")


def test_a_schedule_skips_a_run_while_something_else_is_importing(live_app, user, google, alerts, scheduler):
    _save_settings(user, sync_schedule="0 2 * * *")
    _drive_is_broken(google)
    assert _sync(live_app, user)[0] == "error"
    _works(google)
    alerts.clear()
    _check_schedules(live_app, scheduler)

    google.requests.clear()
    answer_now = google.hold()
    checked(user.post("/api/sync"))
    google.wait_for_requests(1)
    before = get_json(user, "/api/sync/status")
    assert before["status"] == "running"
    _reach_the_scheduled_time(live_app, scheduler)
    assert get_json(user, "/api/sync/status") == before
    assert (google.requests, alerts) == (["list"], [])

    google.answer_new_requests()
    answer_now.set()
    live_app.run(_finished())
    assert _status(user) == ("success", "")


def test_schedules_of_others_go_on(live_app, user, regular_user, google, scheduler):
    connect_drive(regular_user)
    for client in (user, regular_user):
        _save_settings(client, sync_schedule="0 2 * * *")
    checked(user.post("/api/auth/disconnect"))
    live_app.run(worker.sync_schedules_from_db())
    assert [job.args for job in scheduler.get_jobs()] == [(_user_id(regular_user),)]


# ---- Waiting for Google ----


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/api/sync"), ("GET", "/api/gdrive/folders"), ("GET", "/api/auth/callback"), ("POST", "/api/auth/disconnect")],
)
def test_others_can_use_the_app_while_google_is_slow(live_app, user, regular_user, google, method, path):
    live_app.run(_change_saved(_user_id(user), gdrive_access_token=None))
    if path == "/api/auth/callback":
        path = answer_from_google(get_json(user, "/api/auth/login")["url"])
    answer_now = google.hold()
    waiting = threading.Thread(target=user.request, args=[method, path])
    waiting.start()
    try:
        google.wait_for_requests(1)
        assert google.requests == ["revoke" if path == "/api/auth/disconnect" else "token"]
        assert checked(regular_user.get("/api/contacts", timeout=5)).json() == []
    finally:
        google.answer_new_requests()
        answer_now.set()
        waiting.join()
        live_app.run(_finished())
