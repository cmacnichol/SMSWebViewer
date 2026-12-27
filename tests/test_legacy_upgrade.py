"""Databases from earlier versions get everything the current version needs, and keep their data.

The app connects its database when it is first imported, so each start runs the app's database setup in a
separate process, on a new temporary database.
"""

import asyncio
import contextlib
import os
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import asyncpg
import bcrypt
import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.models import AppConfig, Base, User
from tests.conftest import POSTGRES_SERVER, REPO, SANDBOX
from tests.support import ADA, BEN, CLEO

BASELINE = "a85115d10dba"
ADDS_EXPIRES_AT = "b3f29a1c8e7d"
ADDS_NOTIFICATIONS = "c4f30b2d9f8e"
DEFAULT_PASSWORD = bcrypt.hashpw(b"admin", bcrypt.gensalt(4)).decode()  # what those versions gave the admin

# (the version that created the database, the revision recorded in it, columns added since)
NOT_MARKED, MARKED_WITH_NOTHING = None, ""
OLD_DATABASES = {
    "version 1.0": ("1.0", NOT_MARKED, []),
    "version 1.1": ("1.1", NOT_MARKED, []),
    "version 1.1, marking was cut short": ("1.1", MARKED_WITH_NOTHING, []),
    "version 1.0, wrongly marked": ("1.0", ADDS_NOTIFICATIONS, []),
    "version 1.1, wrongly marked by 1.2": ("1.1", ADDS_EXPIRES_AT, []),
    "version 1.1, wrongly marked by 1.3": ("1.1", ADDS_NOTIFICATIONS, []),
    "baseline": ("1.1", BASELINE, []),
    # SQLite keeps the columns that a migration added before it was cut short
    "baseline, first migration was cut short": ("1.1", BASELINE, ["api_tokens.expires_at TIMESTAMP"]),
    "baseline, second migration was cut short": (
        "1.1",
        ADDS_EXPIRES_AT,
        ["api_tokens.expires_at TIMESTAMP", "app_config.notification_urls TEXT"],
    ),
}


class Database:
    def __init__(self, url):
        self.url = url

    def run(self, action):
        """Call `action` with a connection, and save what it changes."""

        async def connect():
            engine = create_async_engine(self.url, poolclass=NullPool)
            async with engine.begin() as connection:
                return await connection.run_sync(action)

        return asyncio.run(connect())

    def execute(self, *statements):
        self.run(lambda connection: [connection.execute(sa.text(statement)) for statement in statements])

    def _command(self, *arguments):
        environment = {**os.environ, "DATABASE_URL": self.url, "PYTHONPATH": str(REPO)}
        done = subprocess.run(
            [sys.executable, *arguments], cwd=SANDBOX, env=environment, capture_output=True, text=True, timeout=120
        )
        assert done.returncode == 0, done.stderr

    def start_app(self):
        self._command("-c", "import asyncio; from app.core.database import init_db; asyncio.run(init_db())")

    def run_all_migrations(self):
        self._command("-m", "alembic", "upgrade", "head")

    def rows(self, tables):
        def read(connection):
            return {
                table.name: [tuple(row) for row in connection.execute(sa.select(table).order_by(*table.primary_key))]
                for table in tables
            }

        return self.run(read)

    def contents(self):
        """Every table's columns, indexes and rows."""

        def read(connection):
            inspector, metadata = sa.inspect(connection), sa.MetaData()
            metadata.reflect(connection)
            return {
                name: (
                    {c["name"]: (str(c["type"]), c["nullable"], c["default"]) for c in inspector.get_columns(name)},
                    sorted((i["name"], i["unique"], i["column_names"]) for i in inspector.get_indexes(name)),
                    connection.execute(sa.select(*(table.c[key] for key in sorted(table.c.keys())))).all(),
                )
                for name, table in metadata.tables.items()
            }

        return self.run(read)


@contextlib.contextmanager
def temporary_database():
    name = f"smsviewer_test_{uuid.uuid4().hex}"
    if POSTGRES_SERVER is None:
        yield Database(f"sqlite+aiosqlite:///{(SANDBOX / name).as_posix()}.db")
        return

    async def execute(sql):
        server = POSTGRES_SERVER.set(drivername="postgresql").render_as_string(hide_password=False)
        connection = await asyncpg.connect(server)
        try:
            await connection.execute(sql)
        finally:
            await connection.close()

    asyncio.run(execute(f"CREATE DATABASE {name}"))
    try:
        yield Database(POSTGRES_SERVER.set(database=name).render_as_string(hide_password=False))
    finally:
        asyncio.run(execute(f"DROP DATABASE {name} WITH (FORCE)"))


