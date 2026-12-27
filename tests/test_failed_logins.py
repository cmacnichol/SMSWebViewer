"""Repeated failed logins are slowed down, and what they are told doesn't show which accounts exist."""

import statistics
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from playwright.sync_api import expect
from sqlalchemy import insert

from app.api import user_auth
from app.core import login_limits
from app.core.config import get_settings
from app.core.database import engine
from app.models import User
from tests.support import checked, get_json, log_in, log_in_as_first_admin
from tests.test_first_login import tab  # noqa: F401, a fixture
from tests.test_logging import google, start  # noqa: F401, fixtures

OWNER, ATTACKER = "198.51.100.1", "203.0.113.1"


@pytest.fixture
def attempt(anonymous, monkeypatch):
    """Call it to log in from an address, as a trusted proxy reports it. Returns the answer."""
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXIES", "127.0.0.1")

    def log_in_from(address, password="wrong", username="admin"):
        anonymous.headers["X-Forwarded-For"] = address
        anonymous.cookies.clear()
        return log_in(anonymous, username, password)

    return log_in_from


@pytest.fixture
def clock(monkeypatch):
    """The time that the limits see. It only moves when a test changes `clock.now`."""
    clock = types.SimpleNamespace(now=1000.0)
    monkeypatch.setattr(login_limits, "time", types.SimpleNamespace(monotonic=lambda: clock.now))
    return clock


def _statuses(answers):
    return [answer.status_code for answer in answers]


# ---- The limit for an address


def test_an_address_has_to_wait_after_20_failures(admin, attempt, clock, monkeypatch):
    assert _statuses(attempt(ATTACKER) for _ in range(20)) == [400] * 20

    checks = []
    monkeypatch.setattr(user_auth, "verify_password", lambda *arguments: checks.append(arguments) or True)
    for username in ("admin", "nobody"):
        refused = attempt(ATTACKER, "admin", username)
        assert refused.status_code == 429
        assert refused.headers["Retry-After"] == "300"
        assert refused.json() == {"detail": "Too many failed logins. Try again in 5 minutes."}
        assert "set-cookie" not in refused.headers
    assert checks == [], "the password isn't even looked at"
    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXIES", "127.0.0.1")

    # It affects neither the owner, who comes from another address, nor anyone who is logged in
    assert attempt(OWNER, "admin").status_code == 200
    checked(admin.get("/api/contacts", headers={"X-Forwarded-For": ATTACKER}))


def test_waiting_always_helps(attempt, clock):
    """However often someone tries in the meantime, and also if they know the password."""
    assert _statuses(attempt(ATTACKER) for _ in range(20)) == [400] * 20
    for waited, message in ((60, "4 minutes"), (239, "2 minutes"), (241, "1 minute"), (299, "1 minute")):
        clock.now = 1000.0 + waited
        refused = [attempt(ATTACKER, "admin") for _ in range(30)]
        assert _statuses(refused) == [429] * 30
        assert refused[-1].headers["Retry-After"] == str(300 - waited)
        assert refused[-1].json()["detail"] == f"Too many failed logins. Try again in {message}."

    clock.now = 1300.0
    assert _statuses(attempt(ATTACKER) for _ in range(20)) == [400] * 20
    assert attempt(ATTACKER).status_code == 429


def test_only_failed_logins_count(attempt, clock):
    assert _statuses(attempt(OWNER, "admin") for _ in range(25)) == [200] * 25
    assert _statuses(attempt(OWNER) for _ in range(19)) == [400] * 19
    assert attempt(OWNER, "admin").status_code == 200
    # Otherwise someone with an account could keep trying to get into another one
    assert _statuses([attempt(OWNER), attempt(OWNER)]) == [400, 429]


def test_many_logins_at_the_same_moment_get_no_more_tries(anonymous, monkeypatch):
    check_password = user_auth.verify_password

    def check_slowly(*arguments):
        time.sleep(0.5)
        return check_password(*arguments)

    monkeypatch.setattr(user_auth, "verify_password", check_slowly)
    with ThreadPoolExecutor(40) as threads:
        url = anonymous.base_url.join("/api/user/login")
        guess = {"username": "admin", "password": "wrong"}
        answers = list(threads.map(lambda _: httpx.post(url, data=guess, timeout=30), range(40)))
    assert sorted(_statuses(answers)) == [400] * 20 + [429] * 20


def test_addresses_of_one_connection_count_together(attempt, clock):
    """Everyone with IPv6 has at least a /64 network, which has more addresses than anyone could count."""
    network = [f"2001:db8:0:1::{number:x}" for number in range(1, 21)]
    assert _statuses(attempt(address) for address in network) == [400] * 20
    assert attempt("2001:db8:0:1:ffff::1").status_code == 429
    assert attempt("2001:db8:0:2::1").status_code == 400

    # Two ways to write the same address, which isn't in a network with every other one that is written like this
    assert _statuses(attempt(f"::ffff:{ATTACKER}") for _ in range(10)) == [400] * 10
    assert _statuses(attempt(ATTACKER) for _ in range(11)) == [400] * 10 + [429]
    assert attempt(f"::ffff:{OWNER}").status_code == 400


# ---- The limit for an account


