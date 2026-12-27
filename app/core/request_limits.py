"""Limits how much data a request may send, and receives uploaded backups.

FastAPI reads everything a request sends, into memory or a temporary file, before it runs the checks
of an endpoint that has form or JSON parameters. The limits are therefore applied while data arrives.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import HTTPException, Request
from starlette.datastructures import Headers, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from app.core.config import get_settings

logger = logging.getLogger(__name__)

UPLOAD_PATH = "/api/upload"
MAX_BODY_BYTES = 64 * 1024  # everything except backups, such as the login form
UPLOAD_STALL_SECONDS = 5 * 60


def max_upload_bytes() -> int:
    return int(get_settings().MAX_UPLOAD_GB * 1024**3)


def upload_too_large() -> str:
    return f"File too large. Maximum upload size is {get_settings().MAX_UPLOAD_GB:g} GB."


class RequestSizeLimit:
    """Refuses a request that says it will send too much, or that turns out to."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        if scope["path"] == UPLOAD_PATH:
            # Leaves room for the form around the file. receive_backup() checks the size of the file itself
            limit = max_upload_bytes() + MAX_BODY_BYTES
            problem = upload_too_large()
        else:
            limit = MAX_BODY_BYTES
            problem = "The request is too large."

        announced = int(Headers(scope=scope).get("content-length", 0))
        received = 0

        async def limited_receive():
            nonlocal received
            if announced > limit:
                raise HTTPException(413, problem)
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, problem)
            return message

        await self.app(scope, limited_receive, send)


async def _arriving_data(request: Request, show_progress: Callable[..., Awaitable[None]]):
    """Gives up on a sender that went away without closing the connection, such as a phone losing its signal."""
    stream = request.stream()
    announced, received = int(request.headers.get("content-length", 0)), 0
    while True:
        # Without an announced size, the page can only show that the file is arriving
        await show_progress(uploading=min(received * 100 // announced, 100) if announced else 0)
        async with asyncio.timeout(UPLOAD_STALL_SECONDS):
            chunk = await anext(stream, None)
        if chunk is None:
            return
        received += len(chunk)
        yield chunk


@asynccontextmanager
async def receive_backup(request: Request, show_progress: Callable[..., Awaitable[None]]):
    """Store the uploaded file, give it and the form's file type to the caller, then delete the file.

    The caller must have checked the login already. `show_progress` is called with the percentage that has arrived.
    """
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise HTTPException(422, "Send the backup as a form with the fields file and file_type.")

    parser = MultiPartParser(request.headers, _arriving_data(request, show_progress), max_files=1, max_fields=10)
    try:
        try:
            form = await parser.parse()
        except (ClientDisconnect, TimeoutError):
            logger.info("An upload stopped before the whole file had arrived.")
            raise HTTPException(400, "The upload stopped before the whole file had arrived.")
        except MultiPartException as error:
            # Where the form is damaged is only in the error that caused this one
            raise HTTPException(400, f"The upload could not be read: {error.__cause__ or error}")

        file, file_type = form.get("file"), form.get("file_type")
        if not isinstance(file, UploadFile) or not isinstance(file_type, str):
            raise HTTPException(422, "Send the backup as a form with the fields file and file_type.")
        if file.size > max_upload_bytes():
            raise HTTPException(413, upload_too_large())
        yield file.file, file_type
    finally:
        # Starlette itself only closes the file, and so deletes it from the disk, if it can't read the form
        for stored_file in parser._files_to_close_on_error:
            stored_file.close()
