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
from typing import Any, BinaryIO, NamedTuple
from urllib.parse import urlencode
from xml.etree.ElementTree import ParseError

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload
from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.database import async_session_maker
from app.core.encryption import NoSecretKey, OtherSecretKey, decrypt, encrypt
from app.models.config import AppConfig
from app.services.notifier import notify_in_background
from app.services.xml_parser import backup_kind

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

NOT_CONNECTED = "Google Drive isn't connected. Connect it in Settings."
LOGIN_EXPIRED = "Your Google login has expired or was withdrawn. Reconnect Google Drive in Settings."
NO_FOLDER = "No Google Drive folder is chosen. Choose one in Settings."
# {} is what secret_key_problem() says. Either the web app or the worker can have the problem, and the page shows both
NO_KEY = (
    "The saved Google Drive connection can't be used, because SECRET_KEY {}. The web app and the worker, which runs "
    "scheduled syncs, both need the same private SECRET_KEY. Set it for both and start them again. Then the connection "
    "works again. The README explains how to create a key."
)
OTHER_KEY = (
    "The saved Google Drive connection can't be read, because SECRET_KEY has changed. Reconnect Google Drive in "
    "Settings. If only scheduled syncs fail, give the worker the same SECRET_KEY as the web app instead."
)

REVOKE_SECONDS = 10

NO_CONNECTION = (
    TransportError,
    httplib2.HttpLib2Error,
    http.client.HTTPException,
    ConnectionError,
    TimeoutError,
    socket.gaierror,
    ssl.SSLError,
)

# Google's names for reasons to refuse a request that apply to all files
NOT_ABOUT_THE_FILE = {
    "accessNotConfigured",
    "dailyLimitExceeded",
    "domainPolicy",
    "insufficientPermissions",
    "rateLimitExceeded",
    "userRateLimitExceeded",
}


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


def _answer(error: HttpError) -> str:
    code = _google_code(error)
    return f"Google Drive answered with error {error.status_code}{f' ({code})' if code else ''}"


def _describe(error: Exception) -> str:
    code = _google_code(error) if isinstance(error, RefreshError) else None
    if isinstance(error, HttpError):
        advice = (
            "Check in Settings that the chosen folder still exists."
            if error.status_code == 404
            else "The app's log has the details."
        )
        return f"{_answer(error)}. {advice}"
    if isinstance(error, RefreshError) and code and not error.retryable:
        return (
            f"Google refused to renew the login ({code}). The owner of this app should check GCP_CLIENT_ID and "
            "GCP_CLIENT_SECRET for both the web app and the worker. If they are right, reconnect Google Drive in Settings."
        )
    if isinstance(error, RefreshError):
        return "Google couldn't renew the login because of a problem on its side. Try again later."
    return "Google can't be reached. Check the internet connection of the computer the app runs on."


def read_login(config: AppConfig) -> tuple[str, str | None]:
    """Return the saved refresh token and access token of a user who has connected Google Drive.

    A DriveProblem says why they can't be read. They stay saved then, because setting the right key makes them work.
    """
    try:
        refresh_token = decrypt(config.gdrive_refresh_token)
    except NoSecretKey as problem:
        raise DriveProblem(NO_KEY.format(problem)) from None
    except OtherSecretKey:
        raise DriveProblem(OTHER_KEY) from None
    try:
        access_token = decrypt(config.gdrive_access_token) if config.gdrive_access_token else None
    except OtherSecretKey:
        access_token = None  # Google gives us a new one
    return refresh_token, access_token


