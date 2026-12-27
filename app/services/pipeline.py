"""Ingestion pipeline orchestrator: Google Drive -> XML -> Normalize -> DB."""

import asyncio
import contextlib
import json
import logging
import os
import time
from collections import defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from datetime import datetime, timezone
from typing import Any, BinaryIO, Dict
from xml.etree.ElementTree import ParseError

from sqlalchemy import ColumnElement, and_, or_, select, update

from app.core.config import get_settings
from app.core.database import async_session_maker
from app.core.sync_lock import AlreadyImporting, is_syncing, sync_lock
from app.models.config import AppConfig
from app.services.dedup import add_missing_details, bulk_insert_calls, bulk_insert_mms, bulk_insert_sms, forget_senders
from app.services.gdrive import (
    NO_FOLDER,
    NOT_CONNECTED,
    DriveProblem,
    NeedsSetup,
    download_xml,
    remove_old_downloads,
)
from app.services.groups import names_in_backup
from app.services.normalization import compute_hash, is_group, normalize_caller, normalize_phone, only_sender
from app.services.notifier import notify_in_background, split_addresses
from app.services.xml_parser import parse_calls_xml, parse_sms_mms_xml

logger = logging.getLogger(__name__)

RECONNECTED = "Google Drive was reconnected while this sync was running. Sync again to use the new connection."
ALERT_SENT = " An alert was sent."
INTERRUPTED = (
    "The sync was interrupted before it had finished, for example because the app was restarted or updated. "
    "It is safe to sync again."
)

# An import saves this much at a time. That keeps its use of memory steady, and lets other requests have their turn
# with the database. A single message can be larger.
BATCH_RECORDS = 1000
BATCH_BYTES = 8 * 1024 * 1024
SAVE_PROGRESS_SECONDS = 2  # the page asks this often

RECEIVED = 1  # the msg_box of a message that was received

# In-process sync state per user (for short-lived "running" state tracking)
_last_sync: Dict[str, Dict[str, Any]] = {}
_uploads: Dict[str, Dict[str, Any]] = {}  # the same for uploads, only while they are running

_syncs = set()


class Progress:
    """What the page is told about a running import, and how much it has added so far."""

    def __init__(self, save: Callable[[dict], Awaitable[None]]):
        self.stats = {}
        # Already saved, even if the import fails later. The last two are for messages that were there before
        self.added = {"sms": 0, "mms": 0, "calls": 0, "missing_attachments": 0, "missing_senders": 0}
        self._save = save
        self._saving = asyncio.Lock()
        self._next_save = 0

    async def show(self, **stats) -> None:
        """Replace the stats. Now and then, and when a new step begins, save them for other copies of the app."""
        new_step = stats.keys() != self.stats.keys()
        self.stats.clear()
        self.stats.update(stats)
        if new_step or time.monotonic() >= self._next_save:
            self._next_save = time.monotonic() + SAVE_PROGRESS_SECONDS
            try:
                async with self._saving:  # one at a time, or an older step could be saved last
                    await self._save(self.stats)
            except Exception as error:  # the import itself may still work
                logger.warning(f"The progress of an import couldn't be saved ({type(error).__name__}).")


async def start_sync(user_id: str) -> None:
    """Sync in the background, whatever happens to the request that asked for it.

    Raises AlreadyImporting if the user has another import running.
    """
    async with contextlib.AsyncExitStack() as lock:
        await lock.enter_async_context(sync_lock(user_id))
        task = asyncio.create_task(_sync_and_release(user_id, lock.pop_all()))
    _syncs.add(task)  # asyncio itself doesn't stop a running task from being thrown away
    task.add_done_callback(_syncs.discard)


async def _sync_and_release(user_id: str, lock: contextlib.AsyncExitStack) -> None:
    async with lock:
        await _run_pipeline(user_id, scheduled=False)


async def _load_config(user_id: str) -> AppConfig | None:
    async with async_session_maker() as session:
        stmt = select(AppConfig).where(AppConfig.user_id == user_id).limit(1)
        return (await session.execute(stmt)).scalar_one_or_none()


