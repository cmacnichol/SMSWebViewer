"""A user has one import at a time, in whichever process it runs. One that is cut short can be repeated.

As in test_interrupted_syncs.py, every copy of the web app and the worker is a real process, and they share a
database. They save five messages at a time, so the main made-up backup takes four batches: two with texts, one with
a text and four picture messages, and one with the other two picture messages.
"""

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from app.core.sync_lock import AlreadyImporting
from tests.support import BACKUPS, AiClient, checked, get_json, import_backup, log_in
from tests.test_interrupted_syncs import (  # noqa: F401, the last ones are fixtures
    CUT_SHORT,
    RUNNING,
    SUCCESS,
    _everything,
    _wait_until,
    google,
    start,
    temporary_folder,
    web_apps,
)

WEB_APP_OPTIONS = ["5"]
BUSY = 409, {"detail": str(AlreadyImporting())}


@pytest.fixture
def begin(google):  # noqa: F811
    """Call it to begin an import that stops at the given batch, until the event that is returned is set.

    The moment is "saving", when that batch has been written but could still be undone, or "saved", just after that.
    """
    with ThreadPoolExecutor() as uploads:

        def begin_import(kind, copy, moment, batch):
            let_go_on = google.hold(moment)
            if kind == "sync":
                checked(copy.client.post("/api/sync"))
            else:
                uploads.submit(_upload, copy.client)
            for number in range(1, batch + 1):
                _wait_until(lambda: google.requests.count(moment) == number)
                if number < batch:
                    earlier, let_go_on = let_go_on, google.hold(moment)
                    earlier.set()
            return let_go_on

        yield begin_import
        google.answer_new_requests()


def _upload(client):
    backup = (BACKUPS / "messages.xml").read_bytes()
    return client.post("/api/upload", files={"file": ("messages.xml", backup)}, data={"file_type": "sms"})


def _answer(response):
    return response.status_code, response.json()


def _another_user(copy):
    account = {"username": "robin", "password": "made-up-password", "role": "user"}
    checked(copy.client.post("/api/user/create", json=account))
    client = httpx.Client(base_url=copy.client.base_url, timeout=30)
    checked(log_in(client, "robin", "made-up-password"))
    return client


def _status(copy):
    return get_json(copy.client, "/api/sync/status")


@pytest.mark.parametrize("kind", ["sync", "upload"])
def test_another_import_has_to_wait(start, web_apps, google, begin, tmp_path, kind):  # noqa: F811
    first, second = web_apps
    let_go_on = begin(kind, first, "saved", 3)
    before = _status(second)
    assert (before["status"], before["error"] or "") == RUNNING
    # Such a small file is read all at once. A sync has the calls to import too
    of_several = {"backup": 1, "backups": 2} if kind == "sync" else {}
    assert before["stats"] == {"processing": "SMS/MMS", "processed": 100} | of_several

    for copy in (first, second):
        assert _answer(copy.client.post("/api/sync")) == BUSY
        assert _answer(_upload(copy.client)) == BUSY
        token = checked(copy.client.post("/api/user/tokens", json={"description": "test"})).json()["token"]
        answer = AiClient(str(copy.client.base_url).rstrip("/"), token).text("trigger_background_sync")
        assert answer.startswith("No sync was started, because another import")

    settings = {"folder_id": "made-up-folder", "sync_schedule": "0 2 * * *"}
    checked(first.client.post("/api/gdrive/settings", json=settings))
    start("worker").worker()
    log = tmp_path / "log.txt"
    _wait_until(lambda: "Skipping the scheduled sync" in log.read_text("utf-8", "replace"))
    assert _status(second) == before

    # It makes no difference to anyone else
    google.answer_new_requests()
    assert import_backup(_another_user(second), "messages.xml")["mms"] == 6

    let_go_on.set()
    _wait_until(lambda: _status(second)["status"] != "running")
    assert second.status() == (SUCCESS if kind == "sync" else ("never", ""))
    assert get_json(second.client, "/api/stats")["total_mms"] == 6
    second.sync(google)
    assert second.end_of_sync() == SUCCESS


@pytest.mark.parametrize(
    ("kind", "moment", "batch", "saved"),
    [("sync", "saving", 4, (11, 4)), ("sync", "saved", 3, (11, 4)), ("upload", "saved", 2, (10, 0))],
)
def test_a_process_that_is_killed_after_some_batches(web_apps, google, begin, kind, moment, batch, saved):  # noqa: F811
    first, second = web_apps
    before = _status(second)
    begin(kind, first, moment, batch)
    assert second.status() == RUNNING
    first.kill()

    # The page doesn't say "running" any more, and there is nothing of a batch that wasn't finished
    if kind == "sync":
        assert second.end_of_sync() == CUT_SHORT
    else:
        assert second.end_of_sync() and _status(second) == before
    stats = get_json(second.client, "/api/stats")
    assert (stats["total_sms"], stats["total_mms"]) == saved

    google.answer_new_requests()
    if kind == "sync":
        second.sync(google)
        assert second.end_of_sync() == SUCCESS
    else:
        rest = import_backup(second.client, "messages.xml")
        assert (rest["sms"], rest["mms"]) == (11 - saved[0], 6 - saved[1])
        assert _status(second) == before
        import_backup(second.client, "calls.xml")

    # The same as for someone whose import wasn't interrupted
    robin = _another_user(second)
    import_backup(robin, "messages.xml")
    import_backup(robin, "calls.xml")
    assert _everything(second.client) == _everything(robin)
