"""Test notifications and sync alerts, sent by the real Apprise to a stand-in service on this computer."""

import http.server
import itertools
import json
import logging
import shutil
import subprocess
import sys
import threading
import time

import pytest
import yaml
from google.auth.exceptions import RefreshError
from sqlalchemy import text, update

from app.core.config import get_settings
from app.core.database import async_session_maker
from app.models import AppConfig
from app.services import notification_sender, notifier
from app.services.pipeline import run_ingestion_pipeline
from tests.conftest import REPO
from tests.support import BACKUPS, checked, get_json

SETTING = "ALLOW_PRIVATE_NOTIFICATION_ADDRESSES"
SECRET = "made-up-secret"
FAILED = "The made-up drive is broken"


class StandIn(http.server.ThreadingHTTPServer):
    """A notification service that records what it is sent. The start of the path decides how it answers."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.received = []  # (path, headers, body) of each request
        self.hanging_up = threading.Event()
        self.host = f"127.0.0.1:{self.server_port}"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            self.server.received.append((self.path, self.headers, body))
            answer = self.path.split("/")[1]
            if answer == "drip":  # always just in time for the next byte, so it never counts as slow
                try:
                    self.send_response(200)
                    while True:
                        self.wfile.write(b"X")
                        time.sleep(0.1)
                except OSError:
                    self.server.hanging_up.set()
            elif answer == "redirect":
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.2:{self.server.server_port}/")
                self.end_headers()
            else:
                self.send_response(int(answer) if answer.isdigit() else 200)
                self.end_headers()
                self.wfile.write(f"{{}} {SECRET}".encode())

        def log_message(self, *_):
            pass

    def messages(self, count=1):
        """Wait for this many messages sent with json://, and return the title and text of each."""
        deadline = time.monotonic() + 30
        while len(self.received) < count and time.monotonic() < deadline:
            time.sleep(0.05)
        bodies = [json.loads(body) for _, _, body in self.received]
        return sorted((body["title"], body["message"]) for body in bodies)


@pytest.fixture
def service():
    with StandIn() as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def allow_private(monkeypatch):
    monkeypatch.setattr(get_settings(), SETTING, True)


