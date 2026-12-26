"""Ingestion pipeline orchestrator: Google Drive -> XML -> Normalize -> DB."""

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Dict
from xml.etree.ElementTree import ParseError

from sqlalchemy import ColumnElement, and_, or_, select, update

from app.core.config import get_settings
from app.core.database import async_session_maker
from app.core.sync_lock import is_syncing, sync_lock
from app.models.config import AppConfig
from app.services.dedup import bulk_insert_calls, bulk_insert_mms, bulk_insert_sms
from app.services.gdrive import (
    NO_FOLDER,
    NOT_CONNECTED,
    DriveProblem,
    NeedsSetup,
    download_xml,
    remove_old_downloads,
)
from app.services.normalization import compute_hash, normalize_phone
from app.services.notifier import notify_in_background, split_addresses
from app.services.xml_parser import parse_calls_xml, parse_sms_mms_xml

logger = logging.getLogger(__name__)

RECONNECTED = "Google Drive was reconnected while this sync was running. Sync again to use the new connection."
ALERT_SENT = " An alert was sent."
INTERRUPTED = (
    "The sync was interrupted before it had finished, for example because the app was restarted or updated. "
    "It is safe to sync again."
)

# In-process sync state per user (for short-lived "running" state tracking)
_last_sync: Dict[str, Dict[str, Any]] = {}

_syncs = set()


def start_sync(user_id: str) -> None:
    """Sync in the background, whatever happens to the request that asked for it."""
    task = asyncio.create_task(run_ingestion_pipeline(user_id))
    _syncs.add(task)  # asyncio itself doesn't stop a running task from being thrown away
    task.add_done_callback(_syncs.discard)


async def _load_config(user_id: str) -> AppConfig | None:
    async with async_session_maker() as session:
        stmt = select(AppConfig).where(AppConfig.user_id == user_id).limit(1)
        return (await session.execute(stmt)).scalar_one_or_none()


