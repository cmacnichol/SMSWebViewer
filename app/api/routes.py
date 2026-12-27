"""FastAPI REST API routes for the SMS Web Viewer."""

import csv
import io
import json
import logging
import zipfile
import shutil
import tempfile
import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, BackgroundTasks
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import desc, distinct, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_session
from app.core.request_limits import receive_backup
from app.core.security import get_current_user, get_current_user_or_token
from app.core.sync_lock import AlreadyImporting
from app.models.user import User
from app.models.call import Call
from app.models.mms import MMS, MMSPart
from app.models.sms import SMS
from app.services import attachments
from app.services.groups import Member, find_groups, group_name, in_group, members_of, sender_name, senders_of
from app.services.message_status import message_status
from app.services.normalization import GROUP_SEPARATOR, is_group
from app.services.pipeline import (
    describe_failed_upload,
    describe_filled_in,
    get_sync_status,
    ingest_calls_file,
    ingest_sms_mms_file,
    start_sync,
    upload_progress,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["api"])

# Describes the upload form in the API docs, because upload_xml() reads the form itself
UPLOAD_FORM = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["file", "file_type"],
                "properties": {
                    "file": {"type": "string", "format": "binary"},
                    "file_type": {"type": "string", "description": "calls, or sms for texts and picture messages"},
                },
            }
        }
    },
}


# ---------------------------------------------------------------------------
# Response Schemas
# ---------------------------------------------------------------------------


class ContactResponse(BaseModel):
    normalized_address: str
    display_name: Optional[str] = None
    message_count: int
    last_message_date: Optional[int] = None
    is_group: bool = False
    members: list[Member] = []  # only of a group


class MediaPart(BaseModel):
    id: int
    content_type: str  # as written in the backup
    display_type: Optional[str] = None  # the type it is sent with, or None if it is only downloaded
    file_name: Optional[str] = None  # what it is called when it is downloaded, or None if it is shown

class MessageResponse(BaseModel):
    id: int
    source: str  # "sms" or "mms"
    type: int
    status: str  # the type in words, see message_status()
    body: Optional[str] = None
    readable_date: Optional[str] = None
    date_ms: int
    contact_name: Optional[str] = None
    normalized_address: Optional[str] = None
    sender: Optional[Member] = None  # of a message received in a group, or None if the backup doesn't tell
    has_media: bool = False
    media_parts: list[MediaPart] = []


class SearchResult(MessageResponse):
    is_group: bool = False
    members: list[Member] = []  # only of a group


class CallResponse(BaseModel):
    id: int
    type: int
    duration: int
    readable_date: Optional[str] = None
    date_ms: int
    contact_name: Optional[str] = None


class SyncStatusResponse(BaseModel):
    status: str
    timestamp: Optional[str] = None
    error: Optional[str] = None
    stats: dict = {}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

# An address is a `:path`, because the name of a sender can have a slash in it. It can also be empty.


def _owned_by(user: User):
    """Limits a query on a model to this user's messages or calls."""
    return lambda stmt, model: stmt.where(model.user_id == user.id)


async def _members(session: AsyncSession, user: User, normalized_address: str) -> list[Member]:
    """The members if this is a group, and otherwise nothing."""
    return (await members_of(session, _owned_by(user), [normalized_address])).get(normalized_address, [])


