import hashlib
import logging
import jwt
from datetime import datetime, timedelta, timezone
from fastapi import Request, Depends, HTTPException
from passlib.context import CryptContext
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import Optional

from app.core.config import get_settings
from app.core.database import get_session
from app.models.user import User
from app.models.api_token import ApiToken

logger = logging.getLogger(__name__)

TOKEN_LIMITS = (
    "An API token can only read messages, calls and statistics, and start a sync. "
    "Log in on the web page to do anything else."
)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
settings = get_settings()

def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not hashed_password:
        return False
    return pwd_context.verify(plain_password, hashed_password)

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(days=7)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm="HS256")
    return encoded_jwt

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
    if _has_api_token(request):
        await check_api_token(request, db)
        logger.warning(f"API token refused for {request.client.host}: This needs a login on the web page")
        raise HTTPException(status_code=403, detail=TOKEN_LIMITS)

    # Fallback: Extract the JWT from the cookie
    token = request.cookies.get("access_token")
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    try:
        # The cookie usually contains the raw JWT, but handle Bearer prefix just in case
        if token.startswith("Bearer "):
            token = token[7:]
            
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
        user_id: str = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")
        
    res = await db.execute(select(User).where(User.id == user_id))
    user = res.scalar()
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
        
    return user
