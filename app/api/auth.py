"""OAuth2 Authentication endpoints for Google Drive."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import secrets
import uuid
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from google_auth_oauthlib.flow import Flow

from app.core.config import get_settings, secret_key_problem
from app.core.database import get_session
from app.core.encryption import encrypt
from app.core.security import get_current_user, login_session_id
from app.models.user import User
from app.models.config import AppConfig
from app.models.drive_attempt import DriveAttempt
from app.services.gdrive import DriveProblem, read_login, withdraw_access

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
ATTEMPT_LASTS = timedelta(minutes=10)

NO_CREDENTIALS = (
    "Google Drive isn't set up. Set GCP_CLIENT_ID and GCP_CLIENT_SECRET for both the web app and the worker, and start "
    "them again. The README explains how to get them."
)
NO_KEY_TO_CONNECT = (
    "The app encrypts the connection to Google Drive with a private key, but SECRET_KEY {}. Create a key with this "
    "command: openssl rand -hex 32. Set it as SECRET_KEY for both the web app and the worker, with Docker Compose for "
    "example as the line SECRET_KEY=<your key> in the .env file. Then start both again."
)


def get_flow(**options) -> Flow:
    """Create a Google Auth Flow from application settings."""
    settings = get_settings()
    client_config = {
        "web": {
            "client_id": settings.GCP_CLIENT_ID,
            "project_id": "smsviewer",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
            "client_secret": settings.GCP_CLIENT_SECRET,
            "redirect_uris": [settings.OAUTH_REDIRECT_URI],
        }
    }

    return Flow.from_client_config(
        client_config, scopes=SCOPES, redirect_uri=settings.OAUTH_REDIRECT_URI, **options
    )


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@router.get("/login")
async def login(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Start an attempt to connect Google Drive, and return the address at Google where the user agrees to it.

    Google sends the browser back to callback(), which has to know that the same person started this. So the attempt
    is recorded in the database, and the browser gets a cookie that nobody else has.
    """
    settings = get_settings()
    if not settings.GCP_CLIENT_ID or not settings.GCP_CLIENT_SECRET:
        raise HTTPException(status_code=400, detail=NO_CREDENTIALS)
    if problem := secret_key_problem(settings):
        raise HTTPException(status_code=400, detail=NO_KEY_TO_CONNECT.format(problem))

    # Google only gives the login to whoever has the cookie, because its value is also the secret of the PKCE standard
    state, cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    auth_url, _ = get_flow(code_verifier=cookie).authorization_url(
        access_type="offline", include_granted_scopes="true", prompt="consent", state=state
    )

    now = datetime.now(timezone.utc)
    await session.execute(delete(DriveAttempt).where(DriveAttempt.expires_at <= now))
    session.add(
        DriveAttempt(
            state=state,
            browser=_hash(cookie),
            user_id=current_user.id,
            login_session_id=login_session_id(request),
            expires_at=now + ATTEMPT_LASTS,
        )
    )
    await session.commit()
    response.set_cookie(value=cookie, max_age=int(ATTEMPT_LASTS.total_seconds()), **_cookie_options(request))
    return {"url": auth_url}


def _cookie_options(request: Request) -> dict:
    # Browsers wouldn't send it along with "strict", because it is Google that sends them to callback()
    return {"key": "drive_attempt", "httponly": True, "samesite": "lax", "secure": request.url.scheme == "https"}


async def _claim_attempt(request: Request, session: AsyncSession, state: str, user: User) -> bool:
    """Whether this browser and login started the attempt, and it can still be completed. Only the first call says yes.

    That takes a single step in the database, so that two requests at once can't both use it, whichever copies of the
    app they reach.
    """
    claimed = await session.execute(
        delete(DriveAttempt).where(
            DriveAttempt.state == state,
            DriveAttempt.browser == _hash(request.cookies.get("drive_attempt", "")),
            DriveAttempt.user_id == user.id,
            DriveAttempt.login_session_id == login_session_id(request),
            DriveAttempt.expires_at > datetime.now(timezone.utc),
        )
    )
    await session.commit()  # also gives the connection back, because Google can take a while to answer
    return bool(claimed.rowcount)