@router.get("/contacts", response_model=list[ContactResponse])
async def list_contacts(
    search: Optional[str] = Query(None),
    filter: Optional[str] = Query(None, pattern="^(all|named|unknown)$"),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """List all contacts and groups with message counts, sorted by most recent activity.

    A search also finds the groups that someone is in. A group counts as named if the name of any member is known.
    """
    sms_sub = select(SMS.normalized_address, SMS.contact_name, SMS.date_ms).where(SMS.user_id == current_user.id)
    mms_sub = select(MMS.normalized_address, MMS.contact_name, MMS.date_ms).where(MMS.user_id == current_user.id)
    combined = union_all(sms_sub, mms_sub).subquery()

    stmt = (
        select(
            combined.c.normalized_address,
            func.max(combined.c.contact_name).label("display_name"),
            func.count().label("message_count"),
            func.max(combined.c.date_ms).label("last_message_date"),
        )
        .where(~in_group(combined.c.normalized_address))
        .group_by(combined.c.normalized_address)
        .order_by(desc("last_message_date"))
    )

    if search:
        pattern = f"%{search}%"
        stmt = stmt.where(
            or_(
                combined.c.contact_name.ilike(pattern),
                combined.c.normalized_address.ilike(pattern),
            )
        )

    if filter == "named":
        stmt = stmt.having(func.max(combined.c.contact_name) != None)  # noqa: E711
        stmt = stmt.having(func.max(combined.c.contact_name) != "(Unknown)")
    elif filter == "unknown":
        stmt = stmt.having(
            or_(
                func.max(combined.c.contact_name) == None,  # noqa: E711
                func.max(combined.c.contact_name) == "(Unknown)",
            )
        )

    result = await session.execute(stmt)
    contacts = [
        ContactResponse(
            normalized_address=r.normalized_address,
            display_name=r.display_name,
            message_count=r.message_count,
            last_message_date=r.last_message_date,
        )
        for r in result.all()
    ]
    for group in await find_groups(session, _owned_by(current_user), search):
        named = any(member["name"] for member in group["members"])
        if filter in (None, "all", "named" if named else "unknown"):
            contacts.append(ContactResponse(**group, display_name=group_name(group["members"]), is_group=True))
    return sorted(contacts, key=lambda contact: contact.last_message_date, reverse=True)


def _media_parts(message: MMS) -> list[MediaPart]:
    media_parts = []
    for part in message.parts:
        if part.data:
            display_type = attachments.display_type(part.content_type)
            name = None if display_type else attachments.download_name(part.name, part.content_type, part.id)
            media_parts.append(
                MediaPart(id=part.id, content_type=part.content_type, display_type=display_type, file_name=name)
            )
    return media_parts


@router.get(
    "/conversations/{normalized_address:path}", response_model=list[MessageResponse]
)
async def get_conversation(
    normalized_address: str,
    search: Optional[str] = Query(None),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """Get all messages for a contact, chronologically sorted. Those with the same time keep the order of the backup."""
    sms_stmt = select(SMS).where(
        SMS.user_id == current_user.id,
        SMS.normalized_address == normalized_address
    ).order_by(SMS.date_ms, SMS.id)
    
    if search:
        sms_stmt = sms_stmt.where(SMS.body.ilike(f"%{search}%"))
    sms_results = (await session.execute(sms_stmt)).scalars().all()

    mms_stmt = select(MMS).options(selectinload(MMS.parts)).where(
        MMS.user_id == current_user.id,
        MMS.normalized_address == normalized_address
    ).order_by(MMS.date_ms, MMS.id)
    
    if search:
        mms_stmt = mms_stmt.where(MMS.body.ilike(f"%{search}%"))
    mms_results = (await session.execute(mms_stmt)).scalars().all()

    messages: list[MessageResponse] = []
    for s in sms_results:
        messages.append(
            MessageResponse(
                id=s.id, source="sms", type=s.type, status=message_status(s.type), body=s.body,
                readable_date=s.readable_date, date_ms=s.date_ms,
                contact_name=s.contact_name, normalized_address=s.normalized_address,
                has_media=False,
            )
        )
    for m in mms_results:
        messages.append(
            MessageResponse(
                id=m.id, source="mms", type=m.msg_box, status=message_status(m.msg_box), body=m.body,
                readable_date=m.readable_date, date_ms=m.date_ms,
                contact_name=m.contact_name, normalized_address=m.normalized_address,
                has_media=bool(m.parts),
                media_parts=_media_parts(m),
            )
        )

    if members := await _members(session, current_user, normalized_address):
        name = group_name(members)
        senders = await senders_of(session, _owned_by(current_user), mms_results, {normalized_address: members})
        for message in messages:
            message.contact_name = name
            message.sender = senders.get(message.id) if message.source == "mms" else None
    messages.sort(key=lambda m: m.date_ms)
    return messages


@router.get("/search/global", response_model=list[SearchResult])
async def global_search(
    q: str = Query(..., min_length=1, max_length=500),
    limit: int = Query(50, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """Full-text search across all SMS and MMS messages."""
    pattern = f"%{q}%"

    sms_stmt = (
        select(SMS)
        .where(SMS.user_id == current_user.id, SMS.body.ilike(pattern))
        .order_by(desc(SMS.date_ms))
        .limit(limit)
    )
    
    mms_stmt = (
        select(MMS)
        .options(selectinload(MMS.parts))
        .where(MMS.user_id == current_user.id, MMS.body.ilike(pattern))
        .order_by(desc(MMS.date_ms))
        .limit(limit)
    )

    sms_results = (await session.execute(sms_stmt)).scalars().all()
    mms_results = (await session.execute(mms_stmt)).scalars().all()

    messages: list[SearchResult] = []
    for s in sms_results:
        messages.append(
            SearchResult(
                id=s.id, source="sms", type=s.type, status=message_status(s.type), body=s.body,
                readable_date=s.readable_date, date_ms=s.date_ms,
                contact_name=s.contact_name, normalized_address=s.normalized_address,
                has_media=False,
            )
        )
    for m in mms_results:
        messages.append(
            SearchResult(
                id=m.id, source="mms", type=m.msg_box, status=message_status(m.msg_box), body=m.body,
                readable_date=m.readable_date, date_ms=m.date_ms,
                contact_name=m.contact_name, normalized_address=m.normalized_address,
                has_media=bool(m.parts),
                media_parts=_media_parts(m),
            )
        )

    messages.sort(key=lambda m: m.date_ms, reverse=True)
    messages = messages[:limit]
    groups = await members_of(session, _owned_by(current_user), {message.normalized_address for message in messages})
    senders = await senders_of(session, _owned_by(current_user), mms_results, groups)
    for message in messages:
        if members := groups.get(message.normalized_address):
            message.contact_name, message.is_group, message.members = group_name(members), True, members
            message.sender = senders.get(message.id) if message.source == "mms" else None
    return messages


@router.get("/calls/{normalized_address:path}", response_model=list[CallResponse])
async def get_calls(
    normalized_address: str,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """Get call log for a contact."""
    stmt = (
        select(Call)
        .where(Call.user_id == current_user.id, Call.normalized_number == normalized_address)
        .order_by(Call.date_ms, Call.id)
    )
    results = (await session.execute(stmt)).scalars().all()
    return [
        CallResponse(
            id=c.id, type=c.type, duration=c.duration,
            readable_date=c.readable_date, date_ms=c.date_ms,
            contact_name=c.contact_name,
        )
        for c in results
    ]


@router.get("/stats")
async def get_stats(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """Global statistics."""
    sms_count = (await session.execute(select(func.count(SMS.id)).where(SMS.user_id == current_user.id))).scalar() or 0
    mms_count = (await session.execute(select(func.count(MMS.id)).where(MMS.user_id == current_user.id))).scalar() or 0
    call_count = (await session.execute(select(func.count(Call.id)).where(Call.user_id == current_user.id))).scalar() or 0
    contact_count = (await session.execute(select(func.count(distinct(SMS.normalized_address))).where(SMS.user_id == current_user.id))).scalar() or 0

    return {
        "total_sms": sms_count,
        "total_mms": mms_count,
        "total_calls": call_count,
        "total_contacts": contact_count,
    }


@router.get("/mms/{mms_id}/media/{part_id}")
async def get_mms_media(
    mms_id: int,
    part_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """Serve MMS media attachment from the database, to show if it is a common photo, video or audio type."""
    stmt = select(MMSPart).join(MMS).where(
        MMSPart.id == part_id, MMSPart.mms_id == mms_id, MMS.user_id == current_user.id
    )
    part = (await session.execute(stmt)).scalar_one_or_none()
    if not part or not part.data:
        raise HTTPException(status_code=404, detail="Media not found")

    headers = {
        "X-Content-Type-Options": "nosniff",
        # In case a browser still treats it as a page. Its own photo and video viewer needs the last two.
        "Content-Security-Policy": "default-src 'none'; media-src 'self'; style-src 'unsafe-inline'",
    }
    display_type = attachments.display_type(part.content_type)
    if not display_type:
        name = attachments.download_name(part.name, part.content_type, part.id)
        headers["Content-Disposition"] = f"attachment; filename*=utf-8''{quote(name, safe='')}"
    return Response(content=part.data, media_type=display_type or "application/octet-stream", headers=headers)


# Excel starts a new row in the middle of a cell with more than 32758 UTF-16 units. One is for the apostrophe.
CSV_CELL_LENGTH = 32757


def _csv_cells(text: Optional[str]) -> list[str]:
    """The text as one cell, or as several if it is longer than a cell in Excel can be.

    An apostrophe in front keeps spreadsheets from running a cell as a formula. Phone numbers start with "+" and
    get one too. Without it Excel shows them as 1.42E+10.
    """
    cells, rest = [], text or ""
    while rest or not cells:
        # Leaves out the last character if only half of it fits, as can happen with an emoji
        cell = rest[:CSV_CELL_LENGTH].encode("utf-16-le")[: CSV_CELL_LENGTH * 2].decode("utf-16-le", "ignore")
        rest = rest[len(cell) :]
        cells.append(f"'{cell}" if cell.startswith(("=", "+", "-", "@", "\t", "\r")) else cell)
    return cells


def _export_name(kind: str, address: str, extension: str) -> str:
    name = attachments.clean_name(address)
    if is_group(address) and len(name) > 100:
        first = name[:85].rpartition(GROUP_SEPARATOR)[0] or name[:85]  # no half numbers
        name = f"{first}_and_{address.count(GROUP_SEPARATOR) - first.count(GROUP_SEPARATOR)}_more"
    return f"{kind}_{name[:100] or 'no_number'}{extension}"


def _save_as(name: str) -> dict[str, str]:
    """Headers that name a download. Only `filename*` can hold any character, but curl, for example, ignores it."""
    plain = name.encode("ascii", "replace").decode().replace("?", "_")
    return {"Content-Disposition": f"attachment; filename=\"{plain}\"; filename*=utf-8''{quote(name, safe='')}"}


@router.get("/export/csv/{normalized_address:path}")
async def export_csv(
    normalized_address: str,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """Export conversation as CSV download (SMS + MMS)."""
    sms_stmt = (
        select(SMS)
        .where(SMS.user_id == current_user.id, SMS.normalized_address == normalized_address)
        .order_by(SMS.date_ms, SMS.id)
    )
    sms_results = (await session.execute(sms_stmt)).scalars().all()

    mms_stmt = (
        select(MMS)
        .where(MMS.user_id == current_user.id, MMS.normalized_address == normalized_address)
        .order_by(MMS.date_ms, MMS.id)
    )
    mms_results = (await session.execute(mms_stmt)).scalars().all()

    # Merge and sort by timestamp
    members = await _members(session, current_user, normalized_address)
    group, phone = group_name(members), ", ".join(member["address"] for member in members) or normalized_address
    senders = await senders_of(session, _owned_by(current_user), mms_results, {normalized_address: members})
    rows = []
    for msg in sms_results:
        rows.append({
            "date_ms": msg.date_ms,
            "name": group or msg.contact_name or "Unknown",
            "phone": phone,
            "date": msg.readable_date,
            "type": message_status(msg.type),
            "message": msg.body or "",
            "source": "SMS",
            "sender": sender_name(None) if msg.type == 1 else "",
        })
    for msg in mms_results:
        rows.append({
            "date_ms": msg.date_ms,
            "name": group or msg.contact_name or "Unknown",
            "phone": phone,
            "date": msg.readable_date,
            "type": message_status(msg.msg_box),
            "message": msg.body or "[Media]",
            "source": "MMS",
            "sender": sender_name(senders.get(msg.id)) if msg.msg_box == 1 else "",
        })
    rows.sort(key=lambda r: r["date_ms"])

    output = io.StringIO()
    # Quoted, or a spreadsheet that also splits at commas or semicolons could start a formula inside a message
    writer = csv.writer(output, delimiter="\t", quoting=csv.QUOTE_ALL)
    writer.writerow(["Name", "Phone", "Date", "Type", "Source", "Message", *(["Sender"] if members else [])])
    for row in rows:
        cells = [row["name"], row["phone"], row["date"], row["type"], row["source"]]
        message, *rest = _csv_cells(row["message"])
        sender = _csv_cells(row["sender"])[:1] if members else []
        # The rest of a very long message goes into columns without a name, after all others
        writer.writerow([*(_csv_cells(cell)[0] for cell in cells), message, *sender, *rest])

    logger.info(f"User {current_user.username} initiated CSV export for contact {normalized_address}")

    return Response(
        # Excel splits UTF-8 at commas in some regions and at semicolons in others. This it splits at tabs in all of
        # them, but only in this byte order and with the byte order mark (U+FEFF)
        content=f"\ufeff{output.getvalue()}".encode("utf-16-le"), media_type="text/csv; charset=utf-16",
        headers=_save_as(_export_name("conversation", normalized_address, ".csv")),
    )


def _iso_time(date_ms: int) -> Optional[str]:
    """The time in UTC, such as 2024-03-15T12:00:00.000Z, or None if the backup has a date that can't be real."""
    try:
        time = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=date_ms)
    except OverflowError:
        return None
    return time.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@router.get("/export/json/{normalized_address:path}")
async def export_json(
    normalized_address: str,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """Export conversation as JSON download (SMS + MMS)."""
    sms_stmt = (
        select(SMS)
        .where(SMS.user_id == current_user.id, SMS.normalized_address == normalized_address)
        .order_by(SMS.date_ms, SMS.id)
    )
    sms_results = (await session.execute(sms_stmt)).scalars().all()

    mms_stmt = (
        select(MMS)
        .where(MMS.user_id == current_user.id, MMS.normalized_address == normalized_address)
        .order_by(MMS.date_ms, MMS.id)
    )
    mms_results = (await session.execute(mms_stmt)).scalars().all()

    members = await _members(session, current_user, normalized_address)
    group = group_name(members)
    senders = await senders_of(session, _owned_by(current_user), mms_results, {normalized_address: members})
    data = []
    for msg in sms_results:
        data.append({
            "date_ms": msg.date_ms,
            "name": group or msg.contact_name,
            "phone": normalized_address,
            "date": msg.readable_date,
            "timestamp": _iso_time(msg.date_ms),
            "type": msg.type,
            "source": "sms",
            "body": msg.body,
            "sender": None,
        })
    for msg in mms_results:
        data.append({
            "date_ms": msg.date_ms,
            "name": group or msg.contact_name,
            "phone": normalized_address,
            "date": msg.readable_date,
            "timestamp": _iso_time(msg.date_ms),
            "type": msg.msg_box,
            "source": "mms",
            "body": msg.body,
            "sender": senders.get(msg.id),
        })
    data.sort(key=lambda r: r["date_ms"])
    # Remove internal sort key from output
    for r in data:
        del r["date_ms"]
        if members:
            r["members"] = members
        else:
            del r["sender"]

    logger.info(f"User {current_user.username} initiated JSON export for contact {normalized_address}")

    return Response(
        content=json.dumps(data, indent=2), media_type="application/json",
        headers=_save_as(_export_name("conversation", normalized_address, ".json")),
    )


@router.get("/export/media/{normalized_address:path}")
async def export_media(
    normalized_address: str,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user_or_token),
):
    """Export all media attachments for a conversation as a ZIP file."""
    # Query only the MMSPart and the dates directly to avoid loading entire MMS objects
    stmt = (
        select(MMSPart, MMS.readable_date, MMS.date_ms)
        .join(MMS)
        .where(MMS.user_id == current_user.id, MMS.normalized_address == normalized_address)
        .where(MMSPart.data.isnot(None))
        .order_by(MMS.date_ms, MMS.id)
    )
    
    # Use yield_per to stream results from the database, preventing OOM
    results = await session.stream(stmt.execution_options(yield_per=100))

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp_name = tmp.name
    count = 0

    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            async for part, readable_date, date_ms in results:
                date_str = (readable_date or f"ts_{date_ms}").replace(":", "-").replace("/", "-")
                date_str = attachments.clean_name(date_str).replace(" ", "_")
                filename = f"{date_str}_{part.id}{attachments.extension(part.content_type)}"
                zf.writestr(filename, part.data)
                count += 1
    except Exception as e:
        tmp.close()
        os.unlink(tmp_name)
        raise e
        
    tmp.close()
    
    if count == 0:
        os.unlink(tmp_name)
        raise HTTPException(status_code=404, detail="No media attachments found for this contact.")

    # Clean up the temp file after the response is sent
    background_tasks.add_task(os.unlink, tmp_name)
    
    logger.info(f"User {current_user.username} initiated Media ZIP export for contact {normalized_address} ({count} attachments)")
    
    return FileResponse(
        path=tmp_name,
        media_type="application/zip",
        filename=_export_name("media", normalized_address, ".zip")
    )


@router.post("/sync")
async def trigger_sync(current_user: User = Depends(get_current_user_or_token)):
    """Manually trigger the ingestion pipeline (runs in background)."""
    try:
        await start_sync(current_user.id)
    except AlreadyImporting as error:
        raise HTTPException(status_code=409, detail=str(error))
    return {"message": "Sync started", "status": "running"}


@router.get("/sync/status", response_model=SyncStatusResponse)
async def get_sync_status_endpoint(current_user: User = Depends(get_current_user_or_token)):
    """Get the current sync status for the current user. An upload that is running is shown instead."""
    return await get_sync_status(current_user.id)


@router.post("/upload", openapi_extra={"requestBody": UPLOAD_FORM})
async def upload_xml(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Manually upload and ingest an XML backup, up to the size set by MAX_UPLOAD_GB."""
    # File or Form parameters would make FastAPI store the whole file before it checks the login
    await session.close()  # a large file can take hours to arrive, too long to keep a database connection

    added = {}
    try:
        # From here on no other import can start, so that a large file isn't sent in vain
        async with (
            upload_progress(current_user.id) as progress,
            receive_backup(request, progress.show) as (backup, file_type),
        ):
            added = progress.added
            if file_type == "calls":
                call_count = await ingest_calls_file(backup, current_user.id, progress)
                logger.info(f"User {current_user.username} manually uploaded a Calls XML backup ({call_count} calls).")
                return {"message": "Calls ingested successfully", "calls": call_count}
            else:
                sms_count, mms_count = await ingest_sms_mms_file(backup, current_user.id, progress)
                logger.info(f"User {current_user.username} manually uploaded an SMS/MMS XML backup ({sms_count} SMS, {mms_count} MMS).")
                message = "SMS/MMS ingested successfully"
                if filled_in := describe_filled_in(added):
                    message += f". {filled_in} added to messages that were already here."
                counts = {name: added[name] for name in ("sms", "mms", "missing_attachments", "missing_senders")}
                return {"message": message, **counts}
    except HTTPException:
        raise
    except AlreadyImporting as error:
        raise HTTPException(status_code=409, detail=str(error))
    except Exception as e:
        logger.exception("Manual upload ingestion failed")
        raise HTTPException(status_code=500, detail=describe_failed_upload(e, added))
