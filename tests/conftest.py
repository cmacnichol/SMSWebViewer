"""Runs the real app against a temporary database, with an admin, a regular user and a made-up backup.

The app reads its settings and connects its database when it is first imported, so the settings
are put in place here, while pytest loads this file and before any test can import the app.

Tests must never touch real data, so `DATABASE_URL` and every other app setting in the developer's
environment is ignored, and `.env` is never read. Set `TEST_DATABASE_URL` to use PostgreSQL.
"""

import asyncio
import contextlib
import functools
import os
import secrets
import sys
import sysconfig
import tempfile
import threading
import time
import uuid
from pathlib import Path

import asyncpg
import httpx
import pytest
from playwright.sync_api import sync_playwright
from sqlalchemy import update
from sqlalchemy.engine import make_url

from app.core.config import Settings, get_settings  # importing this reads no settings yet

FIRST_PASSWORD = "made-up-first-password"  # what the admin of a new install gets, and has to change
REPO = Path(__file__).resolve().parent.parent
_sandbox = tempfile.TemporaryDirectory(prefix="smsviewer-tests-", ignore_cleanup_errors=True)
SANDBOX = Path(_sandbox.name).resolve()

REAL_DATA = [
    os.path.normcase(os.path.abspath(path))
    for path in (REPO / ".env", REPO / "data", "/data/smsviewer.db", "/run/secrets")
]


def _refuse_real_data(event, args):
    """Python calls this before it opens any file or SQLite database."""
    if event in ("open", "sqlite3.connect") and isinstance(args[0], (str, os.PathLike)):
        path = os.path.normcase(os.path.abspath(args[0]))
        if any(path == real or path.startswith(real + os.sep) for real in REAL_DATA):
            raise RuntimeError(f"The tests must not use real data: {path}")


sys.addaudithook(_refuse_real_data)

# A new database is created on the given server and dropped afterwards, so nothing already there is touched
POSTGRES_SERVER = make_url(os.environ["TEST_DATABASE_URL"]) if os.environ.get("TEST_DATABASE_URL") else None
TEST_DATABASE_NAME = f"smsviewer_test_{uuid.uuid4().hex}"

if POSTGRES_SERVER is None:
    DATABASE_URL = f"sqlite+aiosqlite:///{(SANDBOX / TEST_DATABASE_NAME).as_posix()}.db"
elif POSTGRES_SERVER.drivername == "postgresql+asyncpg":
    DATABASE_URL = POSTGRES_SERVER.set(database=TEST_DATABASE_NAME).render_as_string(hide_password=False)
else:
    raise pytest.UsageError("TEST_DATABASE_URL must start with postgresql+asyncpg://")

for name in Settings.model_fields:
    os.environ.pop(name, None)
os.environ.update(
    DATABASE_URL=DATABASE_URL,
    AUTH_MODE="BASIC",
    SECRET_KEY=secrets.token_hex(32),
    ADMIN_PASSWORD=FIRST_PASSWORD,
    GCP_CLIENT_ID="",
    GCP_CLIENT_SECRET="",
    NO_PROXY="127.0.0.1",
    # The app runs the `alembic` command, which must be found without activating the virtual
    # environment, and must find its config although the tests run outside the repo
    PATH=sysconfig.get_path("scripts") + os.pathsep + os.environ["PATH"],
    ALEMBIC_CONFIG=str(REPO / "alembic.ini"),
)

# The app looks for `.env` in the working directory when imported
with contextlib.chdir(SANDBOX):
    from app.core import login_limits, security
    from app.core.database import engine
    from app.core.db_migration import run_multi_tenant_migration
    from app.main import app
    from app.models import Base, User

    from tests.support import GoogleStandIn, LiveApp, checked, import_backup, log_in, redirect_google

REGULAR_USERNAME = "robin"
REGULAR_PASSWORD = "made-up-password"


def pytest_report_header():
    return f"database: {'PostgreSQL' if POSTGRES_SERVER else 'SQLite'}"


@pytest.fixture(scope="session", autouse=True)
def _work_outside_the_repo():
    """Keep `.env` out of reach for the whole run, including for the `alembic` command."""
    with contextlib.chdir(SANDBOX):
        yield


@contextlib.contextmanager
def _temporary_postgres_database(name=TEST_DATABASE_NAME):
    async def execute(sql):
        server = POSTGRES_SERVER.set(drivername="postgresql").render_as_string(hide_password=False)
        connection = await asyncpg.connect(server)
        try:
            await connection.execute(sql)
        finally:
            await connection.close()

    asyncio.run(execute(f"CREATE DATABASE {name}"))
    try:
        yield
    finally:
        asyncio.run(execute(f"DROP DATABASE {name} WITH (FORCE)"))


def _path_in_sandbox(path):
    """Stands in for `Path` where the app writes to /tmp, a folder Windows doesn't have."""
    path = Path(path)
    return SANDBOX / path.relative_to("/tmp") if path.is_relative_to("/tmp") else path


