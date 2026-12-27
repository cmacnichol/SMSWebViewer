"""AI assistants that start the tools themselves with `python -m app.mcp`, instead of connecting over the network.

Each test starts the command as a process of its own, on the database of the running app.
"""

import contextlib
import json
import os
import re
import subprocess
import sys

import pytest

from tests.conftest import REPO
from tests.support import DANA, LocalAiClient, ai_client, checked, get_json
from tests.test_api_tokens import change_token, create_token, stop_token, token  # noqa: F401, the last two are fixtures
from tests.test_first_login import mark  # noqa: F401, a fixture

# Starts the command after doing something else first
START = """
import logging, runpy
import app.core.mcp_server
%s
runpy.run_module("app.mcp", run_name="__main__")
"""
CHECK_OFTEN = START % "app.core.mcp_server.MCP_RECHECK_SECONDS = 0.1"
CHECK_ONLY_REQUESTS = START % "app.core.mcp_server.MCP_RECHECK_SECONDS = 1000"
SLOW_SYNC = START % """
import asyncio
from app.services import pipeline

async def run_slowly(*args, **options):
    await asyncio.sleep(2)
    await run(*args, **options)

run, pipeline._run_pipeline = pipeline._run_pipeline, run_slowly
app.core.mcp_server.MCP_RECHECK_SECONDS = 0.1
"""
LOG_SOMETHING = START % "logging.getLogger('app.made_up').debug('made-up line')"


class Assistant:
    """Talks to the command by hand, to see everything it writes."""

    def __init__(self, process):
        self._process = process

    def send(self, method, **message):
        line = json.dumps({"jsonrpc": "2.0", "method": method, **message})
        self._process.stdin.write(line + "\n")
        self._process.stdin.flush()

    def ask(self, method, **params):
        self.send(method, id=1, params=params)
        return json.loads(self._process.stdout.readline())

    def leave(self):
        """Close the connection, and return the rest of what the command writes, and how it ends."""
        output, log = self._process.communicate(timeout=60)
        return output, log, self._process.returncode

    def wait_until_stopped(self):
        """The same without closing the connection."""
        self._process.wait(timeout=60)
        return self.leave()


@pytest.fixture
def start(live_app):
    """Call it with a token to start the command as an AI assistant would."""
    with contextlib.ExitStack() as processes:

        def start(token, *command, **settings):
            environment = os.environ | {"PYTHONPATH": str(REPO), "MCP_API_TOKEN": token} | settings
            pipes = dict.fromkeys(["stdin", "stdout", "stderr"], subprocess.PIPE)
            command = [sys.executable, *(command or ["-m", "app.mcp"])]
            process = processes.enter_context(subprocess.Popen(command, env=environment, encoding="utf-8", **pipes))
            processes.callback(process.kill)
            return Assistant(process)

        yield start


@pytest.fixture
def connect(start):
    """The same, and introduce the assistant."""

    def connect(*arguments, **settings):
        assistant = start(*arguments, **settings)
        client = {"name": "test", "version": "1"}
        answer = assistant.ask("initialize", protocolVersion="2024-11-05", capabilities={}, clientInfo=client)
        assert answer["result"]["serverInfo"]["name"] == "SMS Viewer"
        assistant.send("notifications/initialized")
        return assistant

    return connect


def test_the_readme_starts_this_command():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    # On the same computer, and over SSH
    assert re.findall(r'"smsviewer",\s+"python",\s+"-m",\s+"(.+?)"', readme) == ["app.mcp"] * 2


def test_it_offers_the_same_tools_as_over_the_network(live_app, admin):
    assert LocalAiClient(create_token(admin)).tool_names() == ai_client(live_app, admin).tool_names()


@pytest.mark.usefixtures("admin_backup", "regular_user_backup")
def test_a_token_reads_only_its_owners_messages(regular_user):
    ai = LocalAiClient(create_token(regular_user))
    assert "Please keep the party secret" in {found["body"] for found in ai.records("search_messages", query="party")}
    assert ai.records("search_messages", query="lunch") == []


@pytest.mark.usefixtures("admin_backup", "regular_user_backup")
def test_an_admins_global_token_reads_everyones_messages(admin):
    (database,) = LocalAiClient(create_token(admin, is_global=True)).records("get_database_stats")
    assert (database["total_sms"], database["total_mms"], database["total_calls"]) == (13, 7, 10)