async def withdraw_access(token: str) -> bool:
    """Ask Google to end this app's access to the user's Google account. Returns whether that has happened."""

    def ask():
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        body = urlencode({"token": token}).encode()
        return Request()("https://oauth2.googleapis.com/revoke", "POST", body, form, timeout=REVOKE_SECONDS)

    try:
        # Looking up the address and a slow answer can both take longer than the library's own limit
        answer = await asyncio.wait_for(asyncio.to_thread(ask), REVOKE_SECONDS)
    except (TransportError, TimeoutError):
        logger.warning("Google couldn't be reached to withdraw the app's access.")
        return False
    if answer.status == 200 or (answer.status == 400 and b"invalid_token" in answer.data):  # it had ended before
        return True
    logger.warning(f"Google didn't withdraw the app's access. It answered with error {answer.status}.")
    return False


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
    refresh_token, access_token = read_login(config)

    settings = get_settings()
    expiry = config.gdrive_token_expiry
    creds = Credentials(
        token=access_token,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.GCP_CLIENT_ID,
        client_secret=settings.GCP_CLIENT_SECRET,
        scopes=SCOPES,
        # The library wants UTC without a time zone
        expiry=datetime.fromtimestamp(expiry, timezone.utc).replace(tzinfo=None) if expiry else None,
    )
    # The user can disconnect or reconnect while this runs, and then the saved login is no longer this one. Its text
    # doesn't tell, because the web app may encrypt it in the meantime.
    this_login = (
        AppConfig.user_id == user_id,
        AppConfig.gdrive_refresh_token.is_not(None),
        AppConfig.gdrive_connection_id == config.gdrive_connection_id,
    )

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
        if creds.token != access_token:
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
            update(AppConfig)
            .where(*this_login)
            .values(gdrive_access_token=encrypt(creds.token), gdrive_token_expiry=expiry)
        )
        await session.commit()


class ListedFile(NamedTuple):
    id: str
    name: str
    kind: str  # "sms" or "calls", with which a word in its name begins
    is_document: bool  # made with Google's own apps, so there is no file to download
    modified: str


def list_files(service, folder_id: str, kind: str) -> list[ListedFile]:
    """All files in the folder that have a word in their name that begins with "sms" or "calls"."""
    files, page = {}, None
    while True:
        answer = (
            service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed = false and name contains '{kind}'",
                fields="nextPageToken, files(id, name, mimeType, modifiedTime)",
                orderBy="modifiedTime",
                pageSize=1000,
                pageToken=page,
            )
            .execute()
        )
        for file in answer.get("files", []):
            google_type = file.get("mimeType", "").partition("application/vnd.google-apps.")[2]
            if google_type != "folder":
                # A file that changes meanwhile can be on two pages. The last one counts
                details = kind, bool(google_type), file.get("modifiedTime", "")
                files[file["id"]] = ListedFile(file["id"], file["name"], *details)
        page = answer.get("nextPageToken")
        if not page:
            return list(files.values())


class FileProblem(Exception):
    """Google doesn't give out one file, but may give out others. The text is for the user."""


def _download_file(service, file_id: str, progress_callback: Callable[[int], None]) -> tuple[BinaryIO, str] | None:
    """Download a file from Google Drive to a temporary file, and return that with what backup_kind() says about it.

    It has no name on the disk, and is gone when it is closed or when the app ends for any reason. Returns None if the
    file isn't in Google Drive any more. Raises NotABackup without downloading all of a large file.
    """
    request = service.files().get_media(fileId=file_id)
    fh = tempfile.TemporaryFile()
    try:
        downloader = MediaIoBaseDownload(fh, request)
        done, kind = False, None
        while not done:
            status, done = downloader.next_chunk()
            progress_callback(int(status.progress() * 100))
            kind = kind or backup_kind(fh)
        if not kind:
            raise ParseError("The file ends before the backup begins")
        fh.seek(0)
    except HttpError as error:
        fh.close()
        if error.status_code == 404:
            return None
        if error.status_code in (401, 429) or _google_code(error) in NOT_ABOUT_THE_FILE:
            raise
        raise FileProblem(_answer(error)) from error
    except BaseException:
        fh.close()
        raise
    logger.info("Downloaded the backup")
    return fh, kind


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


async def download_backup(
    user_id: str, file: ListedFile, progress_callback: Callable[[int], None]
) -> tuple[BinaryIO, str] | None:
    """Download a file, see _download_file(). The caller has to close it."""
    return await use_drive(user_id, lambda service: _download_file(service, file.id, progress_callback))
