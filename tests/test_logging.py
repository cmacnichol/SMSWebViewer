"""What the web app, the worker and the MCP server write to their log. Each is a real process, as in Docker."""

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid

import httpx
import pytest
import yaml

from tests.conftest import POSTGRES_SERVER, REPO, SANDBOX, _temporary_postgres_database
from tests.support import AiClient, GoogleStandIn, checked, connect_drive, get_json, import_record, log_in
from tests.test_notifications import StandIn

# Runs the command in entrypoint.sh, but with a stand-in for Google, and prints the port
WEB_APP = """
import os, types, uvicorn
from tests.support import redirect_google

redirect_google(types.SimpleNamespace(url=os.environ["GOOGLE"]))
startup = uvicorn.Server.startup

async def startup_and_print_port(server, sockets=None):
    await startup(server, sockets)
    print(server.servers[0].sockets[0].getsockname()[1], flush=True)

uvicorn.Server.startup = startup_and_print_port
uvicorn.main(["app.main:app", "--port", "0", "--no-proxy-headers"])
"""

# Writes some lines to the log of the web app, and prints how long the slowest took
TIMED_LINES = """
import logging, time
import app.main

def seconds(text):
    began = time.perf_counter()
    logging.getLogger("app.api.user_auth").warning(text)
    return time.perf_counter() - began

seconds("the first one takes longer")
texts = ("x", "[", "'", "a=1 ", "http://a/", "\\n", "\\x1b[1m", "🌮", "\\ud800")
print(max(seconds((text * 65536)[:65536]) for text in texts))
"""


def _wait_until(condition):
    deadline = time.monotonic() + 60
    while not condition():
        assert time.monotonic() < deadline, "this took too long"
        time.sleep(0.05)


class Processes:
    """The web app and the worker, with a new database. Each writes to files of its own."""

    def __init__(self, environment, folder):
        self.environment = environment | dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(folder))
        self._folder = folder
        self._running = {}

    def _start(self, name, *command):
        with open(self._folder / f"{name}-output", "wb") as output, open(self._folder / f"{name}-log", "wb") as log:
            command = [sys.executable, *command]
            self._running[name] = subprocess.Popen(command, env=self.environment, stdout=output, stderr=log)

    def _read(self, kind):
        files = (self._folder / f"{name}-{kind}" for name in self._running)
        return "".join(file.read_text(encoding="utf-8", errors="replace") for file in files)

    @property
    def log(self):
        return self._read("log")

    @property
    def output(self):
        return self._read("output")

    def web_app(self):
        """Start the web app and return its address."""
        self._start("web", "-c", WEB_APP)
        _wait_until(lambda: self.output or self._running["web"].poll() is not None)
        return f"http://127.0.0.1:{self.output.split()[0]}"

    def worker(self):
        """Start the worker and wait until it has looked at the schedules. Every schedule is due at once."""
        self._start("worker", "-m", "tests.sync_process", "worker")
        _wait_until(lambda: (self._folder / "worker_heartbeat").exists())

    def stop(self):
        for process in self._running.values():
            process.kill()
            process.wait()


