"""Helpers shared by the tests: running the real app, importing backups, calling the AI tools."""

import asyncio
import base64
import functools
import hashlib
import http.server
import itertools
import json
import logging
import os
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import httplib2
import httpx
import requests
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client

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
        options = {"ws": "none", "log_config": None, "timeout_graceful_shutdown": 0, "proxy_headers": False}
        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, **options))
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
    """Answers for Google on this computer: logins and the Drive API.

    Drive holds a new copy of the main made-up backup for every sync, or else the files that a test puts there.

    Google's own library talks to it, so the tests cover how that really behaves. A login (refresh token)
    works until the user withdraws it. It is exchanged for access tokens, which Drive accepts until they expire.
    Everyone who connects has the same Google account, and Google withdraws all logins of an account together.
    """

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.logins, self.access_tokens = set(), set()
        self.used_codes = set()
        self.requests = []  # "token", "revoke", "list" or the name of the file, or "more of" it, for each request
        self.login_error = self.revoke_error = self.drive_error = None  # set to (status, body) to answer with that
        self.cut_off = False  # whether to hang up in the middle of each download
        self.files = {}  # what a test has put in Drive with `put`, by id
        self.file_errors = {}  # a (status, body) for each id that Drive only answers with that
        self.page_size = 1000  # Google can give out fewer files at a time than it was asked for
        self._numbers = itertools.count(1)
        self._gate = self._held = None

    def put(self, name, content, modified, folder="made-up-folder", kind="text/xml"):
        """Put a file in Drive, or change the one that is there. Its name is also its id."""
        file = {"id": name, "name": name, "mimeType": kind, "modifiedTime": modified}
        self.files[name] = file, folder, content if isinstance(content, bytes) else content.encode()

    def downloads(self):
        """The files that have been asked for since the last time this was called."""
        asked = [request for request in self.requests if request in self.files]
        self.requests.clear()
        return asked

    def hold(self, request=None):
        """Leave requests without an answer from now on, or only those with the given name.

        Setting the event this returns answers them all.
        """
        self._gate, self._held = threading.Event(), request
        return self._gate

    def answer_new_requests(self):
        """Leave the requests that are being held, but answer any others."""
        self._gate = None

    def wait_for_requests(self, count):
        deadline = time.monotonic() + 15
        while len(self.requests) < count:
            assert time.monotonic() < deadline, f"Google was only asked {self.requests}"
            time.sleep(0.01)

    def wait_for(self, request):
        """Wait until there has been a request with this name."""
        while request not in self.requests:
            self.wait_for_requests(len(self.requests) + 1)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            google = self.server
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            if self.path == "/revoke":
                return self._revoke(form["token"][0])
            self._received("token")
            if google.login_error:
                return self._answer(*google.login_error)
            answer = {}
            if form["grant_type"] == ["authorization_code"]:
                code = form["code"][0]
                if code in google.used_codes or code != _code_for(_challenge(form["code_verifier"][0])):
                    return self._answer(400, {"error": "invalid_grant", "error_description": "Malformed auth code."})
                google.used_codes.add(code)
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
            name = unquote(url.path.rpartition("/")[2])
            first_byte = int(self.headers.get("Range", "bytes=0-").removeprefix("bytes=").split("-")[0])
            self._received("list" if query else f"more of {name}" if first_byte else name)
            if name in ("saving", "saved"):  # not something Google does, see sync_process.py
                return self._answer(200, "")
            if self.headers["Authorization"].removeprefix("Bearer ") not in google.access_tokens:
                error = {"message": "Invalid Credentials", "domain": "global", "reason": "authError"}
                return self._answer(401, {"error": {"code": 401, "message": error["message"], "errors": [error]}})
            if google.drive_error:
                return self._answer(*google.drive_error)
            if name in google.file_errors:
                return self._answer(*google.file_errors[name])
            if not query:
                if not google.files:
                    return self._send_file((BACKUPS / name).read_bytes(), first_byte)
                if name in google.files:
                    return self._send_file(google.files[name][2], first_byte)
                missing = {"message": f"File not found: {name}.", "reason": "notFound"}
                return self._answer(404, {"error": {"code": 404, "message": missing["message"], "errors": [missing]}})
            if "mimeType" in query:
                return self._answer(200, {"files": [{"id": "made-up-folder", "name": "Backups"}]})
            if google.files:
                return self._list_files(query, parse_qs(url.query))
            name = "calls.xml" if "'calls'" in query else "messages.xml"
            changed = f"2024-{next(google._numbers):06}"  # the phone makes a new backup before each sync
            self._answer(200, {"files": [{"id": name, "name": name, "modifiedTime": changed}]})

        def _list_files(self, query, options):
            """As Google does, this finds names with a word that begins with the text, and gives out one page."""
            folder, text = re.fullmatch(r"'(.+)' in parents and trashed = false and name contains '(\w+)'", query).groups()
            word = re.compile(rf"(?<![^\W_]){text}", re.IGNORECASE)
            found = [file for file, place, _ in self.server.files.values() if place == folder and word.search(file["name"])]
            order = options["orderBy"][0].split()
            found.sort(key=lambda file: file[order[0]], reverse=order[1:] == ["desc"])
            first = int(options.get("pageToken", ["0"])[0])
            end = first + min(self.server.page_size, int(options["pageSize"][0]))
            more = {"nextPageToken": str(end)} if end < len(found) and "nextPageToken" in options["fields"][0] else {}
            self._answer(200, {"files": found[first:end]} | more)

        def _revoke(self, token):
            google = self.server
            self._received("revoke")
            if google.revoke_error:
                return self._answer(*google.revoke_error)
            if token not in google.logins | google.access_tokens:
                return self._answer(400, {"error": "invalid_token", "error_description": "Token expired or revoked"})
            google.logins.clear()
            google.access_tokens.clear()
            self._answer(200, {})

        def _received(self, request):
            gate, held = self.server._gate, self.server._held
            self.server.requests.append(request)
            if gate and held in (None, request):
                gate.wait(60)

        def _send_file(self, content, first_byte):
            """Send the part that was asked for. The library asks for 100 MB at a time."""
            if not content:
                return self._answer(416, b"", {"Content-Range": "bytes */0"})
            part = content[first_byte : int(self.headers["Range"].rpartition("-")[2]) + 1]
            last_byte = first_byte + len(part) - 1
            self._answer(206, part, {"Content-Range": f"bytes {first_byte}-{last_byte}/{len(content)}"})

        def _answer(self, status, body, headers={}):
            cut_off = self.server.cut_off and isinstance(body, bytes)
            body = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            for name, value in {"Content-Length": str(len(body)), **headers}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body[: 100 + len(self.server.requests)] if cut_off else body)

        def log_message(self, *_):
            pass


