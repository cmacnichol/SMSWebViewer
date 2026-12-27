"""Async SQLAlchemy engine, session factory, and database initialization."""

from collections.abc import AsyncGenerator

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.core.logs import set_up_logging
from app.core.startup_lock import startup_lock

_settings = get_settings()

# Here because everything that runs the app loads this file, also the MCP server on its own
set_up_logging(_settings.LOG_LEVEL)

try:
    make_url(_settings.DATABASE_URL)
except (ArgumentError, ValueError):
    # These errors quote the address, which can contain a password
    raise SystemExit(
        "The app did not start, because DATABASE_URL isn't a valid address. It should look like this:\n"
        "postgresql+asyncpg://user:password@host:5432/smsviewer\n"
        "In the password, write @ as %40, : as %3A, / as %2F and % as %25."
    ) from None

# Build engine kwargs — SQLite requires check_same_thread=False
_connect_args: dict = {}
if _settings.DATABASE_URL.startswith("sqlite"):
    _connect_args["check_same_thread"] = False
    # Only one can write at a time, so wait longer than the usual 5 seconds. An import saves many times in a row.
    _connect_args["timeout"] = 30

engine = create_async_engine(
    _settings.DATABASE_URL,
    echo=False,
    hide_parameters=True,  # errors are logged, and the values can be messages, tokens or passwords
    connect_args=_connect_args,
)

async_session_maker = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def _prepare_database() -> None:
    """Run Alembic upgrades and data migrations."""
    import logging
    import asyncio
    
    logger = logging.getLogger(__name__)
    
    from sqlalchemy import inspect
    def get_tables(sync_conn):
        return inspect(sync_conn).get_table_names()
        
    async with engine.connect() as conn:
        tables = await conn.run_sync(get_tables)
        
    has_legacy = "app_config" in tables
    from app.core.db_migration import (
        BASELINE_REVISION,
        bootstrap_legacy_schema,
        recorded_revision,
        repair_missing_columns,
    )
    async with engine.connect() as conn:
        revision = await recorded_revision(conn)
    
    # Earlier versions could mark a database as up to date although it has no users table
    if has_legacy and (revision is None or "users" not in tables):
        logger.info("Legacy pre-Alembic database detected. Bootstrapping schema to baseline...")
        async with engine.begin() as conn:
            await bootstrap_legacy_schema(conn)
            
    if has_legacy and revision is None:
        logger.info("Stamping database with Alembic baseline...")
        proc = await asyncio.create_subprocess_exec(
            "alembic", "stamp", BASELINE_REVISION,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise Exception(f"Alembic stamp failed: STDERR: {stderr.decode()} STDOUT: {stdout.decode()}")

    if has_legacy:
        async with engine.begin() as conn:
            await repair_missing_columns(conn)

    logger.info("Running database migrations via Alembic...")
    proc = await asyncio.create_subprocess_exec(
        "alembic", "upgrade", "head",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise Exception(f"Alembic upgrade failed: {stderr.decode()}")
        
    logger.info(f"Alembic migrations completed successfully. Output: {stdout.decode()}")
    
    # Multi-tenant data migration
    from app.core.db_migration import run_multi_tenant_migration
    async with engine.begin() as conn:
        await run_multi_tenant_migration(conn)


async def init_db(web_app: bool = False) -> None:
    """Prepare the database, waiting if another process is already doing so."""
    async with startup_lock(engine):
        await _prepare_database()
        if web_app:
            from app.core.db_migration import encrypt_google_logins, give_admin_a_password
            await encrypt_google_logins(engine)
            if _settings.AUTH_MODE == "BASIC":
                await give_admin_a_password(engine)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an async database session."""
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()
