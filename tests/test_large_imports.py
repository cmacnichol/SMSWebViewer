"""Imports that are saved in several batches: what others notice of them, how much memory they take, how they fail.

test_one_import_at_a_time.py covers imports that are cut short because their process was killed.
"""

import base64
import json
import threading
import time
import tracemalloc
import xml.etree.ElementTree as ET

import httpx
import pytest
from sqlalchemy import event, select, update

from app.core.database import async_session_maker, engine
from app.models import AppConfig, MMSPart
from app.services import pipeline
from tests.support import ADA, checked, get_json
from tests.test_drive_connection import SERVER_ERROR, _sync, alerts, user  # noqa: F401
from tests.test_interrupted_syncs import start, temporary_folder  # noqa: F401

HALF_A_SECOND = 0.5


def _texts(count, first=0):
    """A backup with this many texts of Ada, one per minute."""
    texts = (
        f'<sms address="{ADA}" date="{1500000000000 + n * 60000}" type="1" body="Made-up text {n}" />'
        for n in range(first, first + count)
    )
    return f"<smses>{''.join(texts)}</smses>".encode()


def _pictures(*messages):
    """A backup of picture messages without text from Ada, each given as (second, the content of its picture)."""
    backup = ET.Element("smses")
    for second, picture in messages:
        mms = ET.SubElement(backup, "mms", address=ADA, msg_box="1", date=str(1710000000000 + second * 1000))
        ET.SubElement(mms, "part", ct="image/png", name="made-up.png", data=base64.b64encode(picture).decode())
    return ET.tostring(backup)


def _upload(client, backup, file_type="sms", **options):
    files = {"file": ("made-up.xml", backup, "text/xml")}
    return client.post("/api/upload", files=files, data={"file_type": file_type}, **options)


def _saved_pictures(client):
    """The pictures of each message in Ada's conversation."""
    return [
        [client.get(f"/api/mms/{message['id']}/media/{part['id']}").content for part in message["media_parts"]]
        for message in get_json(client, f"/api/conversations/{ADA}")
    ]


def _status(client):
    return get_json(client, "/api/sync/status")


@pytest.fixture
def small_batches(monkeypatch):
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 5)


@pytest.fixture
def batches(monkeypatch):
    """After each batch, how many messages have been added, and the percentage that the page shows."""
    show, seen = pipeline.Progress.show, []

    async def record(self, **stats):
        await show(self, **stats)
        if stats.get("processed"):
            seen.append((sum(self.added.values()), stats["processed"]))

    monkeypatch.setattr(pipeline.Progress, "show", record)
    return seen


# ---- Others meanwhile


def _slowest_health_check(url, importing):
    slowest, answers = 0, 0
    with httpx.Client(base_url=url, timeout=60) as client:
        while importing.is_set():
            started = time.monotonic()
            checked(client.get("/health"))
            slowest = max(slowest, time.monotonic() - started)
            answers += 1
            time.sleep(0.01)
    assert answers > 20, "the import was too quick to say anything"
    return slowest


def test_others_can_use_the_app_during_a_large_import(start):  # noqa: F811
    """Something else on this computer can slow down a single attempt, so it only fails if all of them are slow."""
    first, second = [copy.web_app() for copy in (start("web"), start("web"))]
    slowest = []
    for attempt in range(3):
        importing = threading.Event()
        importing.set()
        results = []

        def check(copy):
            results.append(_slowest_health_check(copy.client.base_url, importing))

        checks = [threading.Thread(target=check, args=[copy]) for copy in (first, second)]
        with httpx.Client(base_url=first.client.base_url, cookies=first.client.cookies, timeout=300) as client:
            answer = []
            backup = _texts(60_000, first=attempt * 60_000)
            upload = threading.Thread(target=lambda: answer.append(_upload(client, backup)))
            for thread in (*checks, upload):
                thread.start()
            try:
                if not attempt:
                    third = start("web").web_app()  # starting needs the database too
                    checked(third.client.get("/api/contacts"))
                while upload.is_alive():
                    settings = {"folder_id": "made-up-folder"}
                    checked(second.client.post("/api/gdrive/settings", json=settings, timeout=60))
                    checked(second.client.get("/api/stats", timeout=60))
                    time.sleep(0.05)
            finally:
                upload.join()
                importing.clear()
                for thread in checks:
                    thread.join()
        assert checked(answer[0]).json()["sms"] == 60_000
        assert len(results) == 2
        slowest.append(max(results))
        if slowest[-1] < HALF_A_SECOND:
            break
    print(f"The slowest answers of the health check: {slowest}")
    assert min(slowest) < HALF_A_SECOND


# ---- Batches


