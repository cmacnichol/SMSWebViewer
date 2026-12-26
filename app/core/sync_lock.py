"""Lets each user have one import at a time, and tells whether it is still running.

An import is a sync or an upload, in any process on any computer. The database can go on saying "running" after the
process that wrote it was killed. So every import holds a lock, which belongs to an open connection like the one in
startup_lock.py and can't outlive its process.
"""

import asyncio
import contextlib
import errno
import logging
import os
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import async_session_maker, engine
from app.core.startup_lock import RETRY_SECONDS, sqlite_file

logger = logging.getLogger(__name__)

POSTGRES_LOCK_ID = 730185  # Arbitrary, but every version of the app must use the same number
CHECK_SECONDS = 5
SERVER_START_SECONDS = 60


class AlreadyImporting(Exception):
    """Another import of the same user is running. The text is for that user."""

    def __init__(self):
        super().__init__("Another import of your messages is still running. Try again when it has finished.")


@asynccontextmanager
async def sync_lock(user_id: str) -> AsyncGenerator[None, None]:
    """Hold the user's lock until the end of the `with` block, or raise AlreadyImporting at once."""
    lock = _sqlite_lock if engine.dialect.name == "sqlite" else _postgres_lock
    async with lock(user_id):
        yield


async def is_syncing(user_id: str) -> bool:
    """Whether an import of this user is running anywhere. If that isn't certain, the answer is yes."""
    if engine.dialect.name == "sqlite":
        try:
            async with _sqlite_lock(user_id):
                return False
        except (AlreadyImporting, PermissionError):
            return True
    async with async_session_maker() as session:
        return await session.scalar(
            text(
                # A server that has just started has lost its locks. Running imports are about to take theirs again.
                f"SELECT pg_postmaster_start_time() > now() - interval '{SERVER_START_SECONDS} seconds' OR EXISTS ("
                "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted"
                " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                f" AND classid = {POSTGRES_LOCK_ID} AND objid = CAST(hashtext(:user_id) AS oid))"
            ),
            {"user_id": user_id},
        )


async def _sqlite_lock_file(user_id: str) -> str:
    """The path of an empty database beside the real one, because locking that one would get in everyone's way.

    Don't delete this file afterwards: another import could have it open, and nobody sees the lock on a deleted file.
    """
    return f"{await sqlite_file(engine)}.sync-lock-{user_id}"


@asynccontextmanager
async def _sqlite_lock(user_id: str) -> AsyncGenerator[None, None]:
    path = await _sqlite_lock_file(user_id)
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as connection:
        for _ in range(5):  # is_syncing() in another process looks like an import for a moment
            try:
                connection.execute("BEGIN EXCLUSIVE")
                break
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
            await asyncio.sleep(0.02)
        else:
            raise AlreadyImporting
        # SQLite doesn't say so if it couldn't lock the file because it may only read it
        if not os.access(path, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o666)  # a worker that runs as root must not keep the web app from locking it
        yield


@asynccontextmanager
async def _postgres_lock(user_id: str) -> AsyncGenerator[None, None]:
    locked = asyncio.get_running_loop().create_future()
    connection = asyncio.create_task(_keep_postgres_lock(user_id, locked))
    try:
        await locked
        yield
    finally:
        connection.cancel()
        await asyncio.gather(connection, return_exceptions=True)


async def _keep_postgres_lock(user_id: str, locked: asyncio.Future) -> None:
    """Hold the lock until this task is cancelled, and take it again if the connection breaks.

    Another import can start before it is taken again. That stores nothing twice, see dedup.py.
    """
    # AUTOCOMMIT and NullPool for the same reasons as in startup_lock.py
    lock_engine = create_async_engine(
        engine.url,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        connect_args={"timeout": 10, "command_timeout": 10},
    )
    lost = False
    while True:
        try:
            async with lock_engine.connect() as connection:
                # The server then notices within two minutes if this computer has lost its power or network
                await connection.execute(text("SET tcp_keepalives_idle = 30"))
                await connection.execute(text("SET tcp_keepalives_interval = 10"))
                try_lock = text(f"SELECT pg_try_advisory_lock({POSTGRES_LOCK_ID}, hashtext(:user_id))")
                for _ in range(5):  # an import that has just ended can still hold it for a moment
                    if await connection.scalar(try_lock, {"user_id": user_id}):
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise AlreadyImporting
                if not locked.done():
                    locked.set_result(None)
                lost = False
                while True:
                    await asyncio.sleep(CHECK_SECONDS)
                    # Also keeps a network such as Docker Swarm's from dropping the connection as unused
                    await connection.execute(text("SELECT 1"))
        except Exception as error:
            if not locked.done():
                locked.set_exception(error)
                return
            if not lost:
                logger.warning(f"Lost the lock of a running import ({type(error).__name__}). Taking it again...")
            lost = True
            # The server can take a while to notice that the first connection is gone
            await asyncio.sleep(CHECK_SECONDS if isinstance(error, AlreadyImporting) else RETRY_SECONDS)
