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

    if found and found.ApiToken.expires_at:
        expires_utc = found.ApiToken.expires_at
        if expires_utc.tzinfo is None:  # SQLite returns the time without its time zone
            expires_utc = expires_utc.replace(tzinfo=timezone.utc)
        if expires_utc <= datetime.now(timezone.utc):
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

async def get_current_user(request: Request, db: AsyncSession = Depends(get_session)) -> User:
    """Dependency to retrieve the currently authenticated user."""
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

    # An API token comes first. If it is refused, don't fall back to cookies.
    if (request.headers.get("Authorization") or "").startswith("Bearer "):
        _, user = await check_api_token(request, db)
        return user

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