def _saved_stats(config: AppConfig | None) -> tuple[dict, dict | None]:
    """Return the stats of the last sync, and the status of an upload that is running or was cut short."""
    try:
        stats = json.loads(config.last_sync_stats)
        return stats, stats.pop("upload", None)
    except Exception:
        return {}, None


async def get_sync_status(user_id: str) -> dict:
    """Return the status of the user's running upload, or else of their current or last sync."""
    # Check if running in current process
    if user_id in _uploads:
        return _uploads[user_id].copy()
    user_sync = _last_sync.get(user_id, {})
    if user_sync.get("status") == "running":
        return user_sync.copy()
        
    # Otherwise read from database
    config = await _load_config(user_id)
    stats, upload = _saved_stats(config)
    interrupted = False
    if config and (upload or config.last_sync_status == "running"):
        if await is_syncing(user_id):
            if upload:
                return upload
        elif config.last_sync_status == "running":
            # A sync saves how it ended before it releases its lock. If that still isn't there now, it was cut short.
            # This is only reported and not saved, because last_sync_error says whether an alert was sent.
            started = config.last_sync_time
            config = await _load_config(user_id)
            stats, _ = _saved_stats(config)
            interrupted = bool(config) and config.last_sync_status == "running" and config.last_sync_time == started

    if config:
        return {
            "status": "error" if interrupted else config.last_sync_status or "never",
            "timestamp": config.last_sync_time,
            "error": INTERRUPTED if interrupted else config.last_sync_error,
            "stats": stats
        }

    # Someone who has never saved any settings has no row in the database to keep a status in
    return user_sync or {"status": "never", "timestamp": None, "error": None, "stats": {}}


async def _save_start(user_id: str, started: str) -> None:
    """Make the saved status be about this sync. The time it started tells it apart from other syncs."""
    async with async_session_maker() as session:
        values = {"last_sync_status": "running", "last_sync_time": started, "last_sync_stats": "{}"}
        await session.execute(update(AppConfig).where(AppConfig.user_id == user_id).values(**values))
        await session.commit()


async def _save_progress(user_id: str, started: str, stats: dict) -> None:
    async with async_session_maker() as session:
        await session.execute(
            update(AppConfig)
            # This can arrive late, when the sync has ended or another one has started
            .where(AppConfig.user_id == user_id, AppConfig.last_sync_status == "running", AppConfig.last_sync_time == started)
            .values(last_sync_stats=json.dumps(stats))
        )
        await session.commit()


def _may_save_end(user_id: str, started: str) -> ColumnElement[bool]:
    """Two syncs of a user can overlap if the first one has lost its lock, see sync_lock.py.

    While the one that started last is running, or if it was cut short, the saved status stays about that one.
    """
    return and_(
        AppConfig.user_id == user_id,
        or_(AppConfig.last_sync_status != "running", AppConfig.last_sync_time == started),
    )


async def _save_end(user_id: str, started: str, status: str, error: str, stats: dict = None, sms_mod: str = None, calls_mod: str = None) -> None:
    async with async_session_maker() as session:
        values = {
            "last_sync_status": status,
            "last_sync_time": datetime.now(timezone.utc).isoformat(),
            "last_sync_error": error,
        }
        if stats is not None:
            values["last_sync_stats"] = json.dumps(stats)
        if sms_mod is not None:
            values["last_sms_modified"] = sms_mod
        if calls_mod is not None:
            values["last_calls_modified"] = calls_mod
            
        stmt = update(AppConfig).where(_may_save_end(user_id, started)).values(**values)
        await session.execute(stmt)
        await session.commit()


