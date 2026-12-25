"""The web app and the worker starting at the same moment, each in its own process."""

import asyncio
import os
import subprocess
import sys
import uuid
from itertools import pairwise

import asyncpg
import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.startup_lock import startup_lock
from tests.conftest import POSTGRES_SERVER, REPO, SANDBOX

BASELINE = "a85115d10dba"  # the oldest version of the database that can be upgraded

# Prepares the database like the web app and the worker do, once told to. Prints when that began and ended.
START = """
import asyncio, logging, sys, time
from app.core import database

logging.basicConfig(level=logging.INFO)
prepare_database = database._prepare_database

async def timed():
    began = time.time()
    await prepare_database()
    print(began, time.time())

database._prepare_database = timed
print("ready", flush=True)
sys.stdin.readline()
asyncio.run(database.init_db())
"""

# Takes the lock and keeps it
HOLD_LOCK = """
import asyncio, sys
from app.core.database import engine
from app.core.startup_lock import startup_lock

async def hold():
    async with startup_lock(engine):
        print("holding", flush=True)
        sys.stdin.readline()

asyncio.run(hold())
"""


@pytest.fixture
def new_database():
    """The URL of a new, empty database that only this test uses."""
    name = f"smsviewer_test_{uuid.uuid4().hex}"
    if POSTGRES_SERVER is None:
        yield f"sqlite+aiosqlite:///{(SANDBOX / name).as_posix()}.db"
        return

    async def execute(sql):
        connection = await asyncpg.connect(
            POSTGRES_SERVER.set(drivername="postgresql").render_as_string(hide_password=False)
        )
        try:
            await connection.execute(sql)
        finally:
            await connection.close()

    asyncio.run(execute(f"CREATE DATABASE {name}"))
    try:
        yield POSTGRES_SERVER.set(database=name).render_as_string(hide_password=False)
    finally:
        asyncio.run(execute(f"DROP DATABASE {name} WITH (FORCE)"))


@pytest.fixture
def environment(new_database):
    """The environment for separate processes, which run in the sandbox like the tests do."""
    return {**os.environ, "DATABASE_URL": new_database, "PYTHONPATH": str(REPO)}


@pytest.fixture
def start_process(environment):
    """Call it to run some code in a separate process, which is stopped when the test ends."""
    processes = []

    def start(code):
        pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
        processes.append(subprocess.Popen([sys.executable, "-c", code], env=environment, text=True, **pipes))
        return processes[-1]

    yield start
    for process in processes:
        with process:
            process.kill()


def run_sql(url, sql):
    """Run a statement and return the first column of its rows, if it has any."""

    async def run():
        engine = create_async_engine(url)
        async with engine.begin() as connection:
            result = await connection.execute(text(sql))
            rows = result.scalars().all() if result.returns_rows else None
        await engine.dispose()
        return rows

    return asyncio.run(run())


def assert_ready_to_use(url):
    assert run_sql(url, "SELECT username FROM users WHERE role = 'admin'") == ["admin"]
    assert run_sql(url, "SELECT version_num FROM alembic_version") == ScriptDirectory(REPO / "alembic").get_heads()


@pytest.mark.parametrize("version", [None, BASELINE], ids=["new database", "old database"])
def test_processes_that_start_together_take_turns(new_database, environment, start_process, version):
    if version:
        subprocess.run(["alembic", "upgrade", version], env=environment, check=True, capture_output=True)
        run_sql(new_database, "INSERT INTO users (id, username, password_hash, role) VALUES ('1', 'admin', 'x', 'admin')")

    processes = [start_process(START) for _ in range(3)]
    for process in processes:
        assert process.stdout.readline() == "ready\n", process.stderr.read()
    for process in processes:
        process.stdin.write("\n")
        process.stdin.flush()

    turns = []
    for process in processes:
        output, log = process.communicate(timeout=60)
        assert process.returncode == 0, log
        turns.append([float(moment) for moment in output.split()])
    # Overlapping turns often do no harm, so the checks above can pass by luck
    assert all(ended <= next_began for (_, ended), (next_began, _) in pairwise(sorted(turns)))
    assert_ready_to_use(new_database)


def test_a_killed_process_does_not_block_the_next_one(new_database, start_process):
    holder = start_process(HOLD_LOCK)
    assert holder.stdout.readline() == "holding\n", holder.stderr.read()

    waiting = start_process(START)
    waiting.stdin.write("\n")
    waiting.stdin.flush()
    assert any("Waiting for it to finish" in line for line in waiting.stderr), "it did not wait"

    holder.kill()
    _, log = waiting.communicate(timeout=60)
    assert waiting.returncode == 0, log
    assert_ready_to_use(new_database)


@pytest.mark.parametrize(
    ("url", "files"),
    [
        ("sqlite+aiosqlite://", set()),
        ("sqlite+aiosqlite:///:memory:", set()),
        ("sqlite+aiosqlite:///file:name?mode=memory&uri=true", set()),
        ("sqlite+aiosqlite:///sms.db?timeout=5", {"sms.db", "sms.db.startup-lock"}),
        ("sqlite+aiosqlite:///file:sms.db?mode=rwc&uri=true", {"sms.db", "sms.db.startup-lock"}),
    ],
)
def test_sqlite_lock_file_is_beside_the_database(tmp_path, monkeypatch, url, files):
    async def lock():
        engine = create_async_engine(url)
        async with startup_lock(engine):
            pass
        await engine.dispose()

    monkeypatch.chdir(tmp_path)
    asyncio.run(lock())
    assert {path.name for path in tmp_path.iterdir()} == files