@pytest.mark.parametrize("kind", ["texts", "pictures"])
def test_memory_does_not_grow_with_the_backup(admin, monkeypatch, tmp_path, kind):
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 500)
    monkeypatch.setattr(pipeline, "BATCH_BYTES", 500_000)
    picture = bytes(range(256)) * 400  # 100 KB
    first = 0

    def most_memory(batches):
        """Import a backup of this many batches, and return how much memory was in use at most."""
        nonlocal first
        count = batches * (500 if kind == "texts" else 5)
        content = _texts(count, first) if kind == "texts" else _pictures(*[(first + n, picture) for n in range(count)])
        first += count
        (tmp_path / "backup.xml").write_bytes(content)
        del content
        with open(tmp_path / "backup.xml", "rb") as backup:
            tracemalloc.start()
            try:
                answer = checked(_upload(admin, backup, timeout=300)).json()
                assert answer["sms"] + answer["mms"] == count
                return tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()

    most_memory(2)  # so that everything that is only loaded once is there
    small, large = most_memory(4), most_memory(40)
    assert large < small * 1.5


def test_batches_are_limited_in_number_and_size(admin, monkeypatch, batches):
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 1000)
    monkeypatch.setattr(pipeline, "BATCH_BYTES", 100_000)
    assert _upload(admin, _texts(2500)).json()["sms"] == 2500
    assert [count for count, _ in batches] == [1000, 2000, 2500]
    percentages = [percentage for _, percentage in batches]
    assert percentages == sorted(percentages)
    assert 30 < percentages[0] < 60 and percentages[-1] == 100

    batches.clear()
    pictures = [bytes([n]) * size for n, size in enumerate([40_000, 40_000, 40_000, 200_000, 10, 10])]
    assert _upload(admin, _pictures(*enumerate(pictures))).json()["mms"] == 6
    assert [count for count, _ in batches] == [3, 4, 6]
    assert _saved_pictures(admin)[-6:] == [[picture] for picture in pictures]


@pytest.mark.usefixtures("small_batches")
def test_messages_with_the_same_time_keep_their_order(admin):
    """Also in a backup that begins with the newest message."""
    names = [[f"{time}-{n}" for n in range(3)] for time in range(200)]
    backup = ET.Element("smses")
    for minute in reversed(range(200)):
        for name in names[minute]:
            ET.SubElement(backup, "sms", address=ADA, date=str(1500000000000 + minute * 60000), type="1", body=name)
    assert _upload(admin, ET.tostring(backup)).json()["sms"] == 600

    in_order = [name for minute in names for name in minute]
    assert [message["body"] for message in get_json(admin, f"/api/conversations/{ADA}")] == in_order
    exported = get_json(admin, f"/api/export/json/{ADA}")
    assert [message["body"] for message in exported] == in_order


SAME_SECOND = [(0, b"a"), (1, b"b"), (2, b"c"), (3, b"d"), (4, b"e"), (4, b"f"), (4, b"g"), (5, b"h")]
TOGETHER = [[b"a"], [b"b"], [b"c"], [b"d"], [b"e", b"f", b"g"], [b"h"]]


@pytest.mark.usefixtures("small_batches")
def test_pictures_of_the_same_second_stay_together(admin, batches):
    """The app can't tell messages without text apart if they were sent in the same second, and stores them as one."""
    assert _upload(admin, _pictures(*SAME_SECOND)).json()["mms"] == 6
    assert [count for count, _ in batches] == [5, 6]
    assert _saved_pictures(admin) == TOGETHER
    assert _upload(admin, _pictures(*SAME_SECOND)).json()["mms"] == 0
    assert _saved_pictures(admin) == TOGETHER


@pytest.mark.usefixtures("small_batches")
@pytest.mark.parametrize("cut_short", [False, True])
def test_pictures_of_the_same_second_in_a_backup_that_is_not_sorted(admin, cut_short):
    """The first picture is saved long before the others are read. One of those is the first picture again."""
    others = [(second, bytes([second])) for second in range(1, 13)]
    backup = _pictures((0, b"first"), *others, (0, b"second"), (0, b"first"), (13, b"last"), (0, b"third"))
    if cut_short:
        assert _upload(admin, _cut_off(backup, 7)).status_code == 500
        assert _saved_pictures(admin)[0] == [b"first"]
    expected = [[b"first", b"second", b"third"], *([picture] for _, picture in others), [b"last"]]
    for new in (9 if cut_short else 14, 0):
        assert _upload(admin, backup).json()["mms"] == new
        assert _saved_pictures(admin) == expected


def test_the_pictures_of_a_message_keep_their_order(admin, live_app):
    """PostgreSQL gives out rows as they are placed in its files. A row that is changed moves to another place."""
    assert _upload(admin, _pictures(*SAME_SECOND)).json()["mms"] == 6

    async def move_first_picture():
        async with engine.begin() as connection:
            await connection.execute(update(MMSPart).where(MMSPart.data == b"e").values(name="moved.png"))

    live_app.run(move_first_picture())
    assert _saved_pictures(admin) == TOGETHER


def test_progress_is_rarely_saved(admin, monkeypatch, batches):
    monkeypatch.setattr(pipeline, "BATCH_RECORDS", 5)
    monkeypatch.setattr(pipeline, "SAVE_PROGRESS_SECONDS", 3600)
    saved = []

    def record(connection, cursor, statement, *_):
        if statement.startswith("UPDATE app_config"):
            saved.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        checked(_upload(admin, _texts(500)))
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert len(batches) == 100
    assert len(saved) == 3  # when it begins to arrive, when it is read, and at the end


# ---- Damaged files