@pytest.fixture(scope="session")
def live_app(_work_outside_the_repo):
    """The running app, started once per test run, including its real database migrations."""
    security.pwd_context.update(bcrypt__rounds=4)  # the slow default protects real passwords only
    database = _temporary_postgres_database() if POSTGRES_SERVER else contextlib.nullcontext()
    with database, pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.gdrive.Path", _path_in_sandbox)
        patch.setattr("app.core.sync_lock.SERVER_START_SECONDS", 0)
        with LiveApp(app, on_stop=engine.dispose) as running:
            yield running


async def _reset_database():
    async with engine.begin() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            await connection.execute(table.delete())
        await run_multi_tenant_migration(connection)  # creates the default admin, as a new install does
        # As if the admin had chosen this password. The first login of a new install is in test_first_login.py
        await connection.execute(update(User).values(password_hash=security.get_password_hash("admin")))


@pytest.fixture
def new_client(live_app):
    """Call it to get a separate browser session, starting from an empty database in each test."""
    live_app.run(_reset_database())
    login_limits.addresses.clear()
    login_limits.accounts.clear()
    with contextlib.ExitStack() as clients:
        yield lambda: clients.enter_context(httpx.Client(base_url=live_app.url, timeout=30))


@pytest.fixture
def anonymous(new_client):
    """Someone who hasn't logged in."""
    return new_client()


@pytest.fixture
def admin(new_client):
    """The default admin, logged in."""
    client = new_client()
    checked(log_in(client, "admin", "admin"))
    return client


@pytest.fixture
def regular_user(admin, new_client):
    """A regular user created by the admin, logged in."""
    account = {"username": REGULAR_USERNAME, "password": REGULAR_PASSWORD, "role": "user"}
    checked(admin.post("/api/user/create", json=account))
    client = new_client()
    checked(log_in(client, REGULAR_USERNAME, REGULAR_PASSWORD))
    return client


@pytest.fixture
def admin_backup(admin):
    """The admin has imported the main made-up backup. Returns what each import reported."""
    return import_backup(admin, "messages.xml"), import_backup(admin, "calls.xml")


@pytest.fixture
def regular_user_backup(regular_user):
    """The regular user has imported a different made-up backup. Returns what each import reported."""
    return import_backup(regular_user, "other-messages.xml"), import_backup(regular_user, "other-calls.xml")


@pytest.fixture
def google(live_app, monkeypatch):
    """A stand-in for Google. Everything that Google's library sends to Google goes there instead."""
    with GoogleStandIn() as server:
        threading.Thread(target=server.serve_forever, args=[0.05], daemon=True).start()

        redirect_google(server, monkeypatch.setattr)
        monkeypatch.setattr(get_settings(), "GCP_CLIENT_ID", "made-up-client")
        monkeypatch.setattr(get_settings(), "GCP_CLIENT_SECRET", "made-up-client-secret")
        yield server
        server.shutdown()


@pytest.fixture(scope="module")
def browser():
    """The installed Google Chrome, without a window.

    It is stopped after each test file, because nothing can call `asyncio.run` while it is running.
    """
    with sync_playwright() as playwright:
        yield playwright.chromium.launch(channel="chrome")


def _wait_for_function(page, expression, *, arg=None, timeout=30_000):
    """Stands in for Playwright's own, which needs `eval` while it waits. The page's security policy refuses that."""
    deadline = time.monotonic() + timeout / 1000
    while not page.evaluate(expression, arg):
        assert time.monotonic() < deadline, f"This never became true: {expression}"
        page.wait_for_timeout(10)


@contextlib.contextmanager
def _open_tab(browser, live_app, admin, is_blocked=lambda url: False):
    """A browser tab in which the admin is logged in. The test fails if the page breaks its own security policy."""
    with browser.new_context(base_url=live_app.url) as context:
        context.route(lambda url: not url.startswith(live_app.url) or is_blocked(url), lambda route: route.abort())
        context.add_cookies([{"name": "access_token", "value": admin.cookies["access_token"], "url": live_app.url}])
        page = context.new_page()
        page.wait_for_function = functools.partial(_wait_for_function, page)
        page.refused = []
        page.on("console", lambda line: "Content Security Policy" in line.text and page.refused.append(line.text))
        yield page
        assert page.refused == []


@pytest.fixture
def page(browser, live_app, admin):
    """A browser tab in which the admin is logged in. It can reach the app and nothing else.

    It doesn't get the bundled libraries, such as Bootstrap, so the page has no styling, and its dialogs are always
    visible. `complete_page` has them.
    """
    with _open_tab(browser, live_app, admin, is_blocked=lambda url: "/static/vendor/" in url) as page:
        yield page


@pytest.fixture
def complete_page(browser, live_app, admin):
    """The same with the libraries, as people see it."""
    with _open_tab(browser, live_app, admin) as page:
        yield page
