import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, select, update

from authlib.integrations.starlette_client import OAuth

from app.core.config import MIN_PASSWORD_LENGTH, get_settings
from app.core.database import get_session
from app.core.login_limits import count_failed_login
from app.core.security import (
    as_utc,
    is_expired,
    verify_password,
    get_current_user,
    get_password_hash,
    get_user_choosing_password,
    login_session_id,
    must_change_password,
    refuse_api_token,
    start_login_session,
)
from pydantic import BaseModel, Field
from app.models.user import User
from app.models.api_token import ApiToken
from app.models.login_session import LoginSession
from app.models.drive_attempt import DriveAttempt
from app.models.drive_file import DriveFile
from app.models.call import Call
from app.models.mms import MMS, MMSPart
from app.models.sms import SMS
import hashlib
import secrets
import logging

logger = logging.getLogger(__name__)

settings = get_settings()
router = APIRouter(prefix="/api/user", tags=["user_auth"])

# Configure OAuth for OIDC
oauth = OAuth()
if settings.AUTH_MODE.upper() == "OIDC" and settings.OIDC_ISSUER_URL:
    oauth.register(
        name='oidc',
        server_metadata_url=settings.OIDC_ISSUER_URL,
        client_id=settings.OIDC_CLIENT_ID,
        client_secret=settings.OIDC_CLIENT_SECRET,
        client_kwargs={'scope': 'openid profile email'}
    )

class CreateUserRequest(BaseModel):
    username: str
    password: str = Field(min_length=MIN_PASSWORD_LENGTH)
    role: str = Field(default="user")

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH)

class CreateTokenRequest(BaseModel):
    description: str = "Generated API Token"
    is_global: bool = False
    expires_in_days: Optional[int] = Field(default=90, ge=1, le=3650, description="Token lifetime in days. Use null for a token that never expires.")


@router.post("/login")
async def login_basic(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_session)
) -> Any:
    """Basic Auth login endpoint."""
    if settings.AUTH_MODE.upper() != "BASIC":
        raise HTTPException(status_code=400, detail="Basic auth is not enabled")
        
    address = request.client.host
    # Shortened so that nobody can fill the log without logging in
    attempt = f"from {address} for username: {form_data.username[:100]}"
    try:
        take_back = count_failed_login(address, form_data.username)
    except HTTPException:
        logger.warning(f"Too many failed logins, so refused Basic Auth login attempt {attempt}")
        raise

    res = await db.execute(select(User).where(User.username == form_data.username))
    user = res.scalar()
    # Give the database connection back, because checking many passwords at once can take a while
    await db.commit()

    if not await asyncio.to_thread(verify_password, form_data.password, user.password_hash if user else None):
        logger.warning(f"Failed Basic Auth login attempt {attempt}")
        raise HTTPException(status_code=400, detail="Incorrect username or password")
    take_back()

    await start_login_session(request, response, user, db)
    logger.info(f"User {user.username} logged in successfully via Basic Auth from {address}.")
    return {"message": "Logged in successfully"}


@router.get("/oidc/login")
async def login_oidc(request: Request):
    """Redirects to OIDC provider."""
    if settings.AUTH_MODE.upper() != "OIDC":
        raise HTTPException(status_code=400, detail="OIDC auth is not enabled")
    redirect_uri = f"{request.url.scheme}://{request.headers.get('host')}/api/user/oidc/callback"
    return await oauth.oidc.authorize_redirect(request, redirect_uri)


