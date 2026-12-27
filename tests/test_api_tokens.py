"""API tokens: the web API and MCP accept and refuse the same ones, whatever happens to a token later."""

import contextlib
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from app.core.database import engine
from app.models import ApiToken
from tests.support import checked, get_json

REQUESTS = {
    "web API": ("GET", "/api/stats"),
    "web API, only after a login": ("GET", "/api/user/me"),
    "MCP connection": ("GET", "/mcp/sse/"),
    "MCP message": ("POST", "/mcp/messages/"),
}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def create_token(client, **options):
    return checked(client.post("/api/user/tokens", json=options)).json()["token"]


def change_token(live_app, token, **values):
    """Change a token in the database, for changes the app itself doesn't offer."""

    async def change():
        this_token = ApiToken.token_hash == hashlib.sha256(token.encode()).hexdigest()
        async with engine.begin() as connection:
            await connection.execute(update(ApiToken).where(this_token).values(**values))

    live_app.run(change())


def from_now(**time_span):
    return datetime.now(timezone.utc) + timedelta(**time_span)


def refusal(client, request, headers):
    """Return the status and body of a refused request."""
    method, path = REQUESTS[request]
    # A connection that is wrongly accepted never ends, so don't wait for the body of one
    with client.stream(method, path, headers=headers) as response:
        return response.status_code, response.is_error and json.loads(response.read())


class McpConnection:
    """An open MCP connection, handled by hand because the MCP client hides how the app answers a message."""

    def __init__(self, client, token, response):
        self._client = client
        self._token = token
        self._lines = response.iter_lines()
        self._messages_path = self._next_data()

    def _next_data(self):
        return next(line for line in self._lines if line.startswith("data: ")).removeprefix("data: ")

    def post(self, method, token=None, **message):
        """Post a message to this connection, with another token if one is given."""
        message = {"jsonrpc": "2.0", "method": method, **message}
        return self._client.post(self._messages_path, headers=bearer(token or self._token), json=message)

    def ask(self, method, **params):
        checked(self.post(method, id=1, params=params))
        return json.loads(self._next_data())["result"]

    def call(self, tool, **arguments):
        return json.loads(self.ask("tools/call", name=tool, arguments=arguments)["content"][0]["text"])

    def wait_until_ended(self):
        """Fails after the 10 seconds without news that `connect` allows, or if it is cut off uncleanly."""
        assert [line for line in self._lines if line.startswith("data: ")] == []


@contextlib.contextmanager
def connect(client, token):
    # Less than the 15 seconds between the signs of life that the app sends on an open connection
    with client.stream("GET", "/mcp/sse/", headers=bearer(token), timeout=10) as response:
        assert response.status_code == 200
        connection = McpConnection(client, token, response)
        connection.ask(
            "initialize", protocolVersion="2024-11-05", capabilities={}, clientInfo={"name": "test", "version": "1"}
        )
        checked(connection.post("notifications/initialized"))
        yield connection


@pytest.fixture
def check_often(monkeypatch):
    monkeypatch.setattr("app.main.MCP_RECHECK_SECONDS", 0.1)


@pytest.fixture
def token(regular_user):
    return create_token(regular_user, expires_in_days=1)


@pytest.fixture(params=["expired", "revoked", "owner deleted", "owner missing"])
def stop_token(request, live_app, admin, regular_user, token):
    """Call it to make the token invalid. It returns the refusal to expect from then on."""

    def stop():
        if request.param == "expired":
            change_token(live_app, token, expires_at=from_now(minutes=-1))
            return 401, {"detail": "API Token has expired"}
        if request.param == "revoked":
            checked(regular_user.delete("/api/user/tokens/all"))
        elif request.param == "owner deleted":
            checked(admin.delete(f"/api/user/{get_json(regular_user, '/api/user/me')['id']}"))
        else:
            change_token(live_app, token, user_id=None)
        return 401, {"detail": "Invalid API Token"}

    return stop


