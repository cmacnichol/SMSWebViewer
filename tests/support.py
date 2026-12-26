"""Helpers shared by the tests: running the real app, importing backups, calling the AI tools."""

import asyncio
import http.server
import itertools
import json
import logging
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.sse import sse_client

BACKUPS = Path(__file__).parent / "backups"

# People in the made-up backups
ADA = "+14155550101"
BEN = "+14155550102"
CLEO = "+14155550199"  # calls only, no texts
DANA = "+14155550150"  # only in the second person's backup


class LiveApp:
    """The real app on a real local port, running in a background thread of this process.

    A real server is needed because the AI tools use a streaming connection. Staying in this
    process lets a test replace parts of the app with pytest's `monkeypatch`.
    """

    def __init__(self, app, on_stop):
        # log_config=None keeps the server's log lines in pytest's failure output
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, ws="none", log_config=None, timeout_graceful_shutdown=0)
        )
        self._on_stop = on_stop
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True)

    async def _serve(self):
        self._loop = asyncio.get_running_loop()
        await self._server.serve()
        await self._on_stop()

    def __enter__(self):
        self._thread.start()
        deadline = time.monotonic() + 60
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("The app did not start. Its log is in the captured output below.")
            time.sleep(0.05)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *_):
        # The app takes a few seconds to notice that an assistant has disconnected. Don't wait for
        # those sessions, and don't log an error for each one that is cut off here.
        logging.getLogger("uvicorn.error").setLevel(logging.CRITICAL)
        self._server.should_exit = True
        self._thread.join(timeout=30)

    def run(self, coroutine):
        """Run a coroutine where the app runs, so it can use the app's own database connections."""
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout=30)


class GoogleStandIn(http.server.ThreadingHTTPServer):
    """Answers for Google on this computer: logins and the Drive API, which holds the main made-up backup.

    Google's own library talks to it, so the tests cover how that really behaves. A login (refresh token)
    works until the user withdraws it. It is exchanged for access tokens, which Drive accepts until they expire.
    """

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.logins, self.access_tokens = set(), set()
        self.requests = []  # "token" or the name of the file, or "list", for each request
        self.login_error = self.drive_error = None  # set to (status, body) to answer with that
        self.cut_off = False  # whether to hang up in the middle of each download
        self._numbers = itertools.count(1)
        self._gate = None

    def hold(self):
        """Leave requests without an answer from now on. Setting the event this returns answers them all."""
        self._gate = threading.Event()
        return self._gate

    def answer_new_requests(self):
        """Leave the requests that are being held, but answer any others."""
        self._gate = None

    def wait_for_requests(self, count):
        deadline = time.monotonic() + 15
        while len(self.requests) < count:
            assert time.monotonic() < deadline, f"Google was only asked {self.requests}"
            time.sleep(0.01)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            google = self.server
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            self._received("token")
            if google.login_error:
                return self._answer(*google.login_error)
            answer = {}
            if form["grant_type"] == ["authorization_code"]:
                answer["refresh_token"] = f"made-up-login-{next(google._numbers)}"
                google.logins.add(answer["refresh_token"])
            elif form["refresh_token"][0] not in google.logins:
                expired = {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
                return self._answer(400, expired)
            answer["access_token"] = f"made-up-access-{next(google._numbers)}"
            google.access_tokens.add(answer["access_token"])
            scope = "https://www.googleapis.com/auth/drive.readonly"
            self._answer(200, answer | {"expires_in": 3599, "scope": scope, "token_type": "Bearer"})

        def do_GET(self):
            google = self.server
            url = urlsplit(self.path)
            query = parse_qs(url.query).get("q", [""])[0]
            name = url.path.rpartition("/")[2]
            self._received("list" if query else name)
            if self.headers["Authorization"].removeprefix("Bearer ") not in google.access_tokens:
                error = {"message": "Invalid Credentials", "domain": "global", "reason": "authError"}
                return self._answer(401, {"error": {"code": 401, "message": error["message"], "errors": [error]}})
            if google.drive_error:
                return self._answer(*google.drive_error)
            if not query:
                return self._answer(200, (BACKUPS / name).read_bytes())
            if "mimeType" in query:
                return self._answer(200, {"files": [{"id": "made-up-folder", "name": "Backups"}]})
            name = "calls.xml" if "'calls'" in query else "messages.xml"
            changed = f"2024-{next(google._numbers):06}"  # the phone makes a new backup before each sync
            self._answer(200, {"files": [{"id": name, "name": name, "modifiedTime": changed}]})

        def _received(self, request):
            gate = self.server._gate
            self.server.requests.append(request)
            if gate:
                gate.wait(20)

        def _answer(self, status, body):
            cut_off = self.server.cut_off and isinstance(body, bytes)
            body = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[: 100 + len(self.server.requests)] if cut_off else body)

        def log_message(self, *_):
            pass


