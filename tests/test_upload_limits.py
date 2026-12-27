"""Who may upload a backup, how much a request may send, and that temporary files are always deleted."""

import contextlib
import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path

import pytest

from app.core import request_limits
from app.core.config import Settings, get_settings
from tests.support import ADA, BACKUPS, checked, get_json, import_backup, log_in

MB = 1024 * 1024
SMALL_LIMIT = "The request is too large."
FORM_START = (
    b'--edge\r\nContent-Disposition: form-data; name="file_type"\r\n\r\nsms\r\n'
    b'--edge\r\nContent-Disposition: form-data; name="file"; filename="backup.xml"\r\n\r\n'
)
FORM_END = b"\r\n--edge--\r\n"

_folders_watched = {}


def _note_opened_file(event, args):
    """Python calls this before it opens any file, so a file that is deleted at once is noticed too."""
    if event == "open" and _folders_watched and isinstance(args[0], (str, os.PathLike)):
        path = os.path.abspath(args[0])
        for folder, opened in _folders_watched.items():
            if path.startswith(folder):
                opened.append(path)


sys.addaudithook(_note_opened_file)


class TemporaryFiles:
    """The folder the app puts temporary files in."""

    def __init__(self, folder):
        self._folder = folder
        self.ever_opened = _folders_watched[str(folder)] = []

    def sizes(self):
        """The files that take up space now. On Linux they have no name, but are among the open files."""
        paths = Path("/proc/self/fd").iterdir() if sys.platform == "linux" else self._folder.iterdir()
        sizes = []
        for path in paths:
            with contextlib.suppress(FileNotFoundError):  # deleted since it was listed
                if os.path.realpath(path).startswith(str(self._folder)):
                    sizes.append(path.stat().st_size)
        return sizes


@pytest.fixture
def temporary_files(tmp_path, monkeypatch):
    folder = tmp_path / "temporary"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    yield TemporaryFiles(folder)
    del _folders_watched[str(folder)]


@pytest.fixture
def limit_of_3_mb(monkeypatch):
    monkeypatch.setattr(get_settings(), "MAX_UPLOAD_GB", 3 / 1024)


@pytest.fixture
def connect(live_app):
    """Call it to start a request by hand, so that a test decides when, and whether, the rest is sent."""
    connections = []

    def start(client, path="/api/upload", content_type="multipart/form-data; boundary=edge", **headers):
        host, port = live_app.url.removeprefix("http://").split(":")
        connection = socket.create_connection((host, int(port)), timeout=15)
        connections.append(connection)
        cookies = "; ".join(f"{name}={value}" for name, value in client.cookies.items())
        headers = {"Host": host, "Cookie": cookies, "Content-Type": content_type, **headers}
        lines = [f"POST {path} HTTP/1.1", *(f"{name.replace('_', '-')}: {value}" for name, value in headers.items())]
        connection.sendall("\r\n".join([*lines, "", ""]).encode())
        return connection

    yield start
    for connection in connections:
        connection.close()


def _chunk(data):
    return b"%x\r\n%s\r\n" % (len(data), data)


def _status(connection):
    """The status of the app's answer, read before the request is complete."""
    return int(re.match(rb"HTTP/1.1 (\d+)", connection.recv(65536))[1])


def _wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "it didn't happen within 10 seconds"
        time.sleep(0.02)


def _upload(client, content, file_type="sms"):
    return client.post("/api/upload", files={"file": ("backup.xml", content)}, data={"file_type": file_type})


def _backup_of(size):
    """The main made-up backup, padded to exactly this many bytes."""
    backup = (BACKUPS / "messages.xml").read_bytes()
    return backup + b" " * (size - len(backup))


# --- Login ---


def test_an_upload_without_login_is_refused_before_any_data_is_sent(anonymous, connect, temporary_files):
    connection = connect(anonymous, Content_Length=100 * MB)
    assert _status(connection) == 401


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer mcp_made-up"}], ids=["no login", "wrong token"])
def test_nothing_is_stored_without_login(anonymous, temporary_files, headers):
    response = anonymous.post(
        "/api/upload", files={"file": ("backup.xml", b" " * 5 * MB)}, data={"file_type": "sms"}, headers=headers
    )
    assert response.status_code == 401
    assert temporary_files.ever_opened == []


def test_an_upload_with_an_api_token_is_refused_before_any_data_is_sent(admin, anonymous, connect, temporary_files):
    token = checked(admin.post("/api/user/tokens", json={"description": "test"})).json()["token"]
    connection = connect(anonymous, Content_Length=100 * MB, Authorization=f"Bearer {token}")
    assert _status(connection) == 403


# --- Backups ---


def test_a_backup_of_exactly_the_limit_is_imported(admin, limit_of_3_mb, temporary_files):
    result = checked(_upload(admin, _backup_of(3 * MB))).json()

    assert result["sms"] > 0
    assert ADA in {contact["normalized_address"] for contact in get_json(admin, "/api/contacts")}
    assert temporary_files.ever_opened  # so the other tests would notice a stored file
    assert temporary_files.sizes() == []


def test_a_backup_over_the_limit_is_refused(admin, limit_of_3_mb, temporary_files):
    response = _upload(admin, _backup_of(3 * MB + 1))

    assert response.status_code == 413
    assert "Maximum upload size" in response.json()["detail"]
    assert get_json(admin, "/api/contacts") == []
    assert temporary_files.sizes() == []


def test_an_upload_announced_as_too_large_is_refused_before_it_is_sent(admin, connect, limit_of_3_mb):
    assert _status(connect(admin, Content_Length=100 * MB)) == 413