@pytest.mark.parametrize("expires_at", [None, from_now(hours=1)], ids=["never expires", "expires later"])
def test_a_valid_token_is_accepted(live_app, anonymous, token, expires_at):
    change_token(live_app, token, expires_at=expires_at)
    assert checked(anonymous.get("/api/stats", headers=bearer(token))).json()["total_sms"] == 0
    with connect(anonymous, token) as connection:
        assert connection.call("get_database_stats")["total_sms"] == 0


@pytest.mark.parametrize("request_kind", REQUESTS)
def test_a_token_that_is_no_longer_valid_is_refused(anonymous, token, stop_token, request_kind):
    expected = stop_token()
    assert refusal(anonymous, request_kind, bearer(token)) == expected


@pytest.mark.parametrize("request_kind", REQUESTS)
def test_an_unknown_token_is_refused(anonymous, request_kind):
    assert refusal(anonymous, request_kind, bearer("mcp_made_up")) == (401, {"detail": "Invalid API Token"})


@pytest.mark.parametrize("request_kind", REQUESTS)
def test_a_token_is_required(anonymous, request_kind):
    status, _ = refusal(anonymous, request_kind, {})
    assert status == 401


@pytest.mark.parametrize("request_kind", REQUESTS)
def test_a_refusal_is_logged_without_the_token(anonymous, live_app, token, caplog, request_kind):
    change_token(live_app, token, expires_at=from_now(minutes=-1))
    caplog.set_level("DEBUG")
    refusal(anonymous, request_kind, bearer(token))
    assert "API token refused" in caplog.text
    assert token not in caplog.text


def test_later_messages_are_refused_at_once(anonymous, token, stop_token):
    with connect(anonymous, token) as connection:
        status, body = stop_token()
        response = connection.post("tools/list", id=2)
        assert (response.status_code, response.json()) == (status, body)


def test_a_connection_that_only_listens_ends_with_its_token(anonymous, token, stop_token, check_often):
    with connect(anonymous, token) as connection:
        stop_token()
        connection.wait_until_ended()


def test_a_connection_stays_open_while_its_token_is_valid(anonymous, token, check_often):
    with connect(anonymous, token) as connection:
        time.sleep(1)
        assert connection.call("get_database_stats")["total_sms"] == 0


def test_a_message_needs_the_token_that_opened_the_connection(anonymous, admin, regular_user, token):
    same_users_other_token = create_token(regular_user)
    with connect(anonymous, token) as connection:
        for other_token in (create_token(admin, is_global=True), same_users_other_token):
            response = connection.post("tools/call", other_token, id=2, params={"name": "get_database_stats"})
            assert response.status_code == 404
        assert connection.call("get_database_stats")["total_sms"] == 0


@pytest.mark.parametrize("change", ["scope", "owner"])
def test_a_connection_doesnt_outlive_the_rights_it_was_opened_with(
    live_app, anonymous, admin, regular_user, change, check_often
):
    token = create_token(admin, is_global=True)
    robin = get_json(regular_user, "/api/user/me")["id"]
    with connect(anonymous, token) as connection:
        change_token(live_app, token, **({"is_global": False} if change == "scope" else {"user_id": robin}))
        assert connection.post("tools/call", id=2, params={"name": "get_database_stats"}).status_code == 404
        connection.wait_until_ended()
    with connect(anonymous, token) as connection:
        assert connection.call("get_database_stats")["total_sms"] == 0


@pytest.mark.parametrize("address", ["192.168.1.100:8000", "messages.example.com"])
def test_an_assistant_can_use_any_name_of_the_app(anonymous, token, address):
    """The token is enough. The MCP package has a check of its own, which would only accept names it is told."""
    anonymous.headers.update({"Host": address, "Origin": f"https://{address}"})
    with connect(anonymous, token) as connection:
        assert connection.call("get_database_stats")["total_sms"] == 0


def test_a_connection_ends_when_the_assistant_disconnects(anonymous, token, check_often):
    with connect(anonymous, token) as connection:
        pass
    deadline = time.monotonic() + 10
    while connection.post("ping", id=2).status_code != 404:
        assert time.monotonic() < deadline, "The app still accepts messages for the closed connection"
        time.sleep(0.05)