def tables_before_alembic(version):
    """The tables that version 1.0 or 1.1 created, copied from the models at tags v1.0.1 and v1.1.8."""
    metadata = sa.MetaData()
    accounts = version == "1.1"
    size = 255 if accounts else 32  # of phone numbers

    def owner():
        return [sa.Column("user_id", sa.ForeignKey("users.id"), index=True, nullable=True)] if accounts else []

    def message_columns():
        return [
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            *owner(),
            sa.Column("hash", sa.String(64), unique=True, index=True, nullable=False),
            sa.Column("contact_name", sa.String(255)),
            sa.Column("date_ms", sa.BigInteger, nullable=False),
            sa.Column("readable_date", sa.String(64)),
            sa.Column("created_at", sa.DateTime, server_default=sa.func.now(), nullable=False),
        ]

    def phone_number(name):
        return sa.Column(name, sa.String(size), index=True, nullable=False)

    if accounts:
        sa.Table(
            "users",
            metadata,
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("username", sa.String, unique=True, index=True, nullable=False),
            sa.Column("password_hash", sa.String),
            sa.Column("oidc_sub", sa.String, unique=True, index=True),
            sa.Column("role", sa.String, nullable=False),
        )
        sa.Table(
            "api_tokens",
            metadata,
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("user_id", sa.ForeignKey("users.id")),
            sa.Column("token_hash", sa.String, unique=True, index=True, nullable=False),
            sa.Column("is_global", sa.Boolean, nullable=False),
            sa.Column("description", sa.String, nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False),
        )
    sync_state = ["sms_modified", "calls_modified", "sync_status", "sync_time", "sync_error", "sync_stats"]
    sa.Table(
        "app_config",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        *owner(),
        sa.Column("gdrive_refresh_token", sa.String),
        sa.Column("gdrive_access_token", sa.String),
        sa.Column("gdrive_token_expiry", sa.Float),
        sa.Column("gdrive_sync_folder_id", sa.String),
        sa.Column("sync_schedule", sa.String, nullable=False),
        *(sa.Column(f"last_{name}", sa.String) for name in sync_state if accounts),
    )
    sa.Table(
        "sms",
        metadata,
        *message_columns(),
        phone_number("address"),
        phone_number("normalized_address"),
        sa.Column("type", sa.SmallInteger, nullable=False),
        sa.Column("body", sa.Text),
        sa.Column("read", sa.SmallInteger),
        sa.Column("status", sa.SmallInteger),
        sa.Column("service_center", sa.String(size)),
        sa.Column("sub_id", sa.Integer),
    )
    sa.Table(
        "mms",
        metadata,
        *message_columns(),
        phone_number("address"),
        phone_number("normalized_address"),
        sa.Column("msg_box", sa.SmallInteger, nullable=False),
        sa.Column("subject", sa.Text),
        sa.Column("body", sa.Text),
        sa.Column("ct_t", sa.String(64)),
    )
    sa.Table(
        "mms_parts",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("mms_id", sa.ForeignKey("mms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.SmallInteger, nullable=False),
        sa.Column("content_type", sa.String(128), nullable=False),
        sa.Column("name", sa.String(255)),
        sa.Column("text", sa.Text),
        sa.Column("data", sa.LargeBinary),
    )
    sa.Table(
        "calls",
        metadata,
        *message_columns(),
        phone_number("number"),
        phone_number("normalized_number"),
        sa.Column("duration", sa.Integer, nullable=False),
        sa.Column("type", sa.SmallInteger, nullable=False),
        sa.Column("presentation", sa.SmallInteger),
    )
    return metadata.sorted_tables


def fill(database, tables, version):
    """Create the tables and add made-up messages, calls, settings and, if there are any, accounts."""
    owner = {"user_id": "robin"} if version == "1.1" else {}
    to_ada = {**owner, "address": ADA, "normalized_address": ADA, "contact_name": "Ada", "date_ms": 1700000000000}
    rows = {
        "users": [
            {"id": "admin", "username": "admin", "password_hash": DEFAULT_PASSWORD, "role": "admin"},
            {"id": "robin", "username": "robin", "password_hash": "made-up-hash", "role": "user"},
        ],
        "api_tokens": [
            {
                **owner,
                "id": "token",
                "token_hash": "made-up-hash",
                "is_global": False,
                "description": "assistant",
                "created_at": sa.func.now(),
            }
        ],
        "app_config": [{**owner, "id": 1, "gdrive_sync_folder_id": "folder", "sync_schedule": "0 5 * * *"}],
        "sms": [{**to_ada, "hash": "sms-1", "type": 1, "body": "hello"}, {**to_ada, "hash": "sms-2", "type": 2}],
        "mms": [{**to_ada, "id": 1, "hash": "mms-1", "msg_box": 1, "address": BEN, "normalized_address": BEN}],
        "mms_parts": [{"mms_id": 1, "seq": 0, "content_type": "image/png", "data": b"\x89PNG"}],
        "calls": [
            {**owner, "hash": "call-1", "number": CLEO, "normalized_number": CLEO, "date_ms": 1, "duration": 5, "type": 1}
        ],
    }

    def create(connection):
        for table in tables:
            table.create(connection)
            for row in rows[table.name]:
                connection.execute(table.insert().values(row))

    database.run(create)


def start_twice(database, version=None, recorded=NOT_MARKED, added_columns=()):
    tables = tables_before_alembic(version) if version else []
    fill(database, tables, version)
    if recorded is not NOT_MARKED:
        database.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
    if recorded:
        database.execute(f"INSERT INTO alembic_version VALUES ('{recorded}')")
    for column in added_columns:
        database.execute(f"ALTER TABLE {column.replace('.', ' ADD COLUMN ')}")

    data_before = database.rows(tables)
    database.start_app()
    data_after, after_one_start = database.rows(tables), database.contents()
    database.start_app()
    return SimpleNamespace(
        database=database,
        data_before=data_before,
        data_after=data_after,
        after_one_start=after_one_start,
        after_two_starts=database.contents(),
    )


@pytest.fixture(scope="module")
def started():
    """Starts the app on every database at the same time, because each start takes seconds.

    Asking for a result raises the error if that one failed.
    """
    with contextlib.ExitStack() as databases, ThreadPoolExecutor() as pool:
        cases = {"new": (), **OLD_DATABASES}
        yield {
            name: pool.submit(start_twice, databases.enter_context(temporary_database()), *case)
            for name, case in cases.items()
        }


def assert_up_to_date(database):
    """The database has every column and unique index in the models, which can read every record.

    It can also find the attachments of a message without reading through all of them.
    """

    def check(connection):
        inspector = sa.inspect(connection)
        columns = {t: {column["name"] for column in inspector.get_columns(t)} for t in inspector.get_table_names()}
        assert columns.pop("alembic_version") == {"version_num"}
        assert columns == {table.name: set(table.columns.keys()) for table in Base.metadata.sorted_tables}
        for table in Base.metadata.sorted_tables:
            unique = {index["name"] for index in inspector.get_indexes(table.name) if index["unique"]}
            assert {index.name for index in table.indexes if index.unique} <= unique
        assert ["mms_id"] in [index["column_names"] for index in inspector.get_indexes("mms_parts")]

        newest = ScriptDirectory.from_config(Config(os.environ["ALEMBIC_CONFIG"])).get_current_head()
        assert connection.scalars(sa.text("SELECT version_num FROM alembic_version")).all() == [newest]
        with Session(connection) as session:
            for mapper in Base.registry.mappers:
                session.scalars(sa.select(mapper.class_)).all()

    database.run(check)


def test_a_new_database_is_set_up_once(started):
    result = started["new"].result()
    assert_up_to_date(result.database)
    assert result.after_two_starts == result.after_one_start


@pytest.mark.parametrize("name", OLD_DATABASES)
def test_an_old_database_is_fully_upgraded_and_keeps_its_data(started, name):
    result = started[name].result()
    assert_up_to_date(result.database)
    assert result.data_after == result.data_before
    assert result.after_two_starts == result.after_one_start

    def check(connection):
        with Session(connection) as session:
            settings = session.scalars(sa.select(AppConfig)).one()
            assert settings.notification_urls is None
            assert (settings.notify_on_success, settings.notify_on_failure) == (False, True)
            # Version 1.0 had no accounts, so its new admin gets a password when the web app needs one
            (admin,) = session.scalars(sa.select(User).where(User.role == "admin"))
            assert (admin.password_hash, admin.must_change_password) == (
                (DEFAULT_PASSWORD, True) if name.startswith(("version 1.1", "baseline")) else (None, False)
            )
            assert session.scalars(sa.select(User.id).where(User.must_change_password, User.role == "user")).all() == []
        for table in ("sms", "mms", "calls", "app_config"):
            without_owner = f"SELECT count(*) FROM {table} WHERE user_id IS NULL OR user_id NOT IN (SELECT id FROM users)"
            assert connection.scalar(sa.text(without_owner)) == 0

    result.database.run(check)


@pytest.mark.parametrize("name", ["version 1.0", "version 1.1"])
def test_text_longer_than_the_old_limits_fits(started, name):
    """PostgreSQL enforces the length limits that the old versions had."""
    long = "5" * 300
    started[name].result().database.execute(f"UPDATE sms SET address = '{long}'", f"UPDATE mms_parts SET name = '{long}'")


def test_a_repair_gives_the_same_columns_as_the_skipped_migrations():
    """Also when later migrations have run since, because this starts from the newest revision."""
    with temporary_database() as database:
        database.run_all_migrations()
        database.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES ('admin', 'admin', 'made-up-hash', 'admin')",
            "INSERT INTO app_config (id, user_id, sync_schedule) VALUES (1, 'admin', '0 5 * * *')",
        )
        healthy = database.contents()
        database.execute(
            "ALTER TABLE api_tokens DROP COLUMN expires_at",
            "ALTER TABLE app_config DROP COLUMN notification_urls",
            "ALTER TABLE app_config DROP COLUMN notify_on_success",
            "ALTER TABLE app_config DROP COLUMN notify_on_failure",
        )

        database.start_app()
        assert database.contents() == healthy