async def get_sync_status(user_id: str) -> dict:
    """Return the current sync status for a user."""
    # Check if running in current process
    user_sync = _last_sync.get(user_id, {})
    if user_sync.get("status") == "running":
        return user_sync.copy()
        
    # Otherwise read from database
    config = await _load_config(user_id)
    interrupted = False
    if config and config.last_sync_status == "running" and not await is_syncing(user_id):
        # A sync saves how it ended before it releases its lock. If that still isn't there now, it was cut short.
        # This is only reported and not saved, because last_sync_error says whether an alert was sent.
        started = config.last_sync_time
        config = await _load_config(user_id)
        interrupted = bool(config) and config.last_sync_status == "running" and config.last_sync_time == started

    if config:
        stats = {}
        if config.last_sync_stats:
            try:
                stats = json.loads(config.last_sync_stats)
            except Exception:
                pass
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
    """Two syncs of a user can overlap, for example Sync Now and the worker's.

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
        return "The newest backup can't be read, because it is damaged or incomplete. Make a new one on your phone."
    detail = f": {os.strerror(error.errno)}" if isinstance(error, OSError) and error.errno else ""
    return f"Something unexpected went wrong ({type(error).__name__}{detail}). The app's log has the details."


async def _save_failure(user_id: str, started: str, login: str, reason: str) -> None:
    """Save why a sync failed, and send an alert unless the user has already had one with the same reason.

    `login` is the Google login the sync started with. The saved text says whether an alert was sent, so a user
    who turns alerts on later still gets one.
    """
    async with async_session_maker() as session:
        # The update comes first, because it makes other syncs of this user wait here until the commit. The web
        # app and the worker can fail at the same time, and only one of them may send the alert.
        result = await session.execute(
            update(AppConfig)
            .where(_may_save_end(user_id, started))
            .values(last_sync_status="error", last_sync_time=datetime.now(timezone.utc).isoformat())
        )
        if not result.rowcount:
            return  # the user was deleted, or the status is about another sync
        config = (await session.execute(select(AppConfig).where(AppConfig.user_id == user_id))).scalar_one()

        saved, alert = reason, False
        if config.gdrive_refresh_token != login:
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


def make_progress_callback(u_id: str, started: str, stats: dict, file_type: str):
    loop = asyncio.get_running_loop()
    def callback(pct: int):
        stats["progress"] = pct
        stats["progress_type"] = file_type
        
        # Flush progress to DB so the web container can read it
        asyncio.run_coroutine_threadsafe(_save_progress(u_id, started, stats), loop)
    return callback


async def ingest_sms_mms_file(xml_path: Path | BinaryIO, user_id: str) -> tuple[int, int]:
    """Ingest a local SMS/MMS XML file and return (sms_count, mms_count)."""
    settings = get_settings()
    country = settings.DEFAULT_COUNTRY_CODE
    sms_raw, mms_raw = await asyncio.to_thread(parse_sms_mms_xml, xml_path)

    # Normalize + hash SMS
    sms_records = []
    for r in sms_raw:
        norm = normalize_phone(r["address"], country)
        h = compute_hash(str(r["date_ms"]), norm, str(r["type"]), r.get("body", ""))
        sms_records.append({**r, "normalized_address": norm, "hash": h, "user_id": user_id})

    # Normalize + hash MMS
    mms_records = []
    mms_parts_map: list[tuple[str, list[dict]]] = []
    for r in mms_raw:
        norm = normalize_phone(r["address"], country)
        h = compute_hash(str(r["date_ms"]), norm, str(r["msg_box"]), r.get("body", ""))
        parts = r.pop("_parts", [])
        mms_records.append({**r, "normalized_address": norm, "hash": h, "user_id": user_id})
        mms_parts_map.append((h, parts))

    async with async_session_maker() as session:
        sms_count = await bulk_insert_sms(session, sms_records)
        mms_count = await bulk_insert_mms(session, mms_records, user_id, mms_parts_map)
        await session.commit()

    return sms_count, mms_count


async def ingest_calls_file(xml_path: Path | BinaryIO, user_id: str) -> int:
    """Ingest a local Calls XML file and return call_count."""
    settings = get_settings()
    country = settings.DEFAULT_COUNTRY_CODE
    calls_raw = await asyncio.to_thread(parse_calls_xml, xml_path)

    call_records = []
    for r in calls_raw:
        norm = normalize_phone(r["number"], country)
        h = compute_hash(str(r["date_ms"]), norm, str(r["type"]), str(r["duration"]))
        call_records.append({**r, "normalized_number": norm, "hash": h, "user_id": user_id})

    async with async_session_maker() as session:
        call_count = await bulk_insert_calls(session, call_records)
        await session.commit()

    return call_count


async def run_ingestion_pipeline(user_id: str, scheduled: bool = False) -> None:
    """Execute the full ingestion pipeline for a specific user.

    Scheduled syncs are paused while Google Drive is disconnected, and leave the last status as it was.
    """
    async with sync_lock(user_id):
        await _run_pipeline(user_id, scheduled)


async def _run_pipeline(user_id: str, scheduled: bool) -> None:
    config = await _load_config(user_id)
    connected = bool(config and config.gdrive_refresh_token)
    if scheduled and not connected:
        logger.info(f"Google Drive isn't connected for user {user_id}. Skipping the scheduled sync.")
        return

    remove_old_downloads(user_id)
    started = datetime.now(timezone.utc).isoformat()
    stats = {}
    last_error = _last_sync.get(user_id, {}).get("error")
    # Each sync has its own, so that one which overlaps this one can't change it
    sync = _last_sync[user_id] = {"status": "running", "timestamp": started, "error": last_error, "stats": stats}
    try:
        await _save_start(user_id, started)

        if not connected:
            raise NeedsSetup(NOT_CONNECTED)
        if not config.gdrive_sync_folder_id:
            raise NeedsSetup(NO_FOLDER)

        last_sms_modified = config.last_sms_modified
        last_calls_modified = config.last_calls_modified
        sms_count = mms_count = call_count = 0

        # --- SMS/MMS ingestion ---
        try:
            logger.info(f"Checking for new SMS/MMS backup for {user_id}...")
            backup, new_sms_time = await download_xml(is_calls=False, last_modified=last_sms_modified, user_id=user_id, progress_callback=make_progress_callback(user_id, started, stats, "SMS"))
            
            if not backup:
                logger.info("SMS/MMS backup is already up to date.")
            else:
                with backup:
                    stats["processing"] = "SMS/MMS"
                    await _save_progress(user_id, started, stats)
                    sms_count, mms_count = await ingest_sms_mms_file(backup, user_id)
                last_sms_modified = new_sms_time
        except FileNotFoundError as e:
            logger.warning(f"Skipping SMS/MMS ingestion: {e}")

        # --- Calls ingestion ---
        try:
            logger.info(f"Checking for new Call log backup for {user_id}...")
            backup, new_calls_time = await download_xml(is_calls=True, last_modified=last_calls_modified, user_id=user_id, progress_callback=make_progress_callback(user_id, started, stats, "Calls"))
            
            if not backup:
                logger.info("Call log backup is already up to date.")
            else:
                with backup:
                    stats["processing"] = "Calls"
                    await _save_progress(user_id, started, stats)
                    call_count = await ingest_calls_file(backup, user_id)
                last_calls_modified = new_calls_time
        except FileNotFoundError as e:
            logger.warning(f"Skipping Calls ingestion: {e}")

        stats = {"sms": sms_count, "mms": mms_count, "calls": call_count}
        sync.update({
            "status": "success",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": None,
            "stats": stats,
        })
        
        await _save_end(user_id, started, "success", error="", stats=stats, sms_mod=last_sms_modified, calls_mod=last_calls_modified)

        logger.info(f"Pipeline complete for {user_id}: {sms_count} SMS, {mms_count} MMS, {call_count} calls")

        if config.notify_on_success and (sms_count > 0 or mms_count > 0 or call_count > 0):
            notify_in_background(
                title="SMS Web Viewer Sync",
                body=f"Successfully synced {sms_count} SMS, {mms_count} MMS, and {call_count} calls.",
                notification_urls=config.notification_urls
            )

    except NeedsSetup as e:
        logger.warning(f"Sync stopped for {user_id}: {e}")
        sync.update({
            "status": "error",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": str(e),
        })
        await _save_end(user_id, started, "error", error=str(e))
    except Exception as e:
        logger.exception(f"Ingestion pipeline failed for {user_id}: {e}")
        
        reason = _describe(e)
        repeated = last_error == reason
        sync.update({
            "status": "error",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": reason,
        })
        try:
            await _save_failure(user_id, started, config.gdrive_refresh_token if config else None, reason)
        except Exception as saving_error:
            # When the disk is full, for example. Then only this process can remember that it sent an alert.
            logger.error(f"The failed sync of {user_id} couldn't be saved ({type(saving_error).__name__}).")
            if config and config.notify_on_failure and not repeated:
                _send_failure_alert(config, reason)
