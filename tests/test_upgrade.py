"""Starting the app on a database made by an earlier version keeps everything in it.

Each test makes its own database with the earlier migrations, then starts the app on it the way a
container does, in a separate process.
"""

import asyncio
import os
import subprocess
import sys
import uuid

import bcrypt
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import POSTGRES_SERVER, REPO, SANDBOX, _temporary_postgres_database
from tests.support import checked, get_json, log_in
from tests.test_logging import google, start  # noqa: F401, fixtures

BASELINE = "a85115d10dba"
ONE_COPY_PER_MESSAGE = "c4f30b2d9f8e"  # the last version where a message could belong to only one user
NO_MARKED_ACCOUNTS = "e6b74d8f2c5a"  # the last version that let people keep the password "admin"
TABLES = ("users", "api_tokens", "app_config", "sms", "mms", "mms_parts", "calls")

START = "import asyncio; from app.core.database import init_db; asyncio.run(init_db())"
# Upgrades like START does, but dies right after the first statement that begins with the given text
UPGRADE_AND_DIE = """
import os, sys
from alembic.config import main
from sqlalchemy import event
from sqlalchemy.engine import Engine

@event.listens_for(Engine, "after_cursor_execute")
def interrupt(connection, cursor, statement, *_):
    if statement.strip().startswith(sys.argv[1]):
        os._exit(9)

main(["upgrade", "head"])
"""


class Database:
    def __init__(self, url):
        self.url = url

    def python(self, code, *arguments):
        environment = {**os.environ, "DATABASE_URL": self.url, "PYTHONPATH": str(REPO)}
        return subprocess.run(
            [sys.executable, "-c", code, *arguments], env=environment, capture_output=True, text=True, timeout=60
        )

    def alembic(self, *arguments):
        return self.python("from alembic.config import main; main()", *arguments)

    def start_app(self):
        result = self.python(START)
        assert result.returncode == 0, result.stderr

    def execute(self, *statements):
        """Run the statements in one transaction and return the rows of the last one."""

        async def run():
            engine = create_async_engine(self.url)
            try:
                async with engine.begin() as connection:
                    for statement in statements:
                        result = await connection.execute(text(statement))
                    return [tuple(row) for row in result] if result.returns_rows else None
            finally:
                await engine.dispose()

        return asyncio.run(run())

    def contents(self):
        """Everything that all versions have."""
        columns = {
            "users": "id, username, password_hash, oidc_sub, role",
            "app_config": "id, user_id, gdrive_refresh_token, gdrive_access_token, gdrive_token_expiry, gdrive_sync_folder_id,"
            " sync_schedule, last_sms_modified, last_calls_modified, last_sync_status, last_sync_time, last_sync_error,"
            " last_sync_stats",
            "mms": "id, user_id, hash, address, normalized_address, contact_name, date_ms, readable_date, msg_box, subject, body,"
            " ct_t, created_at",
        }
        return {table: self.execute(f"SELECT {columns.get(table, '*')} FROM {table} ORDER BY id") for table in TABLES}

    def must_change_password(self):
        return {user for user, marked in self.execute("SELECT id, must_change_password FROM users") if marked}

    def drive_marks(self):
        """For each user, whether the app remembers having imported the newest messages and calls from Google Drive."""
        rows = self.execute("SELECT user_id, last_sms_modified, last_calls_modified FROM app_config")
        return {user: (messages is not None, calls is not None) for user, messages, calls in rows}


@pytest.fixture
def database():
    """A new, empty database."""
    name = f"smsviewer_test_{uuid.uuid4().hex}"
    if POSTGRES_SERVER is None:
        yield Database(f"sqlite+aiosqlite:///{(SANDBOX / name).as_posix()}.db")
    else:
        with _temporary_postgres_database(name):
            yield Database(POSTGRES_SERVER.set(database=name).render_as_string(hide_password=False))


def _hash(password):
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()


DEFAULT_PASSWORD = _hash("admin")


def _message(table, message_id, user, message_hash):
    kind = {"sms": "type", "mms": "msg_box"}[table]
    return (
        f"INSERT INTO {table} (id, user_id, hash, address, normalized_address, date_ms, {kind}, body)"
        f" VALUES ({message_id}, '{user}', '{message_hash}', '+14155550101', '+14155550101', 1710504000000, 1, 'Hi 🌮')"
    )