@router.get("/oidc/callback")
async def auth_oidc_callback(request: Request, db: AsyncSession = Depends(get_session)):
    """Process OIDC callback and log the user in."""
    if settings.AUTH_MODE.upper() != "OIDC":
        raise HTTPException(status_code=400, detail="OIDC auth is not enabled")
        
    token = await oauth.oidc.authorize_access_token(request)
    user_info = token.get('userinfo')
    if not user_info:
        raise HTTPException(status_code=400, detail="No userinfo received from OIDC")
        
    sub = user_info.get("sub")
    email = user_info.get("email") or sub
    
    res = await db.execute(select(User).where(User.oidc_sub == sub))
    user = res.scalar()
    
    # Auto-provision user if they don't exist
    if not user:
        user = User(
            id=str(uuid.uuid4()),
            username=email,
            oidc_sub=sub,
            role="user"
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        logger.info(f"Auto-provisioned new OIDC user: {email}")
        
    response = RedirectResponse(url="/")
    await start_login_session(request, response, user, db)
    logger.info(f"User {user.username} logged in successfully via OIDC from {request.client.host}.")
    return response


def _delete_login_cookie(request: Request, response: Response) -> None:
    response.delete_cookie("access_token", httponly=True, samesite="lax", secure=request.url.scheme == "https")


@router.post("/logout")
async def logout(request: Request, response: Response, db: AsyncSession = Depends(get_session)):
    """End this login, on the server and in the browser."""
    await refuse_api_token(request, db)
    if session_id := login_session_id(request):
        await db.execute(delete(LoginSession).where(LoginSession.id == session_id))
        await db.commit()
    _delete_login_cookie(request, response)
    return {"message": "Logged out successfully"}


@router.post("/logout-everywhere")
async def logout_everywhere(
    request: Request,
    response: Response,
    current_user: User = Depends(get_user_choosing_password),
    db: AsyncSession = Depends(get_session)
):
    """End all logins of the current user, also this one. API tokens keep working."""
    await db.execute(delete(LoginSession).where(LoginSession.user_id == current_user.id))
    await db.commit()
    _delete_login_cookie(request, response)
    logger.info(f"User {current_user.username} logged out everywhere.")
    return {"message": "Logged out everywhere"}


@router.get("/me")
async def get_me(current_user: User = Depends(get_user_choosing_password)):
    """Get current logged in user details."""
    return {
        "id": current_user.id,
        "username": current_user.username,
        "role": current_user.role,
        "auth_mode": settings.AUTH_MODE.upper(),
        "must_change_password": must_change_password(current_user),
        "max_upload_gb": settings.MAX_UPLOAD_GB
    }


@router.put("/password")
async def change_password(
    req: ChangePasswordRequest,
    request: Request,
    current_user: User = Depends(get_user_choosing_password),
    db: AsyncSession = Depends(get_session)
):
    """Change password for the current user, and end all their other logins."""
    old_hash = current_user.password_hash
    if not await asyncio.to_thread(verify_password, req.current_password, old_hash):
        raise HTTPException(status_code=400, detail="Incorrect current password")
    if await asyncio.to_thread(verify_password, req.new_password, old_hash):
        raise HTTPException(status_code=400, detail="The new password must be different from the current one")
        
    new_hash = await asyncio.to_thread(get_password_hash, req.new_password)
    changed = await db.execute(
        update(User)
        .where(User.id == current_user.id, User.password_hash == old_hash)
        .values(password_hash=new_hash, must_change_password=False)
    )
    if not changed.rowcount:  # it was changed from another device in the meantime, which ended this login
        raise HTTPException(status_code=400, detail="Incorrect current password")
    await db.execute(
        delete(LoginSession).where(
            LoginSession.user_id == current_user.id, LoginSession.id.is_distinct_from(login_session_id(request))
        )
    )
    await db.commit()
    return {"message": "Password updated successfully"}


@router.get("/all")
async def list_users(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session)
):
    """List all users (Admins only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Not authorized")
    stmt = select(User)
    # PostgreSQL returns them in another order after a change. Each database also has its own rules for sorting names
    users = sorted((await db.execute(stmt)).scalars(), key=lambda u: (u.username.casefold(), u.username))
    return [{"id": u.id, "username": u.username, "role": u.role} for u in users]


@router.post("/create")
async def create_user(
    req: CreateUserRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session)
):
    """Create a new user (Admins only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Check if exists
    res = await db.execute(select(User).where(User.username == req.username))
    if res.scalar():
        raise HTTPException(status_code=400, detail="Username already exists")
    
    new_user = User(
        id=str(uuid.uuid4()),
        username=req.username,
        password_hash=get_password_hash(req.password),
        role=req.role
    )
    db.add(new_user)
    await db.commit()
    logger.info(f"Admin {current_user.username} created new user: {req.username} (role: {req.role})")
    return {"message": "User created successfully"}


@router.delete("/{user_id}")
async def delete_user(
    user_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session)
):
    """Delete a user (Admins only)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Not authorized")
    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")
    
    stmt = select(User).where(User.id == user_id)
    target_user = (await db.execute(stmt)).scalar_one_or_none()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
        
    if target_user.role == "admin":
        res = await db.execute(select(User).where(User.role == "admin"))
        admins = res.scalars().all()
        if len(admins) <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the last admin")
            
    # The database deletes these itself, because loading them, attachments included, can take gigabytes of
    # memory. Attachments go first: SQLite wouldn't delete them along with their messages.
    mms_ids = select(MMS.id).where(MMS.user_id == user_id)
    await db.execute(delete(MMSPart).where(MMSPart.mms_id.in_(mms_ids)))
    for model in (MMS, SMS, Call, LoginSession, DriveAttempt, DriveFile):
        await db.execute(delete(model).where(model.user_id == user_id))
    await db.delete(target_user)
    await db.commit()
    logger.warning(f"Admin {current_user.username} deleted user: {target_user.username}")
    return {"message": "User deleted"}


@router.get("/tokens")
async def list_tokens(current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_session)):
    """List API tokens for the current user."""
    stmt = select(ApiToken).where(ApiToken.user_id == current_user.id)
    tokens = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": t.id,
            "created_at": as_utc(t.created_at),
            "expires_at": as_utc(t.expires_at),
            "expired": is_expired(t),
            "is_global": t.is_global,
            "description": t.description,
        }
        for t in tokens
    ]


@router.post("/tokens")
async def create_token(
    req: CreateTokenRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session)
):
    """Generate a new API token. Only admins can generate global tokens."""
    if req.is_global and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Only admins can create global tokens")
        
    raw_token = "mcp_" + secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

    expires_at = None
    if req.expires_in_days:
        expires_at = datetime.now(timezone.utc) + timedelta(days=req.expires_in_days)
    
    new_token = ApiToken(
        user_id=current_user.id,
        token_hash=token_hash,
        is_global=req.is_global,
        description=req.description,
        expires_at=expires_at,
    )
    db.add(new_token)
    await db.commit()
    
    logger.info(f"User {current_user.username} generated a new API Token: '{req.description}' (Global: {req.is_global})")
    
    return {
        "message": "Token generated successfully. Save it now, you won't be able to see it again.",
        "token": raw_token,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


@router.delete("/tokens/all")
async def revoke_all_tokens(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session)
):
    """Revoke ALL API tokens for the current user."""
    stmt = select(ApiToken).where(ApiToken.user_id == current_user.id)
    tokens = (await db.execute(stmt)).scalars().all()
    for token in tokens:
        await db.delete(token)
    await db.commit()
    logger.warning(f"User {current_user.username} bulk-revoked all their API tokens ({len(tokens)} token(s)).")
    return {"message": f"Revoked {len(tokens)} token(s) successfully."}


@router.delete("/tokens/{token_id}")
async def revoke_token(
    token_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session)
):
    """Revoke an API token."""
    stmt = select(ApiToken).where(ApiToken.id == token_id)
    token = (await db.execute(stmt)).scalar_one_or_none()
    
    if not token:
        raise HTTPException(status_code=404, detail="Token not found")
        
    if token.user_id != current_user.id and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Not authorized to revoke this token")
        
    await db.delete(token)
    await db.commit()
    logger.info(f"User {current_user.username} revoked API token '{token.description}'")
    return {"message": "Token revoked"}