@router.get("/callback")
async def callback(
    request: Request, state: str = "", code: str = "", error: str = "", session: AsyncSession = Depends(get_session)
):
    """Where Google sends the browser. Complete the attempt, and go on to the page, which shows how it ended.

    The page only gets one of a few words, which script.js explains. What Google sent is never repeated.
    """
    try:
        user = await get_current_user(request, session)
    except HTTPException:
        return _go_to_page("login")
    if not await _claim_attempt(request, session, state, user):
        return _go_to_page("expired")

    if error == "access_denied":
        result = "declined"
    else:
        try:
            await _connect(session, user, code, request.cookies["drive_attempt"])
            result = "success"
        except Exception as problem:
            # Its text could contain what Google sent. The kind is enough to find a wrong GCP_CLIENT_SECRET, for example
            logger.error(f"Google Drive couldn't be connected for user {user.id} ({type(problem).__name__}).")
            result = "failed"
    response = _go_to_page(result)
    response.delete_cookie(**_cookie_options(request))
    return response


def _go_to_page(result: str) -> RedirectResponse:
    return RedirectResponse(url=f"/static/index.html?auth={result}")


async def _connect(session: AsyncSession, user: User, code: str, cookie: str) -> None:
    """Exchange the code from Google for a login, and save that instead of any earlier one."""
    flow = get_flow(code_verifier=cookie)
    await asyncio.to_thread(flow.fetch_token, code=code, timeout=60)
    credentials = flow.credentials
    expiry = credentials.expiry.replace(tzinfo=timezone.utc).timestamp() if credentials.expiry else None
    login = {
        "gdrive_refresh_token": encrypt(credentials.refresh_token),
        "gdrive_access_token": encrypt(credentials.token),
        "gdrive_token_expiry": expiry,
        "gdrive_connection_id": str(uuid.uuid4()),
    }
    saved = await session.execute(update(AppConfig).where(AppConfig.user_id == user.id).values(**login))
    if not saved.rowcount:
        session.add(AppConfig(user_id=user.id, **login))
    await session.commit()


@router.get("/status")
async def status(session: AsyncSession = Depends(get_session), current_user: User = Depends(get_current_user)):
    """Check if the application is linked to a Google Drive account."""
    stmt = select(AppConfig).where(AppConfig.user_id == current_user.id)
    config = (await session.execute(stmt)).scalar_one_or_none()

    is_connected = bool(config and config.gdrive_refresh_token)
    problem = None
    if is_connected:
        try:
            read_login(config)
        except DriveProblem as reason:
            is_connected, problem = False, str(reason)
    return {
        "connected": is_connected,
        "problem": problem,  # why the saved connection can't be used
        "folder_id": config.gdrive_sync_folder_id if config else None,
        "sync_schedule": config.sync_schedule if config else "manual",
        "notification_urls": config.notification_urls if config else None,
        "notify_on_success": config.notify_on_success if config else False,
        "notify_on_failure": config.notify_on_failure if config else True,
    }

@router.post("/disconnect")
async def disconnect(session: AsyncSession = Depends(get_session), current_user: User = Depends(get_current_user)):
    """Remove the saved Google login, and then ask Google to withdraw the app's access."""
    stmt = select(AppConfig).where(AppConfig.user_id == current_user.id)
    config = (await session.execute(stmt)).scalar_one_or_none()
    if not config or not config.gdrive_refresh_token:
        return {"status": "success", "access_withdrawn": True}

    try:
        refresh_token, _ = read_login(config)
    except DriveProblem:
        refresh_token = None
    # A running sync could have changed it since, so remove whatever is saved now
    columns = "gdrive_refresh_token", "gdrive_access_token", "gdrive_token_expiry", "gdrive_connection_id"
    nothing = dict.fromkeys(columns)
    await session.execute(update(AppConfig).where(AppConfig.user_id == current_user.id).values(**nothing))
    await session.commit()

    return {"status": "success", "access_withdrawn": bool(refresh_token) and await withdraw_access(refresh_token)}