def _call(call_id, user, call_hash):
    return (
        "INSERT INTO calls (id, user_id, hash, number, normalized_number, date_ms, duration, type)"
        f" VALUES ({call_id}, '{user}', '{call_hash}', '+14155550101', '+14155550101', 1710504000000, 60, 1)"
    )


def _fill(database, *, users=("ada", "ben", "cleo")):
    """Ada has messages and a call, Ben has only messages, and Cleo's import was skipped as a duplicate.

    Ada, the admin, still has the password "admin".
    """
    picture = "'\\x89504e470d0a1a0a'" if POSTGRES_SERVER else "x'89504e470d0a1a0a'"
    accounts = [
        statement
        for config_id, user in enumerate(users, start=1)
        for statement in (
            "INSERT INTO users (id, username, password_hash, role) VALUES"
            f" ('{user}', '{user}', '{DEFAULT_PASSWORD if user == 'ada' else 'made-up'}',"
            f" '{'admin' if user == 'ada' else 'user'}')",
            "INSERT INTO app_config (id, user_id, sync_schedule, last_sms_modified, last_calls_modified)"
            f" VALUES ({config_id}, '{user}', 'manual', '2024-03-21T00:00:00.000Z', '2024-03-21T00:00:00.000Z')",
        )
    ]
    messages = [
        _message("sms", 1, "ada", "a1"),
        _message("mms", 1, "ada", "a2"),
        f"INSERT INTO mms_parts (id, mms_id, seq, content_type, name, data) VALUES (1, 1, 0, 'image/png', 'a', {picture})",
        "INSERT INTO mms_parts (id, mms_id, seq, content_type, text) VALUES (2, 1, 1, 'text/plain', 'Hi 🌮')",
        _call(1, "ada", "a3"),
    ]
    if "ben" in users:
        messages += [_message("sms", 2, "ben", "b1"), _message("mms", 2, "ben", "b2")]
    database.execute(*accounts, *messages)


def _migrate(database, version, **options):
    result = database.alembic("upgrade", version)
    assert result.returncode == 0, result.stderr
    _fill(database, **options)
    return database


@pytest.fixture
def old_database(database):
    """A database at the last version where a message could belong to only one user, with messages for two users."""
    return _migrate(database, ONE_COPY_PER_MESSAGE)


def _without_drive_marks(contents):
    return {**contents, "app_config": [row[:7] + row[9:] for row in contents["app_config"]]}


def _assert_each_user_can_have_a_copy(database):
    copies = _message("sms", 101, "cleo", "a1"), _message("mms", 101, "cleo", "a2"), _call(101, "cleo", "a3")
    database.execute(*copies)
    for again in (_message("sms", 102, "cleo", "a1"), _message("mms", 102, "cleo", "a2"), _call(102, "cleo", "a3")):
        with pytest.raises(IntegrityError):
            database.execute(again)


def test_upgrading_keeps_everything(old_database):
    before = old_database.contents()

    old_database.start_app()

    assert _without_drive_marks(old_database.contents()) == _without_drive_marks(before)
    _assert_each_user_can_have_a_copy(old_database)


def test_starting_again_changes_nothing(old_database):
    old_database.start_app()
    old_database.execute("UPDATE app_config SET last_sms_modified = '2024-03-22T00:00:00.000Z'")
    before = old_database.contents()

    old_database.start_app()

    assert old_database.contents() == before


@pytest.mark.parametrize(
    ("version", "last_statement"),
    [
        (BASELINE, "ALTER TABLE app_config"),
        (ONE_COPY_PER_MESSAGE, "CREATE UNIQUE INDEX ix_mms"),
        (ONE_COPY_PER_MESSAGE, "UPDATE app_config"),
        (ONE_COPY_PER_MESSAGE, "DROP INDEX ix_mms"),
        (ONE_COPY_PER_MESSAGE, "CREATE INDEX ix_mms_parts"),
        (ONE_COPY_PER_MESSAGE, "ALTER TABLE users"),
        (ONE_COPY_PER_MESSAGE, "UPDATE users"),
        (ONE_COPY_PER_MESSAGE, "CREATE TABLE login_sessions"),
    ],
)
def test_an_interrupted_upgrade_changes_nothing_and_can_start_again(database, version, last_statement):
    before = _migrate(database, version).contents()

    assert database.python(UPGRADE_AND_DIE, last_statement).returncode == 9

    assert database.contents() == before
    with pytest.raises(IntegrityError):
        database.execute(_message("sms", 101, "cleo", "a1"))
    database.start_app()
    _assert_each_user_can_have_a_copy(database)
    assert database.must_change_password() == {"ada"}