def _cut_off(backup, messages):
    """The backup up to the middle of the message after this many."""
    position = 0
    for _ in range(messages + 1):
        position = backup.index(b"<mms", position + 1)
    return backup[: position + 50]


@pytest.mark.usefixtures("small_batches")
def test_a_damaged_upload_can_be_replaced(admin):
    pictures = [bytes([n]) for n in range(20)]
    whole = _pictures(*enumerate(pictures))
    reason = "The file is damaged or incomplete. Make a new backup on your phone, and upload that. "

    # Two batches of five are saved. The third one could lack pictures of its last second, so nothing of it is
    response = _upload(admin, _cut_off(whole, 13))
    added = "The first part of this file was added (0 SMS and 10 MMS), and won't be stored twice."
    assert (response.status_code, response.json()["detail"]) == (500, reason + added)
    assert _saved_pictures(admin) == [[picture] for picture in pictures[:10]]

    assert _upload(admin, _cut_off(whole, 13)).json()["detail"] == f"{reason}Nothing new was added this time."
    assert _upload(admin, whole).json()["mms"] == 10
    assert _saved_pictures(admin) == [[picture] for picture in pictures]


def test_a_failure_does_not_repeat_what_is_in_the_backup(admin, monkeypatch):
    async def fail(*_):
        raise ValueError("Dear Ada")

    monkeypatch.setattr(pipeline, "bulk_insert_sms", fail)
    response = _upload(admin, _texts(1))
    assert response.status_code == 500
    assert response.json()["detail"].startswith("Something unexpected went wrong (ValueError).")
    assert "Dear" not in response.text


@pytest.mark.usefixtures("small_batches")
def test_a_damaged_backup_on_drive_can_be_replaced(live_app, user, google, monkeypatch, tmp_path):  # noqa: F811
    """The page shows how much was added before the damage."""
    whole = _pictures(*[(n, bytes([n])) for n in range(20)])
    monkeypatch.setattr("tests.support.BACKUPS", tmp_path)
    (tmp_path / "calls.xml").write_text("<calls />")
    counts = []
    for backup in (_cut_off(whole, 13), whole, whole):
        (tmp_path / "messages.xml").write_bytes(backup)
        _sync(live_app, user)
        status = _status(user)
        counts.append((status["status"], status["stats"].get("mms")))
    assert counts == [("error", 10), ("success", 10), ("success", 0)]
    assert _saved_pictures(user) == [[bytes([n])] for n in range(20)]


# ---- What is saved about syncs


async def _settings(user_id):
    async with async_session_maker() as session:
        row = (await session.execute(select(AppConfig.__table__).where(AppConfig.user_id == user_id))).one()
        return row._asdict()


@pytest.mark.parametrize("last_sync", ["failed", "succeeded", "cut short"])
def test_an_upload_leaves_the_last_sync_alone(live_app, user, google, alerts, last_sync):  # noqa: F811
    user_id = get_json(user, "/api/user/me")["id"]
    assert _sync(live_app, user)[0] == "success"
    google.drive_error = SERVER_ERROR if last_sync == "failed" else None
    failed = _sync(live_app, user)
    if last_sync == "cut short":
        live_app.run(_cut_short(user_id))
    settings, status = live_app.run(_settings(user_id)), _status(user)
    # Earlier versions of the app save other stats, but they mean the same
    settings["last_sync_stats"] = json.loads(settings["last_sync_stats"])

    for backup in (_texts(3), b"<smses><sms", _texts(3)):
        _upload(user, backup)
        now = live_app.run(_settings(user_id))
        now["last_sync_stats"] = json.loads(now["last_sync_stats"])
        assert (now, _status(user)) == (settings, status)

    if last_sync == "failed":
        assert _sync(live_app, user) == failed
        assert len(alerts) == 1


async def _cut_short(user_id):
    async with async_session_maker() as session:
        config = (await session.execute(select(AppConfig).where(AppConfig.user_id == user_id))).scalar_one()
        config.last_sync_status, config.last_sync_stats = "running", '{"processing": "SMS/MMS", "processed": 40}'
        await session.commit()


async def _leave_behind_an_upload(user_id):
    """What an upload has saved if its process is killed."""
    async with async_session_maker() as session:
        config = (await session.execute(select(AppConfig).where(AppConfig.user_id == user_id))).scalar_one()
        upload = {"status": "running", "timestamp": "2024-01-01T00:00:00+00:00", "error": None, "stats": {"uploading": 5}}
        config.last_sync_stats = json.dumps(json.loads(config.last_sync_stats) | {"upload": upload})
        await session.commit()


def test_an_upload_that_was_cut_short_leaves_the_last_sync_alone(live_app, user, google):  # noqa: F811
    assert _sync(live_app, user)[0] == "success"
    user_id = get_json(user, "/api/user/me")["id"]
    before = live_app.run(_settings(user_id)), _status(user)
    live_app.run(_leave_behind_an_upload(user_id))
    pipeline._last_sync.clear()  # as in another process
    assert _status(user) == before[1]
    _upload(user, _texts(3))
    assert (live_app.run(_settings(user_id)), _status(user)) == before