@pytest.mark.parametrize("username", ["admin", "nobody"])
def test_while_an_account_is_under_attack_every_address_gets_three_tries(attempt, clock, username):
    network = [f"203.0.113.{number}" for number in range(1, 26)]
    assert _statuses(attempt(address, username=username) for address in network for _ in range(2)) == [400] * 50

    assert _statuses(attempt(address, username=username) for address in network) == [400] * 25
    refused = [attempt(address, username=username) for address in network]
    assert _statuses(refused) == [429] * 25
    assert refused[0].headers["Retry-After"] == "300"
    # They can still try other accounts, as far as their own limit goes
    assert _statuses(attempt(network[0], username="someone else") for _ in range(18)) == [400] * 17 + [429]

    # The owner has tries that nobody else can use up, however long the attack lasts
    for minutes in range(0, 60, 2):
        clock.now = 1000.0 + minutes * 60
        for address in network:
            attempt(address, username=username)
        owner = attempt(f"198.51.100.{minutes}", "admin", username)
        assert owner.status_code == (200 if username == "admin" else 400)


def test_the_counts_do_not_use_up_the_memory(attempt, clock, monkeypatch):
    monkeypatch.setattr(login_limits, "MAX_COUNTS", 3)
    for number in range(1, 6):
        clock.now += 1
        attempt(f"203.0.113.{number}", username="x" * 1000 + str(number))
    assert list(login_limits.addresses) == [f"203.0.113.{number}" for number in (3, 4, 5)]
    assert list(login_limits.accounts) == ["x" * 100]

    clock.now += 299  # the first two of these have ended
    attempt("203.0.113.5")
    assert list(login_limits.addresses) == ["203.0.113.5"]


def test_a_blocked_address_can_not_push_out_other_counts(attempt, clock, monkeypatch):
    for _ in range(20):
        attempt(ATTACKER)
    monkeypatch.setattr(login_limits, "MAX_COUNTS", 3)
    assert _statuses(attempt(ATTACKER, username=f"made-up-{number}") for number in range(5)) == [429] * 5
    assert list(login_limits.accounts) == ["admin"]


# ---- What a failed login shows


def test_every_failed_login_gets_the_same_answer(live_app, attempt):
    async def add_account_without_password():
        async with engine.begin() as connection:
            await connection.execute(insert(User).values(id="oidc", username="oidc", role="user"))

    live_app.run(add_account_without_password())
    logins = [(name, password) for name in ("admin", "oidc", "nobody") for password in ("wrong", "x" * 5000, "a\0b")]
    answers = [attempt(f"203.0.113.{number}", password, name) for number, (name, password) in enumerate(logins)]
    assert {(answer.status_code, answer.text) for answer in answers} == {
        (400, '{"detail":"Incorrect username or password"}')
    }


def test_every_failed_login_takes_about_as_long(start):  # noqa: F811
    """Whether or not there is such an account. Here, checking a password takes as long as it does outside the tests."""
    times = {"admin": [], "nobody": []}
    with httpx.Client(base_url=start().web_app(), timeout=60) as client:
        log_in_as_first_admin(client)
        for _ in range(9):
            for name, seconds in times.items():
                began = time.perf_counter()
                assert log_in(client, name, "wrong").status_code == 400
                seconds.append(time.perf_counter() - began)
    known, unknown = (statistics.median(seconds) for seconds in times.values())
    assert 0.5 < unknown / known < 2, times


def test_checking_a_password_does_not_hold_up_the_app(admin, anonymous, monkeypatch):
    checking = threading.Event()

    def check_slowly(*_):
        checking.set()
        time.sleep(3)
        return False

    monkeypatch.setattr(user_auth, "verify_password", check_slowly)
    with ThreadPoolExecutor(1) as thread:
        login = thread.submit(log_in, anonymous, "admin", "wrong")
        assert checking.wait(30)
        began = time.monotonic()
        assert get_json(admin, "/api/contacts") == []
        assert time.monotonic() - began < 2
        assert login.result().status_code == 400


def test_the_log_shows_where_logins_come_from(attempt, caplog):
    attempt(OWNER, "admin")
    for _ in range(20):
        attempt(ATTACKER, username="y" * 1000)
    attempt(ATTACKER, "admin")
    messages = [record.getMessage() for record in caplog.records if record.name == "app.api.user_auth"]
    assert messages[0] == f"User admin logged in successfully via Basic Auth from {OWNER}."
    assert set(messages[1:21]) == {f"Failed Basic Auth login attempt from {ATTACKER} for username: {'y' * 100}"}
    assert messages[21:] == [
        f"Too many failed logins, so refused Basic Auth login attempt from {ATTACKER} for username: admin"
    ]


def test_the_page_says_when_to_try_again(tab):  # noqa: F811
    login_limits.addresses["127.0.0.1"] = login_limits.Count(time.monotonic() + 200, failures=20)
    tab.goto("/")
    tab.locator("#login-username").fill("admin")
    tab.locator("#login-password").fill("admin")
    tab.locator("#login-form button").click()
    expect(tab.locator("#login-error")).to_have_text("Too many failed logins. Try again in 4 minutes.")
    expect(tab.locator("#login-form button")).to_be_enabled()