def _describe(error: Exception) -> str:
    """Say why a sync failed, in words that are the same when it happens again.

    The error's own text is only for the log. It can differ each time, and can contain messages from the backup.
    """
    if isinstance(error, DriveProblem):
        return str(error)
    if isinstance(error, ParseError):
        return (
            "The newest backup can't be read, because it is damaged or incomplete. A part of it may have been "
            "imported. Make a new one on your phone."
        )
    detail = f": {os.strerror(error.errno)}" if isinstance(error, OSError) and error.errno else ""
    return f"Something unexpected went wrong ({type(error).__name__}{detail}). The app's log has the details."


def describe_filled_in(added: dict) -> str:
    """What was added to messages that were already there, or nothing."""
    names = {"missing_attachments": "missing attachment(s)", "missing_senders": "missing sender(s)"}
    return " and ".join(f"{added[key]} {name}" for key, name in names.items() if added[key])


def describe_failed_upload(error: Exception, added: dict) -> str:
    """Say why an upload failed, and what it has added nevertheless."""
    if isinstance(error, ParseError):
        reason = "The file is damaged or incomplete. Make a new backup on your phone, and upload that."
    else:
        reason = f"{_describe(error)} You can upload the file again."
    if not any(added.values()):
        return f"{reason} Nothing new was added this time."
    counts = f"{added['calls']} calls" if added["calls"] else f"{added['sms']} SMS and {added['mms']} MMS"
    if filled_in := describe_filled_in(added):
        counts += f", {filled_in}"
    return f"{reason} The first part of this file was added ({counts}), and won't be stored twice."


async def _save_failure(user_id: str, started: str, connection_id: str | None, reason: str, stats: dict) -> None:
    """Save why a sync failed, and send an alert unless the user has already had one with the same reason.

    `connection_id` is that of the Google login the sync started with. The saved text says whether an alert was sent,
    so a user who turns alerts on later still gets one.
    """
    async with async_session_maker() as session:
        # The update comes first, because it makes other syncs of this user wait here until the commit. The web
        # app and the worker can fail at the same time, and only one of them may send the alert.
        result = await session.execute(
            update(AppConfig)
            .where(_may_save_end(user_id, started))
            .values(
                last_sync_status="error",
                last_sync_time=datetime.now(timezone.utc).isoformat(),
                last_sync_stats=json.dumps(stats),
            )
        )
        if not result.rowcount:
            return  # the user was deleted, or the status is about another sync
        config = (await session.execute(select(AppConfig).where(AppConfig.user_id == user_id))).scalar_one()

        saved, alert = reason, False
        if not config.gdrive_refresh_token or config.gdrive_connection_id != connection_id:
            # The user has disconnected or reconnected since, so this is about a login they no longer use
            saved = RECONNECTED if config.gdrive_refresh_token else NOT_CONNECTED
        elif config.notify_on_failure and split_addresses(config.notification_urls):
            saved = reason + ALERT_SENT
            alert = config.last_sync_error != saved
        config.last_sync_error = saved
        await session.commit()

    if alert:
        _send_failure_alert(config, reason)


def _send_failure_alert(config: AppConfig, reason: str) -> None:
    notify_in_background(
        title="SMS Web Viewer Sync Failed",
        body=f"Sync failed for user {config.user_id}:\n{reason}",
        notification_urls=config.notification_urls,
    )


def make_progress_callback(progress: Progress, file_type: str):
    loop = asyncio.get_running_loop()
    def callback(pct: int):
        asyncio.run_coroutine_threadsafe(progress.show(progress=pct, progress_type=file_type), loop)
    return callback


@contextlib.asynccontextmanager
async def upload_progress(user_id: str) -> AsyncGenerator[Progress, None]:
    """Show that an upload is running until the end of the `with` block. Raises AlreadyImporting if there is another.

    Everything that is saved about the last sync stays as it is. The status of the upload is saved among its stats,
    and only counts while the lock is held. So nothing needs repairing after a restart.
    """
    async with sync_lock(user_id):
        last_sync, _ = _saved_stats(await _load_config(user_id))
        upload = {"status": "running", "timestamp": datetime.now(timezone.utc).isoformat(), "error": None}

        async def save(stats: dict) -> None:
            await _save_stats(user_id, last_sync | {"upload": upload})

        progress = Progress(save)
        upload["stats"] = progress.stats
        _uploads[user_id] = upload
        try:
            yield progress
        finally:
            del _uploads[user_id]
            try:
                await _save_stats(user_id, last_sync)
            except Exception as error:
                logger.warning(f"The end of an upload couldn't be saved ({type(error).__name__}).")


