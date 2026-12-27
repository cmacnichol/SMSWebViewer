import functools
import hashlib
import logging
import secrets
import uuid
import jwt
from datetime import datetime, timedelta, timezone
from fastapi import Request, Response, Depends, HTTPException
from passlib.context import CryptContext
from passlib.exc import PasswordValueError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, insert, literal, select
from typing import Optional

from app.core.config import get_settings
from app.core.database import get_session
from app.models.user import User
from app.models.api_token import ApiToken
from app.models.login_session import LoginSession

logger = logging.getLogger(__name__)

TOKEN_LIMITS = (
    "An API token can only read messages, calls and statistics, and start a sync. "
    "Log in on the web page to do anything else."
)

LOGIN_LASTS = timedelta(days=7)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
settings = get_settings()

def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)

@functools.cache
def _made_up_hash() -> str:
    return get_password_hash(secrets.token_hex())

def verify_password(plain_password: str, hashed_password: Optional[str]) -> bool:
    """Check a password. Takes a while, so run it in a thread.

    It takes as long if there is no password to compare with, so that nobody can tell which accounts exist.
    """
    made_up_hash = _made_up_hash()  # always, because it takes longer the first time
    try:
        return pwd_context.verify(plain_password, hashed_password or made_up_hash) and bool(hashed_password)
    except PasswordValueError:  # too long, or with a null character, which no password can have
        return False

async def start_login_session(request: Request, response: Response, user: User, db: AsyncSession) -> None:
    """Log someone in on the page. The only place that does, whether they use a password or OIDC.

    The login is recorded in the database, so that the server can end it. The browser gets a signed cookie with its id.
    """
    now = datetime.now(timezone.utc)
    session_id, expires_at = str(uuid.uuid4()), now + LOGIN_LASTS
    time_type = LoginSession.created_at.type
    # Checking the account again in the same step, and locking it, leaves no gap in which it can be deleted or get
    # another password. Either would end all its logins, but not one that starts right after.
    unchanged = User.id == user.id, User.password_hash.is_not_distinct_from(user.password_hash)
    started = await db.execute(
        insert(LoginSession).from_select(
            ["id", "user_id", "created_at", "expires_at"],
            select(literal(session_id), User.id, literal(now, time_type), literal(expires_at, time_type))
            .where(*unchanged)
            .with_for_update(read=True),
        )
    )
    if not started.rowcount:
        raise HTTPException(status_code=400, detail="This account has just changed. Try again.")
    await db.execute(delete(LoginSession).where(LoginSession.expires_at <= now))
    await db.commit()

    cookie = {"sub": user.id, "sid": session_id, "exp": expires_at}
    response.set_cookie(
        key="access_token",
        value=jwt.encode(cookie, settings.SECRET_KEY, algorithm="HS256"),
        httponly=True,
        max_age=int(LOGIN_LASTS.total_seconds()),
        samesite="lax",
        secure=request.url.scheme == "https",
    )

def login_session_id(request: Request) -> Optional[str]:
    """The id in the login cookie, or None if the app didn't sign it or it has expired. The login may have ended."""
    token = request.cookies.get("access_token", "")
    try:
        # The cookie usually contains the raw JWT, but handle Bearer prefix just in case
        return jwt.decode(token.removeprefix("Bearer "), settings.SECRET_KEY, algorithms=["HS256"]).get("sid")
    except jwt.PyJWTError:
        return None

def as_utc(time: Optional[datetime]) -> Optional[datetime]:
    """Add the time zone to a time from the database. They are all in UTC, but SQLite leaves that out."""
    return time.replace(tzinfo=timezone.utc) if time and time.tzinfo is None else time

def is_expired(api_token: ApiToken) -> bool:
    return api_token.expires_at is not None and as_utc(api_token.expires_at) <= datetime.now(timezone.utc)

async def check_api_token(request: Request, db: AsyncSession) -> tuple[ApiToken, User]:
    """Return the request's API token and its owner, or refuse the request.

    This is the only place that decides whether a token is accepted. The web API and MCP both ask it.
    """
    auth_header = request.headers.get("Authorization") or ""
    found = None
    if not auth_header.startswith("Bearer "):
        refusal = "Missing or invalid Authorization header"
    else:
        token_hash = hashlib.sha256(auth_header[7:].encode()).hexdigest()
        # The join leaves out a token whose owner no longer exists
        stmt = select(ApiToken, User).join(ApiToken.user).where(ApiToken.token_hash == token_hash)
        found = (await db.execute(stmt)).one_or_none()
        refusal = None if found else "Invalid API Token"

    if found and is_expired(found.ApiToken):
        refusal = "API Token has expired"

    if refusal:
        logger.warning(f"API token refused for {request.client.host}: {refusal}")
        raise HTTPException(status_code=401, detail=refusal)
    refuse_until_password_changed(found.User)

    # The token is valid. A rule about what a token may be used for belongs here, so that both routes follow it.
    return found.ApiToken, found.User

def must_change_password(user: User) -> bool:
    return settings.AUTH_MODE.upper() != "NONE" and user.must_change_password

def refuse_until_password_changed(user: User) -> None:
    """Refuse everything to an account whose password others may know, also what its API tokens ask for.

    Whoever knew the password could have created those tokens.
    """
    if must_change_password(user):
        raise HTTPException(status_code=403, detail="Log in on the web page and choose a new password first.")

def _has_api_token(request: Request) -> bool:
    return (request.headers.get("Authorization") or "").startswith("Bearer ")

async def refuse_api_token(request: Request, db: AsyncSession) -> None:
    if settings.AUTH_MODE.upper() != "NONE" and _has_api_token(request):
        await check_api_token(request, db)
        logger.warning(f"API token refused for {request.client.host}: This needs a login on the web page")
        raise HTTPException(status_code=403, detail=TOKEN_LIMITS)

async def get_current_user_or_token(request: Request, db: AsyncSession = Depends(get_session)) -> User:
    """Dependency for the few routes that an API token may use: those that only read messages, or start a sync."""
    if settings.AUTH_MODE.upper() != "NONE" and _has_api_token(request):
        _, user = await check_api_token(request, db)
        return user
    return await get_current_user(request, db)

async def get_current_user(request: Request, db: AsyncSession = Depends(get_session)) -> User:
    """Dependency to retrieve the user who has logged in on the page. It refuses API tokens."""
    user = await get_user_choosing_password(request, db)
    refuse_until_password_changed(user)
    return user

async def get_user_choosing_password(request: Request, db: AsyncSession = Depends(get_session)) -> User:
    """Like get_current_user, but also for an account that must change its password. Only for what it needs for that."""
    # If auth is NONE, return the default admin
    if settings.AUTH_MODE.upper() == "NONE":
        res = await db.execute(select(User).where(User.role == "admin").limit(1))
        admin = res.scalar()
        if not admin:
            # Should not happen if migration ran
            raise HTTPException(status_code=401, detail="No admin user found")
        return admin

    # An API token comes first. It is refused, so don't fall back to cookies.
    await refuse_api_token(request, db)

    if not request.cookies.get("access_token"):
        raise HTTPException(status_code=401, detail="Not authenticated")

    is_active = LoginSession.id == login_session_id(request), LoginSession.expires_at > datetime.now(timezone.utc)
    user = await db.scalar(select(User).join(LoginSession).where(*is_active))
    if user is None:
        raise HTTPException(status_code=401, detail="Your login has ended. Log in again.")

    return user
