"""Killing the web app or the worker during a sync.

Each is a real process, and they share a database, as in the Docker setups. Several copies of the web app can
run at once, and any of them can be asked how a sync is going. How one process deals with syncs that fail is in
test_drive_connection.py. Interrupted uploads, and imports of which a part was saved, are in
test_one_import_at_a_time.py.
"""

import contextlib
import os
import subprocess
import sys
import threading
import time
import uuid

import httpx
import pytest

from app.services.pipeline import INTERRUPTED
from tests.conftest import POSTGRES_SERVER, REPO, SANDBOX, _temporary_postgres_database
from tests.support import (
    ADA,
    GoogleStandIn,
    checked,
    connect_drive,
    get_json,
    import_backup,
    log_in,
    log_in_as_first_admin,
)

RUNNING, SUCCESS, CUT_SHORT = ("running", ""), ("success", ""), ("error", INTERRUPTED)


def _wait_until(condition):
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, "this took too long"
        time.sleep(0.05)


class Copy:
    """A process that runs the web app, or the worker."""

    def __init__(self, environment, log, *arguments):
        command = [sys.executable, "-m", "tests.sync_process", *arguments]
        self._process = subprocess.Popen(command, env=environment, stdout=subprocess.PIPE, stderr=log)
        self._heartbeat = os.path.join(environment["TMPDIR"], "worker_heartbeat")

    def web_app(self):
        """Wait until the web app has started, and log in."""
        port = int(self._process.stdout.readline())
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)
        log_in_as_first_admin(self.client)
        return self

    def worker(self):
        """Wait until the worker has started and looked at the schedules."""
        _wait_until(lambda: os.path.exists(self._heartbeat))
        os.unlink(self._heartbeat)
        return self

    def sync(self, google):
        """Use Sync Now, and wait until that sync asks Google for something."""
        requests = len(google.requests)
        checked(self.client.post("/api/sync"))
        google.wait_for_requests(requests + 1)

    def status(self):
        sync = get_json(self.client, "/api/sync/status")
        return sync["status"], sync["error"] or ""

    def end_of_sync(self):
        _wait_until(lambda: self.status() != RUNNING)
        return self.status()

    def kill(self):
        with self._process:
            self._process.kill()


@pytest.fixture
def google():
    with GoogleStandIn() as server:
        threading.Thread(target=server.serve_forever, args=[0.05], daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def temporary_folder(tmp_path):
    folder = tmp_path / "temporary"
    folder.mkdir()
    return folder


@pytest.fixture
def start(google, temporary_folder, tmp_path):
    """Call it with the arguments of sync_process.py to start a copy.

    They all use one new database and one temporary folder.
    """
    name = f"smsviewer_test_{uuid.uuid4().hex}"
    if POSTGRES_SERVER:
        database = _temporary_postgres_database(name)
        url = POSTGRES_SERVER.set(database=name).render_as_string(hide_password=False)
    else:
        database = contextlib.nullcontext()
        url = f"sqlite+aiosqlite:///{(SANDBOX / name).as_posix()}.db"
    environment = os.environ | {
        "DATABASE_URL": url,
        "PYTHONPATH": str(REPO),
        "GOOGLE": google.url,
        "GCP_CLIENT_ID": "made-up-client",
        "GCP_CLIENT_SECRET": "made-up-client-secret",
        **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temporary_folder)),
    }
    copies = []

    with database, open(tmp_path / "log.txt", "w+", encoding="utf-8", errors="replace") as log:

        def start_copy(*arguments):
            copies.append(Copy(environment, log, *arguments))
            return copies[-1]

        yield start_copy
        for copy in copies:
            copy.kill()
        log.seek(0)
        print(log.read())