@contextlib.contextmanager
def _running(server):
    with server:
        threading.Thread(target=server.serve_forever, args=[0.05], daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def google():
    with _running(GoogleStandIn()) as google:
        yield google


@pytest.fixture
def notification_service():
    with _running(StandIn()) as service:
        yield service


@pytest.fixture
def start(tmp_path, google):
    """Call it with settings, to get the processes that have them."""
    name = f"smsviewer_test_{uuid.uuid4().hex}"
    if POSTGRES_SERVER:
        database = _temporary_postgres_database(name)
        url = POSTGRES_SERVER.set(database=name).render_as_string(hide_password=False)
    else:
        database = contextlib.nullcontext()
        url = f"sqlite+aiosqlite:///{(SANDBOX / name).as_posix()}.db"
    environment = os.environ | {"DATABASE_URL": url, "PYTHONPATH": str(REPO), "GOOGLE": google.url}

    with database, contextlib.ExitStack() as cleanup:

        def start_processes(**settings):
            processes = Processes(environment | settings, tmp_path)
            cleanup.callback(lambda: print(processes.log))
            cleanup.callback(processes.stop)
            return processes

        yield start_processes


@pytest.mark.parametrize(
    ("settings", "shown"),
    [
        ({}, {"INFO", "WARNING"}),
        ({"LOG_LEVEL": "debug"}, {"DEBUG", "INFO", "WARNING"}),
        ({"LOG_LEVEL": "Warning"}, {"WARNING"}),
    ],
    ids=["not set", "debug", "warning"],
)
def test_the_log_level_applies_to_the_web_app_and_the_worker(start, settings, shown):
    processes = start(**settings)
    checked(httpx.get(f"{processes.web_app()}/health"))
    processes.worker()

    lines = processes.log.splitlines()
    levels = [re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \[(\w+)\] ", line) for line in lines]
    assert {level[1] for level in levels if level} == shown
    for level, line in [
        ("WARNING", "app.main: GCP OAuth Credentials are MISSING or MALFORMED in .env!"),
        ("INFO", "app.main: Starting SMS Web Viewer..."),
        ("INFO", "app.worker: Starting background worker scheduler..."),
        ("INFO", "uvicorn.error: Application startup complete."),
        ("INFO", "apscheduler.scheduler: Scheduler started"),
        ("DEBUG", "apscheduler.scheduler: Looking for jobs to run"),
    ]:
        found = [one for one in lines if line in one]
        assert (len(found) == 1 and f" [{level}] {line}" in found[0]) if level in shown else not found
    assert processes.log.count('"GET /health HTTP/1.1" 200') == ("INFO" in shown)
    assert len(processes.output.splitlines()) == 1, "only the port"


START_COMMANDS = ["import app.main", "import app.worker", "import app.core.mcp_server"]


def _refusal(start_command, folder, **settings):
    """What the app writes when it doesn't start because of a setting."""
    environment = os.environ | {"PYTHONPATH": str(REPO)} | settings
    command = [sys.executable, "-c", start_command]
    result = subprocess.run(command, env=environment, cwd=folder, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert "The app did not start" in result.stderr
    assert "Traceback" not in result.stderr
    return result.stderr


@pytest.mark.parametrize("start_command", START_COMMANDS)
def test_an_unknown_log_level_stops_the_app(tmp_path, start_command):
    refusal = _refusal(start_command, tmp_path, LOG_LEVEL="verbose")
    assert "LOG_LEVEL is verbose. It must be one of these: DEBUG, INFO, WARNING, ERROR, CRITICAL." in refusal


@pytest.mark.parametrize("start_command", START_COMMANDS)
@pytest.mark.parametrize("address", ["//me:private-password@host/db", "a+b://me:x@y:private-password@host:1/db"])
def test_a_mistake_in_the_database_address_is_reported_without_the_password(tmp_path, start_command, address):
    assert "private-" not in _refusal(start_command, tmp_path, DATABASE_URL=address)


def test_every_documented_setup_passes_the_log_level_on():
    compose = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    stack = (REPO / "docker-stack.yml").read_text(encoding="utf-8")
    for services in (yaml.safe_load(compose)["services"], yaml.safe_load(stack)["services"]):
        for name in services.keys() - {"db"}:
            assert "LOG_LEVEL=${LOG_LEVEL:-INFO}" in services[name]["environment"]

    readme = (REPO / "README.md").read_text(encoding="utf-8")
    example = yaml.safe_load(re.search(r"```yaml\n(services:.*?)```", readme, re.DOTALL)[1])["services"]
    assert [service["environment"]["LOG_LEVEL"] for service in example.values()] == ["${LOG_LEVEL:-INFO}"] * 2
    assert "- `LOG_LEVEL` - " in readme
    assert "\nLOG_LEVEL=INFO\n" in (REPO / ".env.example").read_text(encoding="utf-8")


def test_a_line_takes_next_to_no_time_whatever_is_in_it(tmp_path):
    environment = os.environ | {"PYTHONPATH": str(REPO)}
    command = [sys.executable, "-c", TIMED_LINES]
    result = subprocess.run(command, env=environment, cwd=tmp_path, capture_output=True, timeout=300)
    assert float(result.stdout) < 0.1, "seconds"


def _message(body, **attributes):
    return {"address": "+14155550123", "date": "1710504000000", "type": "1", "body": body} | attributes


def test_nothing_private_is_logged_at_any_level(start, google, notification_service):
    """Do everything that involves something private, also in ways that fail, at the level that logs the most."""
    address = f"json://private-user:private-password@{notification_service.host}/200/private-address"
    failing_address = f"json://{notification_service.host}/500/private-address"
    processes = start(
        LOG_LEVEL="DEBUG",
        GCP_CLIENT_ID="made-up-client",
        GCP_CLIENT_SECRET="private-client-secret",
        ALLOW_PRIVATE_NOTIFICATION_ADDRESSES="true",
        ADMIN_PASSWORD="",
    )
    url = processes.web_app()
    # This one has to be in the log, but only once
    (first_password,) = re.findall(r"\[CRITICAL\] .* shown only once: (\S+)", processes.log)
    with httpx.Client(base_url=url, timeout=60) as client:
        # Logins and passwords
        assert log_in(client, "admin", "private-wrong-password").status_code == 400
        checked(log_in(client, "admin", first_password))
        passwords = {"current_password": first_password, "new_password": "private-new-password"}
        checked(client.put("/api/user/password", json=passwords))
        assert client.put("/api/user/password", json=passwords).status_code == 400
        checked(client.post("/api/user/create", json={"username": "robin", "password": "private-password"}))
        assert client.post("/api/user/create", json={"username": "ben", "password": ["private-"]}).status_code == 422

        # Imports, one that can't be read and one that can't be saved
        message = {"address": "+14155550123", "type": "1", "contact_name": "private-name"}
        import_record(client, "sms", **message, date="1710504000000", body="private-message")
        backup = {"file": ("made-up.xml", '<smses><sms address="+14155550123" body="private-message" ', "text/xml")}
        assert client.post("/api/upload", files=backup, data={"file_type": "sms"}).status_code == 500
        too_large = "98765432109876543210"
        with pytest.raises(RuntimeError, match="/api/upload: 500"):
            import_record(client, "sms", **message, date=too_large, body="private-message")

        # Searches, on the page and with the AI tools
        (found,) = get_json(client, "/api/search/global", q="private-message")
        assert found["body"] == "private-message"
        get_json(client, "/api/contacts", search="private-name")
        token = checked(client.post("/api/user/tokens", json={"description": "test"})).json()["token"]
        assert "private-message" in AiClient(url, token).text("search_messages", query="private-message")
        assert httpx.get(f"{url}/api/contacts", headers={"Authorization": "Bearer private-token"}).status_code == 401
        websocket = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13"}
        websocket |= {"Sec-WebSocket-Key": "bWFkZS11cC1rZXktMTIzNA==", "Authorization": f"Bearer {token}"}
        assert client.get("/api/contacts?search=private-name", headers=websocket).status_code == 403

        # Google Drive, notifications, and syncs that work and fail
        checked(client.get("/api/auth/callback", params={"code": "private-code"}))
        checked(client.get("/api/gdrive/folders"))
        settings = {"folder_id": "made-up-folder", "notification_urls": address, "notify_on_success": True}
        checked(client.post("/api/gdrive/settings", json=settings))
        checked(client.post("/api/gdrive/test-notification", json={"urls": address}))
        assert client.post("/api/gdrive/test-notification", json={"urls": failing_address}).status_code == 400
        checked(client.post("/api/sync"))
        _wait_until(lambda: "Pipeline complete" in processes.log)
        settings |= {"notification_urls": f"{address} {failing_address}", "sync_schedule": "0 2 * * *"}
        checked(client.post("/api/gdrive/settings", json=settings))
        google.drive_error = (500, {"error": {"code": 500, "message": "made-up problem"}})
        processes.worker()
        _wait_until(lambda: processes.log.count("could not be sent") == 2)
        cookie = client.cookies["access_token"]

    log = processes.log
    private = {"private-", too_large, token, cookie, os.environ["SECRET_KEY"], *google.logins, *google.access_tokens}
    assert not [line for line in (log + processes.output).splitlines() if any(text in line for text in private)]
    assert (log + processes.output).count(first_password) == 1

    # Whoever looks for the cause of a problem still finds it
    assert "ParseError: unclosed token: line 1, column 7" in log
    assert re.search("OverflowError: (Python int too large to convert|value out of int64 range)", log)
    assert "HttpError 500" in log and "made-up problem" in log
    assert '"GET /api/search/global HTTP/1.1" 200' in log
    assert "Logging error" not in log


def test_the_mcp_server_logs_to_standard_error(start):
    """An assistant on the same computer runs it with `docker exec`, and reads its answers from standard output."""
    command = "from app.core.mcp_server import mcp; mcp.run()"
    assert command in (REPO / "README.md").read_text(encoding="utf-8")
    command = command.replace("; ", "; import logging; logging.getLogger('app.made_up').debug('made-up line'); ")
    client = {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
    search = {"name": "search_messages", "arguments": {"query": "private-search"}}
    requests = [
        {"id": 1, "method": "initialize", "params": client},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/call", "params": search},
    ]
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    environment = start(LOG_LEVEL="debug").environment
    with subprocess.Popen([sys.executable, "-c", command], env=environment, text=True, **pipes) as server:
        try:
            for request in requests:
                server.stdin.write(json.dumps({"jsonrpc": "2.0"} | request) + "\n")
                server.stdin.flush()
            assert [json.loads(server.stdout.readline())["id"] for _ in range(2)] == [1, 2]
        finally:
            server.kill()
        log = server.stderr.read()
    assert "[DEBUG] app.made_up: made-up line" in log
    assert "private-search" not in log
