"""Google Drive after an upgrade from version 1.3.4, with the same, different or no SECRET_KEY in each container.

The web app and the worker are real processes, as in Docker.
"""

import secrets
import time

import httpx
import pytest

from app.services import gdrive
from tests.conftest import POSTGRES_SERVER
from tests.support import connect_drive, get_json, log_in_as_first_admin
from tests.test_logging import google, start  # noqa: F401, fixtures
from tests.test_upgrade import ONE_COPY_PER_MESSAGE, Database

VERSION_1_3_4 = ONE_COPY_PER_MESSAGE
KEY, ANOTHER_KEY = secrets.token_hex(32), secrets.token_hex(32)
OLD_LOGIN = "made-up-login-0", "made-up-access-0"
NOT_SET = gdrive.NO_KEY.format("is not set")
WORKS = "success", ""


class Install:
    """A database from version 1.3.4 in which the admin has connected Google Drive, and what starts on it."""

    def __init__(self, start, google, folder):  # noqa: F811
        self._start, self._folder = start, folder
        google.logins.add(OLD_LOGIN[0])
        self.database = Database(start().environment["DATABASE_URL"])
        result = self.database.alembic("upgrade", VERSION_1_3_4)
        assert result.returncode == 0, result.stderr
        self.database.execute(
            "INSERT INTO users (id, username, role) VALUES ('ada', 'admin', 'admin')",
            "INSERT INTO app_config (id, user_id, gdrive_refresh_token, gdrive_access_token, gdrive_token_expiry,"
            " gdrive_sync_folder_id, sync_schedule) VALUES"
            " (1, 'ada', 'made-up-login-0', 'made-up-access-0', 1700000000, 'made-up-folder', '0 2 * * *')",
        )

    def _processes(self, key, settings):
        google_app = {"GCP_CLIENT_ID": "made-up-client", "GCP_CLIENT_SECRET": "made-up-client-secret"}
        return self._start(SECRET_KEY=key, **google_app, **settings)

    def web_app(self, key, **settings):
        """Start the web app, and return someone who has logged in."""
        self.web = self._processes(key, settings)
        client = httpx.Client(base_url=self.web.web_app(), timeout=30)
        if settings.get("AUTH_MODE") != "NONE":
            log_in_as_first_admin(client)
        return client

    def worker(self, key):
        """Start the worker, where every schedule is due at once. Returns its log after that sync, and how it ended."""
        before = self._last_sync()
        (self._folder / "worker_heartbeat").unlink(missing_ok=True)
        processes = self._processes(key, {})
        processes.worker()
        deadline = time.monotonic() + 30
        while (sync := self._last_sync()) == before or sync[0] == "running":
            assert time.monotonic() < deadline, "the sync never ended"
            time.sleep(0.05)
        (self._folder / "worker_heartbeat").unlink()
        processes.stop()
        return processes.log, (sync[0], sync[2] or "")

    def _last_sync(self):
        return self.database.execute("SELECT last_sync_status, last_sync_time, last_sync_error FROM app_config")[0]

    def saved(self):
        return self.database.execute("SELECT gdrive_refresh_token, gdrive_access_token FROM app_config")[0]

    def file(self):
        return b"" if POSTGRES_SERVER else open(self.database.url.partition("///")[2], "rb").read()


@pytest.fixture
def install(start, google, tmp_path):  # noqa: F811
    return Install(start, google, tmp_path)


def _drive(client):
    status = get_json(client, "/api/auth/status")
    return status["connected"], status["problem"]


def _is_encrypted(login):
    return all(text.startswith("encrypted:") for text in login)


@pytest.mark.parametrize("mode", ["BASIC", "NONE"])
def test_the_connection_is_encrypted_and_keeps_working(install, google, mode):  # noqa: F811
    assert POSTGRES_SERVER or b"made-up-login" in install.file()
    client = install.web_app(KEY, AUTH_MODE=mode)
    assert _is_encrypted(install.saved())
    assert b"made-up-login" not in install.file() and b"made-up-access" not in install.file()
    assert _drive(client) == (True, None)

    log, sync = install.worker(KEY)
    assert sync == WORKS
    assert google.requests.count("token") == 1
    assert _is_encrypted(install.saved())
    assert b"made-up-access" not in install.file()
    assert "SECRET_KEY" not in log + install.web.log
    assert get_json(client, "/api/stats")["total_sms"] == 11


def test_without_login_and_without_a_key(install, google):  # noqa: F811
    client = install.web_app("", AUTH_MODE="NONE")
    assert install.saved() == OLD_LOGIN
    assert _drive(client) == (False, NOT_SET)
    assert client.get("/api/auth/login").status_code == 400
    assert "The saved Google Drive connection can't be used, because SECRET_KEY is not set." in install.web.log
    log, sync = install.worker("")
    assert sync == ("error", NOT_SET)
    assert install.saved() == OLD_LOGIN
    assert google.requests == []

    # Setting a key is all it takes
    install.web.stop()
    client = install.web_app(KEY, AUTH_MODE="NONE")
    assert _drive(client) == (True, None)
    assert _is_encrypted(install.saved())
    assert install.worker(KEY)[1] == WORKS


@pytest.mark.parametrize(("key", "problem"), [("", NOT_SET), (ANOTHER_KEY, gdrive.OTHER_KEY)], ids=["none", "another"])
def test_a_worker_with_the_wrong_key(install, google, key, problem):  # noqa: F811
    client = install.web_app(KEY)
    saved = install.saved()
    log, sync = install.worker(key)
    assert sync == ("error", problem)
    assert f"DriveProblem: {problem}" in log
    assert ("Give the worker the same SECRET_KEY as the web app." in log) is (key == "")
    assert get_json(client, "/api/sync/status")["error"] == problem
    assert not key or key not in log

    # Nothing was lost, and the web app isn't affected
    assert install.saved() == saved
    assert google.requests == []
    assert _drive(client) == (True, None)
    assert install.worker(KEY)[1] == WORKS


def test_a_worker_with_another_key_that_starts_first(install, google):  # noqa: F811
    """What it saves must not keep the web app from reading the connection."""
    assert install.worker(ANOTHER_KEY)[1] == WORKS
    assert install.saved()[0] == OLD_LOGIN[0]
    client = install.web_app(KEY)
    assert _drive(client) == (True, None)
    assert _is_encrypted(install.saved())
    assert get_json(client, "/api/gdrive/folders") == [{"id": "made-up-folder", "name": "Backups"}]
    assert install.worker(KEY)[1] == WORKS


def test_changing_the_key(install, google):  # noqa: F811
    install.web_app(KEY)
    install.web.stop()
    client = install.web_app(ANOTHER_KEY)
    assert _drive(client) == (False, gdrive.OTHER_KEY)
    assert install.worker(ANOTHER_KEY)[1] == ("error", gdrive.OTHER_KEY)
    connect_drive(client)
    assert _drive(client) == (True, None)
    assert install.worker(ANOTHER_KEY)[1] == WORKS