@pytest.fixture
def web_apps(start, google, request):
    """Two copies of the web app. The admin has connected Google Drive and chosen a folder, but no schedule."""
    options = getattr(request.module, "WEB_APP_OPTIONS", [])
    copies = [start("web", *options), start("web", *options)]
    first, second = [copy.web_app() for copy in copies]
    connect_drive(first.client)
    checked(first.client.post("/api/gdrive/settings", json={"folder_id": "made-up-folder"}))
    google.requests.clear()
    return first, second


def _everything(client):
    """All that was imported, without the ids, which differ each time."""
    contacts = [one for one in get_json(client, "/api/contacts") if one["normalized_address"]]
    conversations = [get_json(client, f"/api/conversations/{one['normalized_address']}") for one in contacts]
    for message in (message for conversation in conversations for message in conversation):
        parts = [client.get(f"/api/mms/{message['id']}/media/{part['id']}").content for part in message["media_parts"]]
        message |= {"id": None, "media_parts": parts}
    return get_json(client, "/api/stats"), contacts, conversations


@pytest.mark.parametrize("moment", ["more of messages.xml", "saving"])
def test_a_restart_in_the_middle_of_a_sync(start, web_apps, google, temporary_folder, moment):
    first, second = web_apps
    google.hold(moment)
    first.sync(google)
    google.wait_for(moment)
    assert [first.status(), second.status()] == [RUNNING, RUNNING]

    first.kill()
    assert second.end_of_sync() == CUT_SHORT
    assert list(temporary_folder.iterdir()) == []
    first = start("web").web_app()
    assert [first.status(), second.status()] == [CUT_SHORT, CUT_SHORT]

    google.answer_new_requests()
    first.sync(google)
    assert second.end_of_sync() == SUCCESS
    synced = _everything(second.client)

    # Someone else imports the same backup without being interrupted
    account = {"username": "robin", "password": "made-up-password", "role": "user"}
    checked(first.client.post("/api/user/create", json=account))
    checked(log_in(first.client, "robin", "made-up-password"))
    import_backup(first.client, "messages.xml")
    import_backup(first.client, "calls.xml")
    assert _everything(first.client) == synced


def test_a_restart_between_two_backups(web_apps, google):
    """The next sync goes on with the backup that wasn't finished, and doesn't download the others again."""
    first, second = web_apps
    for day in (1, 2, 3):
        backup = f'<smses><sms address="{ADA}" date="{day}" type="1" body="{day}" /></smses>'
        google.put(f"sms-{day}.xml", backup, f"2024-03-0{day}T02:00:00.000Z")
    google.hold("sms-1.xml")
    first.sync(google)
    google.wait_for("sms-1.xml")
    first.kill()
    assert second.end_of_sync() == CUT_SHORT
    assert google.downloads() == ["sms-3.xml", "sms-1.xml"]  # a first sync starts with the newest

    google.answer_new_requests()
    second.sync(google)
    assert second.end_of_sync() == SUCCESS
    assert google.downloads() == ["sms-1.xml", "sms-2.xml"]
    assert get_json(second.client, "/api/stats")["total_sms"] == 3


def test_restarting_the_web_app_while_the_worker_syncs(start, web_apps, google):
    first, second = web_apps
    settings = {"folder_id": "made-up-folder", "sync_schedule": "0 2 * * *"}
    checked(first.client.post("/api/gdrive/settings", json=settings))
    release_worker = google.hold("more of messages.xml")
    start("worker").worker()
    google.wait_for("more of messages.xml")

    first.kill()
    first = start("web").web_app()
    assert [first.status(), second.status()] == [RUNNING, RUNNING]

    release_worker.set()
    assert second.end_of_sync() == SUCCESS
    assert get_json(second.client, "/api/stats")["total_calls"] == 9


def test_restarting_the_worker_while_the_web_app_syncs(start, web_apps, google):
    first, second = web_apps
    worker = start("worker").worker()
    release_web_app = google.hold("more of messages.xml")
    first.sync(google)

    worker.kill()
    start("worker").worker()
    assert second.status() == RUNNING
    release_web_app.set()
    assert second.end_of_sync() == SUCCESS