def test_quotes_around_the_token_are_ignored(connect, token):
    # Docker keeps the quotes around a value in the file it is given with --env-file
    assert "result" in connect(f'"{token}"').ask("tools/list")


def test_a_missing_token_is_explained(start):
    for missing in ("", " "):
        output, log, exit_code = start(missing).wait_until_stopped()
        assert (output, exit_code) == ("", 1)
        assert "MCP_API_TOKEN is empty or not set.\n1. Open SMS Web Viewer in your browser, click API Tokens" in log
        assert "Traceback" not in log


def test_a_token_that_is_no_longer_valid_is_explained(start, token, stop_token):
    _, refusal = stop_token()
    output, log, exit_code = start(token).wait_until_stopped()
    assert (output, exit_code) == ("", 1)
    assert f"The API token in MCP_API_TOKEN was refused: {refusal['detail']}\n1. Open SMS Web Viewer" in log
    assert "Traceback" not in log and token not in log


def test_an_account_that_must_change_its_password_is_told_so(start, token, mark):
    mark()
    output, log, exit_code = start(token).wait_until_stopped()
    assert (output, exit_code) == ("", 1)
    assert "was refused: Log in on the web page and choose a new password first. Then restart" in log


def test_later_requests_are_refused_at_once(connect, token, stop_token):
    assistant = connect(token, "-c", CHECK_ONLY_REQUESTS)
    assert "result" in assistant.ask("tools/call", name="get_database_stats", arguments={})
    _, refusal = stop_token()
    answer = assistant.ask("tools/call", name="get_database_stats", arguments={})
    assert f"The API token in MCP_API_TOKEN was refused: {refusal['detail']}" in answer["error"]["message"]


def test_the_command_ends_with_its_token(connect, token, stop_token):
    assistant = connect(token, "-c", CHECK_OFTEN)
    _, refusal = stop_token()
    output, log, exit_code = assistant.wait_until_stopped()
    assert (output, exit_code) == ("", 1)
    assert f"The API token in MCP_API_TOKEN was refused: {refusal['detail']}\n1. Open SMS Web Viewer" in log


def test_the_command_does_not_get_other_rights_while_it_runs(live_app, connect, admin):
    token = create_token(admin)
    assistant = connect(token, "-c", CHECK_ONLY_REQUESTS)
    change_token(live_app, token, is_global=True)
    answer = assistant.ask("tools/call", name="get_database_stats", arguments={})
    assert "now has other rights. Restart the AI assistant" in answer["error"]["message"]


@pytest.mark.parametrize("is_revoked", [False, True], ids=["the assistant leaves", "the token is revoked"])
def test_a_sync_goes_on_when(connect, admin, is_revoked):
    # A folder is chosen but Google Drive isn't connected, so the sync stops before using the network
    checked(admin.post("/api/gdrive/settings", json={"folder_id": "made-up-folder", "notify_on_failure": False}))
    assistant = connect(create_token(admin), "-c", SLOW_SYNC)
    assert "result" in assistant.ask("tools/call", name="trigger_background_sync", arguments={})
    if is_revoked:
        checked(admin.delete("/api/user/tokens/all"))
        assert assistant.wait_until_stopped()[2] == 1
    else:
        assert assistant.leave()[2] == 0
    assert get_json(admin, "/api/sync/status")["status"] == "error"  # it was "never" before the sync ran


@pytest.mark.usefixtures("regular_user_backup")
def test_only_answers_are_written_to_standard_output_and_nothing_private_to_the_log(connect, token):
    assistant = connect(token, "-c", LOG_SOMETHING, LOG_LEVEL="DEBUG")
    # ask() fails if the next line isn't an answer
    answers = [
        assistant.ask("tools/call", name="search_messages", arguments={"query": "party"}),
        assistant.ask("tools/call", name="get_conversation_text", arguments={"normalized_number": DANA, "days": 99999}),
        assistant.ask("tools/call", name="get_conversation_context", arguments={"normalized_number": ["party"]}),
        assistant.ask("tools/call", name="party", arguments={}),
    ]
    assert "Please keep the party secret" in str(answers[0]["result"])
    output, log, exit_code = assistant.leave()
    assert (output, exit_code) == ("", 0)
    assert "[DEBUG] app.made_up: made-up line" in log
    assert token not in log and "party" not in log
