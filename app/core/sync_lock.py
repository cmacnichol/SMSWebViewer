"""Tells whether a sync is still running, whichever process or computer it runs on.

The database can go on saying "running" after the process that wrote it was killed. So every running sync also
holds a lock, which belongs to an open connection like the one in startup_lock.py and can't outlive its process.
"""

import asyncio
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


@asynccontextmanager
async def sync_lock(user_id: str) -> AsyncGenerator[None, None]:
    """Hold the user's lock until the end of the `with` block. Several syncs of one user can hold it at once."""
    lock = _sqlite_lock if engine.dialect.name == "sqlite" else _postgres_lock
    async with lock(user_id):
        yield


async def is_syncing(user_id: str) -> bool:
    """Whether a sync of this user is running anywhere. If that isn't certain, the answer is yes."""
    if engine.dialect.name == "sqlite":
        return await _sqlite_lock_is_held(user_id)
    async with async_session_maker() as session:
        return await session.scalar(
            text(
                # A server that has just started has lost its locks. Running syncs are about to take theirs again.
                f"SELECT pg_postmaster_start_time() > now() - interval '{SERVER_START_SECONDS} seconds' OR EXISTS ("
                "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted"
                " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                f" AND classid = {POSTGRES_LOCK_ID} AND objid = CAST(hashtext(:user_id) AS oid))"
            ),
            {"user_id": user_id},
        )


async def _sqlite_lock_file(user_id: str) -> str:
    """The path of an empty database beside the real one, because locking that one would get in everyone's way.

    Don't delete this file afterwards: another sync could have it open, and nobody sees the lock on a deleted file.
    """
    return f"{await sqlite_file(engine)}.sync-lock-{user_id}"


@asynccontextmanager
async def _sqlite_lock(user_id: str) -> AsyncGenerator[None, None]:
    path = await _sqlite_lock_file(user_id)
    # The timeout is for the moment in which _sqlite_lock_is_held() keeps others out
    with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as connection:
        connection.execute("BEGIN")
        connection.execute("SELECT * FROM sqlite_master").fetchall()  # reading takes a lock that others can share
        yield


async def _sqlite_lock_is_held(user_id: str) -> bool:
    path = await _sqlite_lock_file(user_id)
    for _ in range(5):  # another process that is checking at the same moment looks like a sync
        with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as connection:
            try:
                connection.execute("BEGIN EXCLUSIVE")
                # SQLite doesn't say so if it couldn't lock the file because it may only read it
                return not os.access(path, os.W_OK)
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
        await asyncio.sleep(0.02)
    return True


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
    """Hold the lock until this task is cancelled, and take it again if the connection breaks."""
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
                await connection.execute(
                    text(f"SELECT pg_advisory_lock_shared({POSTGRES_LOCK_ID}, hashtext(:user_id))"),
                    {"user_id": user_id},
                )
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
                logger.warning(f"Lost the lock that shows a sync is running ({type(error).__name__}). Taking it again...")
            lost = True
            await asyncio.sleep(RETRY_SECONDS)