async def _save_stats(user_id: str, stats: dict) -> None:
    async with async_session_maker() as session:
        await session.execute(
            update(AppConfig).where(AppConfig.user_id == user_id).values(last_sync_stats=json.dumps(stats))
        )
        await session.commit()


def _in_batches(records: Iterator[dict]) -> Iterator[list[dict]]:
    batch, size = [], 0
    for record in records:
        full = len(batch) >= BATCH_RECORDS or size >= BATCH_BYTES
        # Pictures without text that someone sends in the same second count as one message with all the pictures.
        # They are saved together, if the backup is sorted by date.
        if full and record["date_ms"] != batch[-1]["date_ms"]:
            yield batch
            batch, size = [], 0
        batch.append(record)
        size += len(record.get("body") or "") + sum(len(part["data"] or "") for part in record.get("_parts", ()))
    if batch:
        yield batch


def _read_messages(xml_file: BinaryIO, user_id: str) -> Iterator[dict]:
    country = get_settings().DEFAULT_COUNTRY_CODE
    for r in parse_sms_mms_xml(xml_file):
        norm = normalize_phone(r["address"], country)
        h = compute_hash(r["date_ms"], norm, r["msg_box"] if "_parts" in r else r["type"], r["body"])
        if is_group(r["address"]) and not is_group(norm) and "," in (r["contact_name"] or ""):
            # One person, who may be listed twice, with a name each time
            r["contact_name"] = names_in_backup(r["address"], r["contact_name"]).get(norm, "(Unknown)")
        if "_parts" in r:
            senders = r.pop("_senders")
            # Other messages were sent by the user, or by the one person that the conversation is with
            in_group = is_group(norm) and r["msg_box"] == RECEIVED
            r["sender"] = only_sender(senders, country) if in_group else None
        yield {**r, "normalized_address": norm, "hash": h, "user_id": user_id}


def _leave_out_doubtful_senders(messages: list[dict], earlier: dict[str, str | None]) -> set[str]:
    """Messages with the same hash are stored as one. If they aren't all from the same person, that one has no sender.

    The senders of the messages in earlier batches are given by hash. Returns the hashes of the doubtful ones.
    """
    senders = defaultdict(set)
    for message in messages:
        senders[message["hash"]] |= {message["sender"], earlier.get(message["hash"], message["sender"])}
    doubtful = {mms_hash for mms_hash, of_message in senders.items() if len(of_message) > 1}
    for message in messages:
        if message["hash"] in doubtful:
            message["sender"] = None
    return doubtful


def _left_out_before(parts: list[dict]) -> list[dict]:
    """The contact cards, calendar items and other files that versions before 2.0 stored without their data."""
    return [part for part in parts if part["data"] and part["content_type"].startswith("text/")]


def _possible_hashes(message: dict, parts: list[dict]) -> list[str]:
    """The hashes that a stored message can have. The upgrade keeps an old one if another message has the new one."""
    if not _left_out_before(parts):
        return [message["hash"]]
    old_body = "\n".join(part["text"] or "" for part in parts if part["content_type"].startswith("text/"))
    old_hash = compute_hash(message["date_ms"], message["normalized_address"], message["msg_box"], old_body)
    return [old_hash, message["hash"]]


def _read_calls(xml_file: BinaryIO, user_id: str) -> Iterator[dict]:
    country = get_settings().DEFAULT_COUNTRY_CODE
    for r in parse_calls_xml(xml_file):
        norm = normalize_caller(r["number"], country)
        h = compute_hash(r["date_ms"], norm, r["type"], r["duration"])
        yield {**r, "normalized_number": norm, "hash": h, "user_id": user_id}


