"""Google Drive access, with each user's own Google login."""

import asyncio
from collections.abc import Callable
import contextlib
from datetime import datetime, timezone
import http.client
import logging
from pathlib import Path
import socket
import ssl
import tempfile
import time
from typing import Any, BinaryIO

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload
from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.database import async_session_maker
from app.models.config import AppConfig
from app.services.notifier import notify_in_background

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

NOT_CONNECTED = "Google Drive isn't connected. Connect it in Settings."
LOGIN_EXPIRED = "Your Google login has expired or was withdrawn. Reconnect Google Drive in Settings."
NO_FOLDER = "No Google Drive folder is chosen. Choose one in Settings."

NO_CONNECTION = (
    TransportError,
    httplib2.HttpLib2Error,
    http.client.HTTPException,
    ConnectionError,
    TimeoutError,
    socket.gaierror,
    ssl.SSLError,
)


class DriveProblem(Exception):
    """Why Google Drive can't be used, in words for the user.

    The same problem always has the same text, so that it is recognised when it happens again. The text
    never repeats what Google or its library said, which can differ each time.
    """


class NeedsSetup(DriveProblem):
    """The user has to change something in Settings first. This needs no alert, or has already had one."""


def _google_code(error: RefreshError | HttpError) -> str | None:
    """Google's own short name for an error, such as invalid_grant or accessNotConfigured."""
    if isinstance(error, RefreshError):
        answer = error.args[1] if len(error.args) > 1 else None  # missing if Google didn't answer with JSON
        code = answer.get("error") if isinstance(answer, dict) else None
    else:
        details = error.error_details if isinstance(error.error_details, list) else []
        code = next((detail["reason"] for detail in details if isinstance(detail, dict) and "reason" in detail), None)
    return code if isinstance(code, str) else None


def _describe(error: Exception) -> str:
    code = _google_code(error) if isinstance(error, (RefreshError, HttpError)) else None
    if isinstance(error, HttpError):
        advice = (
            "Check in Settings that the chosen folder still exists."
            if error.status_code == 404
            else "The app's log has the details."
        )
        return f"Google Drive answered with error {error.status_code}{f' ({code})' if code else ''}. {advice}"
    if isinstance(error, RefreshError) and code and not error.retryable:
        return (
            f"Google refused to renew the login ({code}). The owner of this app should check GCP_CLIENT_ID and "
            "GCP_CLIENT_SECRET for both the web app and the worker. If they are right, reconnect Google Drive in Settings."
        )
    if isinstance(error, RefreshError):
        return "Google couldn't renew the login because of a problem on its side. Try again later."
    return "Google can't be reached. Check the internet connection of the computer the app runs on."


async def use_drive(user_id: str, work: Callable[[Any], Any]) -> Any:
    """Call `work` with the user's Google Drive, and return what it returns.

    This is the only place that decides what a problem with Google means. `work` runs in a thread, because
    Google's library makes everything else wait until Google has answered. That includes renewing the login,
    which the library does by itself when it is needed.
    """
    async with async_session_maker() as session:
        stmt = select(AppConfig).where(AppConfig.user_id == user_id)
        config = (await session.execute(stmt)).scalar_one_or_none()
    if not config or not config.gdrive_refresh_token:
        raise NeedsSetup(NOT_CONNECTED)

    settings = get_settings()
    expiry = config.gdrive_token_expiry
    creds = Credentials(
        token=config.gdrive_access_token,
        refresh_token=config.gdrive_refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.GCP_CLIENT_ID,
        client_secret=settings.GCP_CLIENT_SECRET,
        scopes=SCOPES,
        # The library wants UTC without a time zone
        expiry=datetime.fromtimestamp(expiry, timezone.utc).replace(tzinfo=None) if expiry else None,
    )
    # The user can disconnect or reconnect while this runs, and then the saved login is no longer this one
    this_login = (AppConfig.user_id == user_id, AppConfig.gdrive_refresh_token == config.gdrive_refresh_token)

    try:
        return await asyncio.to_thread(
            lambda: work(build("drive", "v3", credentials=creds, cache_discovery=False))
        )
    except (RefreshError, HttpError, *NO_CONNECTION) as error:
        # Only this code is about the user's login. Others are about the app's own keys or a problem at Google.
        if isinstance(error, RefreshError) and _google_code(error) == "invalid_grant":
            if await _forget_login(user_id, this_login):
                raise NeedsSetup(LOGIN_EXPIRED) from error
            raise DriveProblem(LOGIN_EXPIRED) from error
        raise DriveProblem(_describe(error)) from error
    finally:
        if creds.token != config.gdrive_access_token:
            await _save_renewed_login(this_login, creds)