def test_upgrading_from_before_alembic(database):
    """These have no record of their version, and the oldest rows have no owner."""
    before = _migrate(database, BASELINE).contents()
    database.execute(
        "DROP TABLE alembic_version",
        *(f"UPDATE {table} SET user_id = NULL WHERE user_id = 'ada'" for table in ("sms", "mms", "calls")),
    )

    database.start_app()

    after = database.contents()  # the unowned rows belong to the admin, Ada, again
    unchanged = ("users", "sms", "mms", "mms_parts", "calls")
    assert {table: after[table] for table in unchanged} == {table: before[table] for table in unchanged}
    assert database.execute("SELECT expires_at FROM api_tokens") == []
    assert database.execute("SELECT DISTINCT notify_on_failure FROM app_config") in ([(True,)], [(1,)])
    _assert_each_user_can_have_a_copy(database)
    assert database.must_change_password() == {"ada"}


@pytest.mark.parametrize("version", [BASELINE, ONE_COPY_PER_MESSAGE, NO_MARKED_ACCOUNTS])
def test_accounts_that_still_have_the_old_default_password_must_change_it(database, version):
    _migrate(database, version)
    others = {"dana": "'admin'", "eve": "NULL", "finn": "''", "gus": f"'{_hash('Admin')}'", "hal": f"'{_hash('admin')}'"}
    for user, password_hash in others.items():
        database.execute(
            f"INSERT INTO users (id, username, password_hash, role) VALUES ('{user}', '{user}', {password_hash}, 'user')"
        )

    database.start_app()
    assert database.must_change_password() == {"ada", "hal"}

    # Only the upgrade does this, not every start
    database.execute("UPDATE users SET must_change_password = false")
    database.start_app()
    assert database.must_change_password() == set()


@pytest.mark.parametrize("password", ["admin", "made-up-changed-password"])
def test_logging_in_after_the_upgrade(start, password):  # noqa: F811
    processes = start(ADMIN_PASSWORD="made-up-unused-password")
    database = Database(processes.environment["DATABASE_URL"])
    _migrate(database, ONE_COPY_PER_MESSAGE, users=("ada",))
    database.execute(f"UPDATE users SET password_hash = '{_hash(password)}'")

    with httpx.Client(base_url=processes.web_app(), timeout=30) as client:
        assert log_in(client, "ada", "made-up-unused-password").status_code == 400
        checked(log_in(client, "ada", password))
        if password == "admin":
            assert client.get("/api/stats").status_code == 403
            change = {"current_password": "admin", "new_password": "made-up-new-password"}
            checked(client.put("/api/user/password", json=change))
        assert get_json(client, "/api/stats")["total_sms"] == 1
    assert "First login" not in processes.log


def test_a_drive_backup_is_imported_again_only_if_some_of_it_may_have_been_skipped(old_database):
    old_database.start_app()
    # Ben may have messages that Ada was refused, and the other way round. Only Ada has calls, so none
    # of hers were skipped. Cleo has nothing at all.
    assert old_database.drive_marks() == {"ada": (False, True), "ben": (False, False), "cleo": (False, False)}


def test_a_single_users_drive_backup_is_not_downloaded_again(database):
    _migrate(database, ONE_COPY_PER_MESSAGE, users=("ada",))

    database.start_app()

    assert database.drive_marks() == {"ada": (True, True)}


def test_the_upgrade_can_be_undone_while_nobody_shares_a_message(old_database):
    old_database.start_app()
    before = old_database.contents()

    result = old_database.alembic("downgrade", ONE_COPY_PER_MESSAGE)

    assert result.returncode == 0, result.stderr
    assert old_database.contents() == before
    with pytest.raises(IntegrityError):
        old_database.execute(_message("sms", 101, "cleo", "a1"))


@pytest.mark.parametrize("copy", [_message("sms", 101, "cleo", "a1"), _call(101, "cleo", "a3")], ids=["text", "call"])
def test_undoing_the_upgrade_never_deletes_a_copy(old_database, copy):
    old_database.start_app()
    old_database.execute(copy)
    before = old_database.contents()

    result = old_database.alembic("downgrade", ONE_COPY_PER_MESSAGE)

    assert result.returncode != 0
    assert "Nothing was changed. Two users have the same entry" in result.stderr
    assert old_database.contents() == before
    # The app still works as before the attempt
    old_database.start_app()
    old_database.execute(_message("mms", 101, "cleo", "a2"))