@pytest.fixture(autouse=True)
def no_secret_in_the_log(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    assert SECRET not in caplog.text


def _test_button(client, urls):
    return client.post("/api/gdrive/test-notification", json={"urls": urls})


def _problems(client, urls):
    response = _test_button(client, urls)
    assert response.status_code == 400, response.text
    assert SECRET not in response.text
    return response.json()["detail"].splitlines()


# ---- The test button ----


def test_the_test_button_sends_a_message(admin, service, allow_private):
    checked(_test_button(admin, f"json://{service.host}/{SECRET}"))
    assert service.messages() == [
        ("SMS Web Viewer: Test", "This is a test notification from your SMS Web Viewer instance.")
    ]


def test_services_people_run_at_home(admin, service, allow_private):
    checked(_test_button(admin, f"ntfy://{service.host}/my-topic, gotify://{service.host}/{SECRET}"))
    (path, _, ntfy), (gotify_path, headers, _) = sorted(service.received, key=lambda request: request[0])
    assert (path, json.loads(ntfy)["topic"]) == ("/", "my-topic")
    assert (gotify_path, headers["X-Gotify-Key"]) == ("/message", SECRET)


@pytest.mark.parametrize(
    ("text", "addresses"),
    [
        (None, []),
        (" , \n", []),
        ("ntfy://a", ["ntfy://a"]),
        # Lists that people have already saved
        ("ntfy://a,discord://b/c", ["ntfy://a", "discord://b/c"]),
        ("ntfy://a discord://b/c", ["ntfy://a", "discord://b/c"]),
        ("\n, ntfy://a ,,\r\n  discord://b/c , ", ["ntfy://a", "discord://b/c"]),
        # Commas inside an address
        (
            "mailto://u:p,w@example.com?to=a@example.com,b@example.com, NTFY://a/b,c",
            ["mailto://u:p,w@example.com?to=a@example.com,b@example.com", "NTFY://a/b,c"],
        ),
        # Kept, so that it can be reported
        ("hooks.example.com/x, ntfy://a", ["hooks.example.com/x", "ntfy://a"]),
    ],
)
def test_splitting_a_list_of_addresses(text, addresses):
    assert notifier.split_addresses(text) == addresses


def test_an_address_may_contain_commas(admin, service, allow_private):
    checked(_test_button(admin, f"json://{service.host}/one?+X-List=a,b, json://{service.host}/two"))
    assert {path: headers["X-List"] for path, headers, _ in service.received} == {"/one": "a,b", "/two": None}


def test_each_address_that_fails_is_reported(admin, service, allow_private):
    problems = _problems(
        admin,
        f"{SECRET}, nosuchthing://{SECRET}, discord://{SECRET}, json://{service.host}/ok, "
        f"json://user:{SECRET}@{service.host}/401/{SECRET}, json://{SECRET}.invalid/{SECRET}, "
        f"json://127.0.0.1:1/{SECRET}, jsons://{service.host}/{SECRET}, mqtt://{SECRET}@127.0.0.1/a",
    )
    unknown = "Apprise doesn't know this kind of address. It should look like discord://webhook_id/webhook_token."
    wiki = "https://github.com/caronc/apprise/wiki"
    assert problems == [
        f"Address 1: {unknown}",
        f"Address 2 (nosuchthing://...): {unknown}",
        f"Address 3 (discord://...): It is incomplete or has a mistake in it. Compare it with {wiki}/Notify_discord",
        "Address 5 (json://...): The service answered with error 401 Unauthorized.",
        "Address 6 (json://...): Its host name can't be found.",
        "Address 7 (json://...): No connection could be made.",
        "Address 8 (jsons://...): No secure connection could be made. The service may only offer an unencrypted one.",
        "Address 9 (mqtt://...): This service needs extra software that the app doesn't include.",
    ]
    assert sorted(path.split("/")[1] for path, _, _ in service.received) == ["401", "ok"]


def test_an_empty_list_is_reported(admin):
    assert _problems(admin, " , ") == ["There is no address to send to."]


def test_a_service_that_never_finishes_is_cut_off(admin, service, allow_private, monkeypatch):
    monkeypatch.setattr(notifier, "SEND_SECONDS", 2)
    assert _problems(admin, f"json://{service.host}/drip/{SECRET}, json://{service.host}/ok") == [
        "Address 1 (json://...): The service didn't answer within 2 seconds."
    ]
    assert service.hanging_up.wait(10), "the send is still going on"


def test_a_sender_that_hangs_is_stopped(admin, monkeypatch, tmp_path):
    hangs = tmp_path / "hangs.py"
    hangs.write_text("import time; time.sleep(60)")
    monkeypatch.setattr(notifier, "SENDER", hangs)
    monkeypatch.setattr(notifier, "START_SECONDS", 1)
    monkeypatch.setattr(notifier, "SEND_SECONDS", 1)
    assert _problems(admin, f"ntfy://{SECRET}") == [
        "Address 1 (ntfy://...): The app couldn't send it. The app's log says why."
    ]


# ---- What an address may reach ----


def test_private_addresses_are_refused(admin, service):
    targets = [
        (schema, host)
        for schema in ("json", "ntfy", "mailto", "rsyslog")
        for host in ("127.0.0.1", "localhost", "0.0.0.0", "10.1.2.3", "169.254.169.254")
    ]
    # Every kind of address accepts this path, and only mailto:// needs the names
    rest = "user?from=ada@example.com&to=ben@example.com"
    problems = _problems(
        admin,
        " ".join(f"{schema}://user:{SECRET}@{host}:{service.server_port}/{rest}" for schema, host in targets),
    )
    assert problems == [
        f"Address {number} ({schema}://...): {notification_sender.PRIVATE}"
        for number, (schema, _) in enumerate(targets, start=1)
    ]
    assert f"{SETTING}=true for both the web app and the worker" in notification_sender.PRIVATE
    assert service.received == []


@pytest.mark.parametrize(
    ("host", "private"),
    [
        ("1.1.1.1", False),
        ("2606:4700:4700::1111", False),
        ("::ffff:1.1.1.1", False),
        ("64:ff9b::101:101", False),  # 1.1.1.1, reached from a network that only has IPv6
        ("127.0.0.1", True),
        ("0.0.0.0", True),
        ("10.0.0.1", True),
        ("172.16.0.1", True),
        ("192.168.1.20", True),
        ("169.254.169.254", True),
        ("100.64.0.1", True),  # also used by Tailscale
        ("224.0.0.1", True),
        ("255.255.255.255", True),
        ("::1", True),
        ("::", True),
        ("::127.0.0.1", True),
        ("::ffff:192.168.1.20", True),
        ("fe80::1", True),
        ("fe80::1%eth0", True),
        ("fd00::1", True),
        ("fec0::1", True),
        ("ff02::1", True),
        ("64:ff9b::c0a8:114", True),  # 192.168.1.20
        ("2002:c0a8:114::1", True),  # 192.168.1.20
        ("example.com", True),
        ("", True),
    ],
)
def test_which_addresses_are_private(host, private):
    assert notification_sender.is_private(host) is private


def _run_sender(addresses, prepare):
    """Run the sender with the real guard, after running some code to make a stand-in for the internet."""
    code = f"import socket, app.services.notification_sender as sender\n{prepare}\nsender.main()"
    job = {"title": "Title", "body": "Body", "addresses": addresses, "allow_private": False, "seconds": 20}
    result = subprocess.run(
        [sys.executable, "-c", code], input=json.dumps(job), cwd=REPO, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


ONLY_THE_SECOND_IS_PRIVATE = "sender.is_private = lambda host: host != '127.0.0.1'"


def test_a_redirect_to_a_private_address_is_refused(service):
    assert _run_sender([f"json://{service.host}/redirect"], ONLY_THE_SECOND_IS_PRIVATE) == [notification_sender.PRIVATE]
    assert len(service.received) == 1


def test_a_name_that_changes_to_a_private_address_is_refused(service):
    """This service is contacted once for each topic, and its name is looked up again each time."""
    change = f"""{ONLY_THE_SECOND_IS_PRIVATE}
answers = iter(["127.0.0.1", "127.0.0.2"])
look_up = socket.getaddrinfo
socket.getaddrinfo = lambda host, *args, **kwargs: look_up(next(answers), *args, **kwargs)
"""
    address = f"ntfy://changes.invalid:{service.server_port}/one/two"
    assert _run_sender([address], change) == [notification_sender.PRIVATE]
    assert len(service.received) == 1


def test_files_can_not_be_sent(admin, service, allow_private, tmp_path):
    """Some services build the message from a file, which could be any file the app can read."""
    template = tmp_path / "private.json"
    template.write_text(json.dumps({"text": SECRET}), encoding="utf-8")
    address = f"workflows://{service.host}/{'a' * 32}/{'b' * 43}?template={template.as_posix()}"
    assert _problems(admin, address) == [f"Address 1 (workflows://...): {notification_sender.FILE}"]


def test_services_on_the_apps_own_computer_are_refused(admin, allow_private):
    schemas = sorted(notification_sender.LOCAL_SERVICES)
    assert _problems(admin, " ".join(f"{schema}://" for schema in schemas)) == [
        f"Address {number} ({schema}://...): {notification_sender.LOCAL}"
        for number, schema in enumerate(schemas, start=1)
    ]


def test_the_web_app_and_the_worker_are_both_given_the_setting():
    for file in ("docker-compose.yml", "docker-stack.yml"):
        services = yaml.safe_load((REPO / file).read_text(encoding="utf-8"))["services"]
        setting = f"{SETTING}=${{{SETTING}:-false}}"
        assert [setting in service["environment"] for name, service in services.items() if name != "db"] == [True, True]


# ---- Alerts ----


@pytest.fixture
def drive(monkeypatch, tmp_path):
    """Google Drive holds a new backup each time. Set `drive["error"]` to make the next downloads fail."""
    state = {"error": None}
    number = itertools.count()

    async def download(is_calls, **_):
        if state["error"]:
            raise state["error"]
        copy = tmp_path / f"{next(number)}.xml"
        return shutil.copy(BACKUPS / ("calls.xml" if is_calls else "messages.xml"), copy) and copy, "2024"

    monkeypatch.setattr("app.services.pipeline.download_xml", download)
    return state


def _save_settings(client, urls, success=False, failure=False):
    settings = {"folder_id": "x", "notification_urls": urls, "notify_on_success": success, "notify_on_failure": failure}
    checked(client.post("/api/gdrive/settings", json=settings))


def _sync(client):
    """Use Sync Now, and return how it ended."""
    before = get_json(client, "/api/sync/status")["timestamp"]
    checked(client.post("/api/sync"))
    deadline = time.monotonic() + 15
    while (sync := get_json(client, "/api/sync/status"))["status"] == "running" or sync["timestamp"] == before:
        assert time.monotonic() < deadline, f"The sync never finished: {sync}"
        time.sleep(0.05)
    return sync["status"]


def _last_message(app, address):
    """Send a message once any alerts that shouldn't have been sent have had time to arrive."""
    time.sleep(2)
    assert app.run(notifier.send_notification("Last", "message", address)) == []


LAST = ("Last", "message")
SUCCEEDED = ("SMS Web Viewer Sync", "Successfully synced 11 SMS, 6 MMS, and 9 calls.")


def test_a_success_alert_is_sent_only_for_something_new(live_app, admin, service, allow_private, drive):
    _save_settings(admin, f"json://{service.host}/{SECRET}", success=True)
    assert [_sync(admin), _sync(admin)] == ["success", "success"]
    _last_message(live_app, f"json://{service.host}")
    assert service.messages(2) == [LAST, SUCCEEDED]


def test_a_failure_alert_is_sent(admin, service, allow_private, drive):
    _save_settings(admin, f"json://{service.host}/{SECRET}", failure=True)
    drive["error"] = RuntimeError(f"{FAILED}\n[the rest can hold messages: {SECRET[::-1]}]")
    assert _sync(admin) == "error"
    ((title, message),) = service.messages()
    assert title == "SMS Web Viewer Sync Failed"
    assert message.splitlines()[1:] == [FAILED]


def test_alerts_that_are_off_are_not_sent(live_app, admin, service, allow_private, drive):
    _save_settings(admin, f"json://{service.host}")
    assert _sync(admin) == "success"
    drive["error"] = RuntimeError(FAILED)
    assert _sync(admin) == "error"
    _last_message(live_app, f"json://{service.host}")
    assert service.messages() == [LAST]


def test_each_user_has_their_own_alerts(live_app, admin, regular_user, service, allow_private, drive):
    _save_settings(admin, f"json://{service.host}/admin", success=True)
    _save_settings(regular_user, f"json://{service.host}/robin", failure=True)
    assert [_sync(admin), _sync(regular_user)] == ["success", "success"]
    drive["error"] = RuntimeError(FAILED)
    assert [_sync(admin), _sync(regular_user)] == ["error", "error"]
    service.messages(2)
    _last_message(live_app, f"json://{service.host}/last")

    received = {path: json.loads(body)["title"] for path, _, body in service.received}
    assert len(service.received) == 3
    assert received == {"/admin": "SMS Web Viewer Sync", "/robin": "SMS Web Viewer Sync Failed", "/last": "Last"}


def _user_id(client):
    return get_json(client, "/api/user/me")["id"]


def test_scheduled_syncs_send_alerts(live_app, admin, service, allow_private, drive):
    _save_settings(admin, f"json://{service.host}", success=True)
    live_app.run(run_ingestion_pipeline(_user_id(admin)))  # what the worker's schedule runs
    assert service.messages() == [SUCCEEDED]


def test_an_expired_google_login_sends_an_alert(live_app, admin, service, allow_private, monkeypatch):
    def expired(*_):
        raise RefreshError("made-up")

    async def log_in_to_google(user_id):
        async with async_session_maker() as session:
            await session.execute(
                update(AppConfig).where(AppConfig.user_id == user_id).values(gdrive_refresh_token="made-up")
            )
            await session.commit()

    monkeypatch.setattr("app.services.gdrive.Credentials.refresh", expired)
    _save_settings(admin, f"json://{service.host}", failure=True)
    live_app.run(log_in_to_google(_user_id(admin)))
    assert _sync(admin) == "error"

    titles = [title for title, _ in service.messages(2)]
    assert titles == ["SMS Web Viewer - Action Required", "SMS Web Viewer Sync Failed"]


def test_a_sync_does_not_wait_for_a_slow_service(live_app, admin, service, allow_private, drive, monkeypatch):
    monkeypatch.setattr(notifier, "SEND_SECONDS", 8)
    _save_settings(admin, f"json://{service.host}/drip", success=True)
    started = time.monotonic()
    live_app.run(run_ingestion_pipeline(_user_id(admin)))
    checked(admin.get("/health"))
    took = time.monotonic() - started

    service.messages()
    assert service.hanging_up.wait(20)
    assert took < 8, "the sync waited for its alert"


def test_a_failing_alert_does_not_fail_the_sync(admin, drive, caplog):
    _save_settings(admin, f"json://127.0.0.1/{SECRET}", success=True)
    assert _sync(admin) == "success"
    deadline = time.monotonic() + 20
    while "could not be sent" not in caplog.text and time.monotonic() < deadline:
        time.sleep(0.05)
    assert f"1 of 1 notifications could not be sent. Address 1 (json://...): {notification_sender.PRIVATE}" in caplog.text


def test_database_errors_do_not_show_what_was_being_saved(live_app):
    async def fail():
        async with async_session_maker() as session:
            await session.execute(text("UPDATE missing SET notification_urls = :urls"), {"urls": f"ntfy://{SECRET}"})

    with pytest.raises(Exception) as failed:
        live_app.run(fail())
    assert "missing" in str(failed.value)
    assert SECRET not in str(failed.value)