def checked(response: httpx.Response) -> httpx.Response:
    """Stop the test if a request it relies on failed.

    Not an assertion, so that a broken app can't pass for one of the bugs in test_known_bugs.py.
    """
    if response.is_error:
        raise RuntimeError(f"{response.request.method} {response.url}: {response.status_code} {response.text}")
    return response


def connect_drive(client: httpx.Client) -> None:
    """Connect Google Drive as someone does by clicking Connect and agreeing. Needs the `google` fixture."""
    checked(client.get("/api/auth/callback", params={"code": "made-up-code"}))


def log_in(client: httpx.Client, username: str, password: str) -> httpx.Response:
    return client.post("/api/user/login", data={"username": username, "password": password})


def import_backup(client: httpx.Client, filename: str) -> dict:
    """Upload a file from tests/backups the way the import page does, and return the app's answer."""
    response = client.post(
        "/api/upload",
        files={"file": (filename, (BACKUPS / filename).read_bytes(), "text/xml")},
        data={"file_type": "calls" if "calls" in filename else "sms"},
    )
    return checked(response).json()


def import_record(client: httpx.Client, kind: str, **attributes: str) -> dict:
    """Upload a backup with a single "sms" or "call" in it, for tests that need unusual text."""
    is_call = kind == "call"
    backup = ET.Element("calls" if is_call else "smses")
    ET.SubElement(backup, kind, attributes)
    response = client.post(
        "/api/upload",
        files={"file": ("made-up.xml", ET.tostring(backup), "text/xml")},
        data={"file_type": "calls" if is_call else "sms"},
    )
    return checked(response).json()


def get_json(client: httpx.Client, path: str, **params):
    return checked(client.get(path, params=params or None)).json()


class AiClient:
    """Calls the AI (MCP) tools over the network with an API token, as an AI assistant would."""

    def __init__(self, app_url: str, token: str):
        # The trailing slash matters: this MCP client doesn't follow the redirect from /mcp/sse (#37)
        self._url = f"{app_url}/mcp/sse/"
        self._headers = {"Authorization": f"Bearer {token}"}

    def _run(self, action):
        async def connect():
            async with sse_client(self._url, headers=self._headers) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    return await action(session)

        return asyncio.run(asyncio.wait_for(connect(), timeout=30))

    def tool_names(self) -> set[str]:
        return {tool.name for tool in self._run(lambda session: session.list_tools()).tools}

    def call(self, tool: str, **arguments) -> list:
        """Return the tool's raw content blocks."""
        result = self._run(lambda session: session.call_tool(tool, arguments))
        assert not result.isError, result.content
        return result.content

    def text(self, tool: str, **arguments) -> str:
        return "\n".join(block.text for block in self.call(tool, **arguments))

    def records(self, tool: str, **arguments) -> list[dict]:
        """Return the tool's answer as a list of dicts (one item for tools that return one dict)."""
        return [json.loads(block.text) for block in self.call(tool, **arguments)]


def ai_client(app: LiveApp, client: httpx.Client, *, is_global: bool = False) -> AiClient:
    """Create an API token for the logged-in user and return an AI client that uses it."""
    response = client.post("/api/user/tokens", json={"description": "test", "is_global": is_global})
    return AiClient(app.url, checked(response).json()["token"])