def _challenge(code_verifier: str) -> str:
    """What the app sends to Google first, to show later that it was the one who started this (PKCE)."""
    return base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).decode().rstrip("=")


def _code_for(challenge: str) -> str:
    return f"made-up-code-{challenge}"


def answer_from_google(url: str, **answer: str) -> str:
    """Where Google sends the browser of someone who has opened this address there and agreed, or as `answer` says."""
    asked = {name: value for name, (value,) in parse_qs(urlsplit(url).query).items()}
    if asked["code_challenge_method"] != "S256":
        raise RuntimeError(f"Google wouldn't accept this address: {url}")
    answer = {"state": asked["state"], **(answer or {"code": _code_for(asked["code_challenge"])})}
    return f"/api/auth/callback?{urlencode(answer)}"


def redirect_google(google, replace=setattr) -> None:
    """Send everything that Google's library sends to Google to `google.url` instead."""

    def stand_in(url):
        return re.sub(r"^https://(oauth2|www)\.googleapis\.com", lambda _: google.url, url)

    drive_request, login_request = httplib2.Http.request, requests.adapters.HTTPAdapter.send

    def send_drive_request(self, uri, *args, **kwargs):
        return drive_request(self, stand_in(uri), *args, **kwargs)

    def send_login_request(self, request, *args, **kwargs):
        request.url = stand_in(request.url)
        return login_request(self, request, *args, **kwargs)

    replace(httplib2.Http, "request", send_drive_request)
    replace(requests.adapters.HTTPAdapter, "send", send_login_request)


def checked(response: httpx.Response) -> httpx.Response:
    """Stop the test if a request it relies on failed.

    Not an assertion, so that a broken app can't pass for one of the bugs in test_known_bugs.py.
    """
    if response.is_error:
        raise RuntimeError(f"{response.request.method} {response.url}: {response.status_code} {response.text}")
    return response


def connect_drive(client: httpx.Client) -> None:
    """Connect Google Drive as someone does by clicking Connect and agreeing. Needs the `google` fixture."""
    url = get_json(client, "/api/auth/login")["url"]
    page = checked(client.get(answer_from_google(url))).headers["location"]
    if page != "/static/index.html?auth=success":
        raise RuntimeError(f"Google Drive wasn't connected: {page}")


def log_in(client: httpx.Client, username: str, password: str) -> httpx.Response:
    return client.post("/api/user/login", data={"username": username, "password": password})


def log_in_as_first_admin(client: httpx.Client, new_password: str = "made-up-own-password") -> None:
    """Log in to an app that has a process and a database of its own, as `admin`.

    The first time, that takes choosing a new password. Another copy of the app may already have done it.
    """
    if log_in(client, "admin", new_password).is_error:
        first_password = os.environ["ADMIN_PASSWORD"]
        checked(log_in(client, "admin", first_password))
        change = {"current_password": first_password, "new_password": new_password}
        checked(client.put("/api/user/password", json=change))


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
        url, headers = f"{app_url}/mcp/sse", {"Authorization": f"Bearer {token}"}
        self._transport = functools.partial(sse_client, url, headers=headers)

    def _run(self, action):
        async def connect():
            async with self._transport() as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    return await action(session)

        return asyncio.run(asyncio.wait_for(connect(), timeout=30))

    def tool_names(self) -> set[str]:
        return {tool.name for tool in self._run(lambda session: session.list_tools()).tools}

    def call(self, tool: str, **arguments) -> list:
        """Return the tool's raw content blocks."""
        result = self._run(lambda session: session.call_tool(tool, arguments))
        assert not result.is_error, result.content
        return result.content

    def text(self, tool: str, **arguments) -> str:
        return "\n".join(block.text for block in self.call(tool, **arguments))

    def records(self, tool: str, **arguments) -> list[dict]:
        """Return the tool's answer as a list of dicts (one item for tools that return one dict)."""
        return [json.loads(block.text) for block in self.call(tool, **arguments)]


class LocalAiClient(AiClient):
    """The same for an AI assistant that starts the tools itself. The README does this inside the container."""

    def __init__(self, token: str):
        environment = os.environ | {"PYTHONPATH": str(BACKUPS.parent.parent), "MCP_API_TOKEN": token}
        command = StdioServerParameters(command=sys.executable, args=["-m", "app.mcp"], env=environment)
        self._transport = functools.partial(stdio_client, command)


def ai_client(app: LiveApp, client: httpx.Client, *, is_global: bool = False) -> AiClient:
    """Create an API token for the logged-in user and return an AI client that uses it."""
    response = client.post("/api/user/tokens", json={"description": "test", "is_global": is_global})
    return AiClient(app.url, checked(response).json()["token"])