async def _ingest(xml_file: BinaryIO, records: Iterator[dict], save: Callable, progress: Progress, kind: str) -> None:
    """Save the records in batches. If this ends early, what was saved stays, and is skipped the next time."""
    size = xml_file.seek(0, os.SEEK_END)
    xml_file.seek(0)
    batches = _in_batches(records)
    await progress.show(processing=kind, processed=0)
    # Reading a batch takes a while, so it happens in a thread. Others can use the database in the meantime.
    while batch := await asyncio.to_thread(next, batches, None):
        async with async_session_maker() as session:
            added = await save(session, batch)
            await session.commit()
        for name, count in added.items():
            progress.added[name] += count
        await progress.show(processing=kind, processed=xml_file.tell() * 100 // size)


async def ingest_sms_mms_file(xml_file: BinaryIO, user_id: str, progress: Progress) -> tuple[int, int]:
    """Ingest an SMS/MMS XML file and return (sms_count, mms_count)."""
    earlier = {}  # the sender of each MMS in the batches that were saved already, by hash
    filled_in = set()  # the ids of those that were stored without their sender before

    async def save(session, batch):
        sms = [r for r in batch if "_parts" not in r]
        mms = [r for r in batch if "_parts" in r]
        parts = [(r["hash"], r.pop("_parts")) for r in mms]
        doubtful = _leave_out_doubtful_senders(mms, earlier)
        added = {"sms": await bulk_insert_sms(session, sms), "mms": await bulk_insert_mms(session, mms, user_id, parts)}
        messages = [
            (_possible_hashes(message, of_message), message["sender"], of_message)
            for message, (_, of_message) in zip(mms, parts)
        ]
        # Importing a backup again completes messages that were stored by an earlier version
        details = [(hashes, sender, _left_out_before(of_message)) for hashes, sender, of_message in messages]
        if details := [(hashes, sender, some) for hashes, sender, some in details if sender or some]:
            named, added["missing_attachments"] = await add_missing_details(session, user_id, details)
            added["missing_senders"] = len(named)
            filled_in.update(named)
        # A backup that isn't sorted by date can have more pictures of the same message much later. Comparing them
        # with what is stored also adds those that are missing because an earlier import was cut short.
        if again := [message for message in messages if message[0][-1] in earlier]:
            await add_missing_details(session, user_id, again)
        if doubtful:
            unknown = [hashes for hashes, *_ in messages if hashes[-1] in doubtful]
            forgotten = await forget_senders(session, user_id, unknown)
            added["missing_senders"] = added.get("missing_senders", 0) - len(filled_in & forgotten)
            filled_in.difference_update(forgotten)
        earlier.update((message["hash"], message["sender"]) for message in mms)
        return added

    await _ingest(xml_file, _read_messages(xml_file, user_id), save, progress, "SMS/MMS")
    return progress.added["sms"], progress.added["mms"]


async def ingest_calls_file(xml_file: BinaryIO, user_id: str, progress: Progress) -> int:
    """Ingest a Calls XML file and return call_count."""

    async def save(session, batch):
        return {"calls": await bulk_insert_calls(session, batch)}

    await _ingest(xml_file, _read_calls(xml_file, user_id), save, progress, "Calls")
    return progress.added["calls"]


async def run_ingestion_pipeline(user_id: str, scheduled: bool = False) -> None:
    """Execute the full ingestion pipeline for a specific user.

    Scheduled syncs are paused while Google Drive is disconnected, and leave the last status as it was. The same
    goes for one that is due while the user has another import running.
    """
    try:
        async with sync_lock(user_id):
            await _run_pipeline(user_id, scheduled)
    except AlreadyImporting:
        if not scheduled:
            raise
        logger.info(f"Another import of user {user_id} is still running. Skipping the scheduled sync.")


async def _run_pipeline(user_id: str, scheduled: bool) -> None:
    config = await _load_config(user_id)
    connected = bool(config and config.gdrive_refresh_token)
    if scheduled and not connected:
        logger.info(f"Google Drive isn't connected for user {user_id}. Skipping the scheduled sync.")
        return

    remove_old_downloads(user_id)
    started = datetime.now(timezone.utc).isoformat()
    progress = Progress(lambda stats: _save_progress(user_id, started, stats))
    last_error = _last_sync.get(user_id, {}).get("error")
    # Each sync has its own, so that one which overlaps this one can't change it
    sync = _last_sync[user_id] = {"status": "running", "timestamp": started, "error": last_error, "stats": progress.stats}
    try:
        await _save_start(user_id, started)

        if not connected:
            raise NeedsSetup(NOT_CONNECTED)
        if not config.gdrive_sync_folder_id:
            raise NeedsSetup(NO_FOLDER)

        last_sms_modified = config.last_sms_modified
        last_calls_modified = config.last_calls_modified

        # --- SMS/MMS ingestion ---
        try:
            logger.info(f"Checking for new SMS/MMS backup for {user_id}...")
            backup, new_sms_time = await download_xml(is_calls=False, last_modified=last_sms_modified, user_id=user_id, progress_callback=make_progress_callback(progress, "SMS"))
            
            if not backup:
                logger.info("SMS/MMS backup is already up to date.")
            else:
                with backup:
                    await ingest_sms_mms_file(backup, user_id, progress)
                last_sms_modified = new_sms_time
        except FileNotFoundError as e:
            logger.warning(f"Skipping SMS/MMS ingestion: {e}")

        # --- Calls ingestion ---
        try:
            logger.info(f"Checking for new Call log backup for {user_id}...")
            backup, new_calls_time = await download_xml(is_calls=True, last_modified=last_calls_modified, user_id=user_id, progress_callback=make_progress_callback(progress, "Calls"))
            
            if not backup:
                logger.info("Call log backup is already up to date.")
            else:
                with backup:
                    await ingest_calls_file(backup, user_id, progress)
                last_calls_modified = new_calls_time
        except FileNotFoundError as e:
            logger.warning(f"Skipping Calls ingestion: {e}")

        stats = progress.added
        sms_count, mms_count, call_count = stats["sms"], stats["mms"], stats["calls"]
        filled_in = describe_filled_in(stats)
        sync.update({
            "status": "success",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": None,
            "stats": stats,
        })
        
        await _save_end(user_id, started, "success", error="", stats=stats, sms_mod=last_sms_modified, calls_mod=last_calls_modified)

        logger.info(
            f"Pipeline complete for {user_id}: {sms_count} SMS, {mms_count} MMS, {call_count} calls"
            + (f", {filled_in}" if filled_in else "")
        )

        if config.notify_on_success and any(stats.values()):
            completed = f" Added {filled_in} to earlier messages." if filled_in else ""
            notify_in_background(
                title="SMS Web Viewer Sync",
                body=f"Successfully synced {sms_count} SMS, {mms_count} MMS, and {call_count} calls.{completed}",
                notification_urls=config.notification_urls
            )

    except NeedsSetup as e:
        logger.warning(f"Sync stopped for {user_id}: {e}")
        sync.update({
            "status": "error",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": str(e),
            "stats": progress.added if any(progress.added.values()) else {},
        })
        await _save_end(user_id, started, "error", error=str(e), stats=sync["stats"])
    except Exception as e:
        logger.exception(f"Ingestion pipeline failed for {user_id}")
        
        reason = _describe(e)
        repeated = last_error == reason
        sync.update({
            "status": "error",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": reason,
            "stats": progress.added if any(progress.added.values()) else {},
        })
        try:
            connection_id = config.gdrive_connection_id if config else None
            await _save_failure(user_id, started, connection_id, reason, sync["stats"])
        except Exception as saving_error:
            # When the disk is full, for example. Then only this process can remember that it sent an alert.
            logger.error(f"The failed sync of {user_id} couldn't be saved ({type(saving_error).__name__}).")
            if config and config.notify_on_failure and not repeated:
                _send_failure_alert(config, reason)
