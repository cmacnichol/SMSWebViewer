"""Lets only one process at a time prepare the database.

The web app and the worker are separate processes, usually in separate containers, and they can start
at the same moment. The lock belongs to an open database connection, so it can't outlive the process
that holds it, even if that process is killed.
"""

import asyncio
import logging
import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, closing

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

logger = logging.getLogger(__name__)

POSTGRES_LOCK_ID = 5301684027  # Arbitrary, but every version of the app must use the same number
RETRY_SECONDS = 0.2


@asynccontextmanager
async def startup_lock(engine: AsyncEngine) -> AsyncGenerator[None, None]:
    """Wait until no other process holds the lock, then hold it until the end of the `with` block."""
    lock = _sqlite_lock if engine.dialect.name == "sqlite" else _postgres_lock
    async with lock(engine):
        yield


@asynccontextmanager
async def _postgres_lock(engine: AsyncEngine) -> AsyncGenerator[None, None]:
    # AUTOCOMMIT, because a transaction left open here could hold up the migrations.
    # NullPool, so that leaving the `with` block closes the connection, which releases the lock.
    lock_engine = create_async_engine(engine.url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with lock_engine.connect() as connection:

        async def try_lock() -> bool:
            return await connection.scalar(text(f"SELECT pg_try_advisory_lock({POSTGRES_LOCK_ID})"))

        await _wait_for(try_lock)
        yield


async def sqlite_file(engine: AsyncEngine) -> str:
    """The path of the database, or an empty text if it is in memory, where no other process can use it."""
    # Ask SQLite for the path, because DATABASE_URL can give it in several forms
    async with engine.connect() as connection:
        return (await connection.exec_driver_sql("PRAGMA database_list")).first().file


@asynccontextmanager
async def _sqlite_lock(engine: AsyncEngine) -> AsyncGenerator[None, None]:
    path = await sqlite_file(engine)
    if not path:
        yield
        return

    # Locking the database itself would shut out the migrations, so lock an empty one beside it.
    # Don't delete that file afterwards: a process still waiting for the old file and one that
    # creates a new file could then both get the lock.
    with closing(sqlite3.connect(f"{path}.startup-lock", timeout=0, isolation_level=None)) as connection:

        async def try_lock() -> bool:
            try:
                connection.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                return False
            return True

        await _wait_for(try_lock)
        yield


async def _wait_for(try_lock: Callable[[], Awaitable[bool]]) -> None:
    if await try_lock():
        return
    logger.info("Another process is preparing the database. Waiting for it to finish...")
    while not await try_lock():
        await asyncio.sleep(RETRY_SECONDS)