def test_the_limit_applies_while_an_upload_of_unknown_size_arrives(admin, connect, limit_of_3_mb, temporary_files):
    connection = connect(admin, Transfer_Encoding="chunked")
    connection.sendall(_chunk(FORM_START))
    for _ in range(5):
        connection.sendall(_chunk(b" " * MB))

    assert _status(connection) == 413  # although the upload isn't complete
    assert temporary_files.sizes() == []


def test_the_limit_is_4_gb_unless_the_owner_changes_it():
    assert Settings(_env_file=None).MAX_UPLOAD_GB == 4


def test_the_page_is_told_the_limit(admin, limit_of_3_mb):
    assert get_json(admin, "/api/user/me")["max_upload_gb"] == 3 / 1024


def test_a_second_upload_is_refused_before_it_is_sent(admin, connect, temporary_files):
    """While the first one arrives, the page shows how far it is."""
    first = connect(admin, Content_Length=100 * MB)
    first.sendall(FORM_START + b" " * 50 * MB)
    _wait_until(lambda: get_json(admin, "/api/sync/status")["stats"] == {"uploading": 50})
    assert get_json(admin, "/api/sync/status")["status"] == "running"

    assert _status(connect(admin, Content_Length=100 * MB)) == 409
    assert admin.post("/api/sync").status_code == 409

    first.close()
    _wait_until(lambda: get_json(admin, "/api/sync/status")["status"] == "never")
    assert import_backup(admin, "messages.xml")["sms"] == 11


# --- Temporary files ---


def test_a_file_that_cannot_be_imported_is_deleted(admin, temporary_files):
    response = _upload(admin, b"<smses>" + b" " * 2 * MB + b"<oops")

    assert response.status_code == 500
    assert temporary_files.ever_opened
    assert temporary_files.sizes() == []


def test_a_partly_received_file_is_deleted_when_the_sender_disconnects(admin, connect, temporary_files):
    connection = connect(admin, Content_Length=100 * MB)
    connection.sendall(FORM_START + b" " * 5 * MB)
    _wait_until(lambda: sum(temporary_files.sizes()) >= 4 * MB)

    connection.close()
    _wait_until(lambda: temporary_files.sizes() == [])


def test_a_partly_received_file_is_deleted_when_the_sender_goes_silent(admin, connect, temporary_files, monkeypatch):
    monkeypatch.setattr(request_limits, "UPLOAD_STALL_SECONDS", 2)
    connection = connect(admin, Content_Length=100 * MB)
    connection.sendall(FORM_START + b" " * 5 * MB)
    _wait_until(lambda: sum(temporary_files.sizes()) >= 4 * MB)

    assert _status(connection) == 400
    assert temporary_files.sizes() == []


def test_a_partly_received_file_is_deleted_when_the_form_is_damaged(admin, connect, temporary_files):
    connection = connect(admin, Content_Length=100 * MB)
    connection.sendall(FORM_START + b" " * 5 * MB + b"\r\n--edge\r\nnot a header\r\n")

    assert _status(connection) == 400
    assert temporary_files.ever_opened
    assert temporary_files.sizes() == []


@pytest.mark.parametrize("form", [{"data": {"file_type": "sms"}}, {"json": {"file_type": "sms"}}, {}])
def test_an_upload_without_a_file_is_refused(admin, form):
    assert admin.post("/api/upload", **form).status_code == 422


# --- Everything else ---


def test_a_file_sent_to_the_login_form_is_not_stored(anonymous, temporary_files):
    response = anonymous.post("/api/user/login", files={"username": ("backup.xml", b" " * 5 * MB)})

    assert (response.status_code, response.json()["detail"]) == (413, SMALL_LIMIT)
    assert temporary_files.ever_opened == []


def test_a_long_login_form_is_refused_while_it_arrives(anonymous, connect):
    connection = connect(anonymous, "/api/user/login", "application/x-www-form-urlencoded", Transfer_Encoding="chunked")
    connection.sendall(_chunk(b"username="))
    for _ in range(3):
        connection.sendall(_chunk(b"a" * MB))
    assert _status(connection) == 413


def test_long_json_is_refused_while_it_arrives(admin, connect):
    connection = connect(admin, "/api/user/create", "application/json", Transfer_Encoding="chunked")
    connection.sendall(_chunk(b'{"username": "'))
    for _ in range(3):
        connection.sendall(_chunk(b"a" * MB))
    assert _status(connection) == 413


def test_long_json_of_a_known_size_is_refused(admin):
    response = admin.post("/api/user/create", json={"username": "a" * 100_000, "password": "made-up-password"})
    assert (response.status_code, response.json()["detail"]) == (413, SMALL_LIMIT)


def test_a_failed_login_with_a_long_name_does_not_block_the_app(anonymous):
    started = time.monotonic()
    assert log_in(anonymous, "a" * 60_000, "made-up").status_code == 400
    assert time.monotonic() - started < 8  # it took over 15 seconds when the whole name was logged


def test_messages_to_the_ai_tools_have_the_small_limit(live_app, admin, new_client):
    token = checked(admin.post("/api/user/tokens", json={"description": "test"})).json()["token"]
    assistant = new_client()
    assistant.headers["Authorization"] = f"Bearer {token}"

    with assistant.stream("GET", "/mcp/sse/") as events:
        lines = events.iter_lines()  # the connection ends when nothing refers to this any more
        address = next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))
        about_us = {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
        start = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": about_us}
        too_long = {**start, "params": {**about_us, "text": "a" * 100_000}}
        assert assistant.post(address, json=too_long).status_code == 413
        assert assistant.post(address, json=start).status_code == 202  # the connection still works