async def _forget_login(user_id: str, this_login: tuple) -> bool:
    """Disconnect a login that Google no longer accepts, and alert the user.

    Returns False if there was nothing to do, because the user has already disconnected or reconnected, or
    because another sync has just done this.
    """
    async with async_session_maker() as session:
        forgotten = await session.execute(
            update(AppConfig)
            .where(*this_login)
            .values(gdrive_refresh_token=None, gdrive_access_token=None, gdrive_token_expiry=None)
        )
        if not forgotten.rowcount:
            return False
        config = (await session.execute(select(AppConfig).where(AppConfig.user_id == user_id))).scalar_one()
        await session.commit()

    logger.warning(f"The Google login of user {user_id} has expired or was withdrawn. Disconnected Google Drive.")
    if config.notify_on_failure:
        notify_in_background(
            title="SMS Web Viewer - Action Required",
            body="Your Google login has expired or was withdrawn, so scheduled syncs are paused. "
            "Open SMS Web Viewer and reconnect Google Drive in Settings.",
            notification_urls=config.notification_urls,
        )
    return True


async def _save_renewed_login(this_login: tuple, creds: Credentials) -> None:
    async with async_session_maker() as session:
        expiry = creds.expiry.replace(tzinfo=timezone.utc).timestamp() if creds.expiry else None
        await session.execute(
            update(AppConfig).where(*this_login).values(gdrive_access_token=creds.token, gdrive_token_expiry=expiry)
        )
        await session.commit()


def _resolve_newest_file(service, folder_id: str, is_calls: bool) -> str:
    """Find the newest XML file in the specified folder based on type."""
    query = f"'{folder_id}' in parents and trashed = false"
    
    if is_calls:
        query += " and name contains 'calls'"
    else:
        query += " and name contains 'sms'"

    results = (
        service.files()
        .list(
            q=query,
            fields="files(id, name, modifiedTime)",
            orderBy="modifiedTime desc",
            pageSize=10,
        )
        .execute()
    )
    files = results.get("files", [])

    if not files:
        file_type = "calls" if is_calls else "sms"
        raise FileNotFoundError(
            f"No {file_type} XML files found in the configured Google Drive folder."
        )

    selected = files[0]
    mod_time = selected.get("modifiedTime", "")
    logger.info(
        f"Resolved newest file: '{selected['name']}' "
        f"(id={selected['id']}, modified={mod_time})"
    )
    return selected["id"], mod_time


def _download_file(service, file_id: str, progress_callback=None) -> BinaryIO:
    """Download a file from Google Drive to a temporary file, and return that.

    It has no name on the disk, and is gone when it is closed or when the app ends for any reason.
    """
    request = service.files().get_media(fileId=file_id)
    fh = tempfile.TemporaryFile()
    try:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            status, done = downloader.next_chunk()
            if status:
                pct = int(status.progress() * 100)
                if progress_callback:
                    progress_callback(pct)
        fh.seek(0)
    except BaseException:
        fh.close()
        raise
    logger.info("Downloaded the backup")
    return fh


def remove_old_downloads(user_id: str) -> None:
    """Remove what earlier versions left behind when a sync of this user failed or was cut short.

    They downloaded to these files. One that changed today is left alone, because an earlier version of the
    app or worker could still be using it.
    """
    for kind in ("sms", "calls"):
        path = Path(f"/tmp/{user_id}_{kind}_backup.xml")
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > 24 * 60 * 60:
                path.unlink()


async def download_xml(is_calls: bool = False, last_modified: str | None = None, user_id: str = None, progress_callback=None) -> tuple[BinaryIO | None, str | None]:
    """Download the newest XML backup file from the configured Google Drive folder.

    Args:
        is_calls: If True, look for calls backup; otherwise SMS/MMS.
        last_modified: The last known modifiedTime to check against.
        user_id: The ID of the user requesting the download.
        progress_callback: Optional function to call with download percentage.

    Returns:
        Tuple of (the downloaded XML file, to be closed by the caller, or None if skipped, new modifiedTime)
    """
    if not user_id:
        raise ValueError("user_id must be provided for download_xml")

    async with async_session_maker() as session:
        stmt = select(AppConfig).where(AppConfig.user_id == user_id)
        config = (await session.execute(stmt)).scalar_one_or_none()
        if not config or not config.gdrive_sync_folder_id:
            raise NeedsSetup(NO_FOLDER)
        folder_id = config.gdrive_sync_folder_id

    def _sync_download(service):
        resolved_id, mod_time = _resolve_newest_file(service, folder_id, is_calls)
        
        if last_modified and mod_time and mod_time <= last_modified:
            logger.info(f"File hasn't changed since {last_modified}. Skipping download.")
            return None, mod_time
            
        return _download_file(service, resolved_id, progress_callback), mod_time

    return await use_drive(user_id, _sync_download)
