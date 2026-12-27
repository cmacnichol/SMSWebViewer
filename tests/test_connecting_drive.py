"""Connecting Google Drive, which only the browser that started it can complete, and disconnecting it."""

import html
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import expect
from sqlalchemy import select, text, update

from app.core.config import get_settings
from app.core.database import async_session_maker, engine
from app.models import AppConfig, DriveAttempt
from app.services import gdrive
from tests.support import answer_from_google, checked, connect_drive, get_json, log_in
from tests.test_drive_connection import (  # noqa: F401, alerts and user are fixtures
    LOGIN_EXPIRED,
    SERVER_ERROR,
    UNREACHABLE,
    _connected,
    _sync,
    alerts,
    user,
)
from tests.test_first_login import tab  # noqa: F401, a fixture

ATTEMPT = "drive_attempt"


def _start(client):
    """Click Connect, and return the address at Google that the browser is sent to."""
    return get_json(client, "/api/auth/login")["url"]


def _come_back(client, url, **answer):
    """Agree at Google, or do what `answer` says, and return what the page is told."""
    return _result(client.get(answer_from_google(url, **answer)))


def _result(response):
    assert response.status_code == 307, response.text
    (result,) = re.findall(r"^/static/index\.html\?auth=(\w+)$", response.headers["location"])
    return result


@pytest.fixture
def no_login(monkeypatch):
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")


@pytest.fixture
def expire(live_app):
    """Call it to let the 10 minutes of every attempt pass."""

    async def end_all():
        async with async_session_maker() as session:
            await session.execute(update(DriveAttempt).values(expires_at=datetime.now(timezone.utc)))
            await session.commit()

    return lambda: live_app.run(end_all())


def _own_lines(caplog):
    """What the app itself logs. test_logging.py covers the web server, which logs the address of each request."""
    return "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("app."))


def _everything_in(app):
    """All text in the app's database, and with SQLite all bytes in its file, also those that aren't used any more."""

    async def read():
        async with engine.connect() as connection:
            if engine.dialect.name == "sqlite":
                return (await connection.exec_driver_sql("PRAGMA database_list")).first().file
            tables = await connection.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
            rows = [(await connection.execute(text(f"SELECT * FROM {table}"))).all() for table in tables]
            return repr(rows)

    found = app.run(read())
    if engine.dialect.name != "sqlite":
        return found
    with open(found, "rb") as file:
        return file.read().decode("latin-1")


# ---- Who can complete an attempt


def test_connecting(live_app, admin, google):
    url = _start(admin)
    asked = parse_qs(urlsplit(url).query)
    assert asked["scope"] == ["https://www.googleapis.com/auth/drive.readonly"]
    assert (asked["access_type"], asked["prompt"]) == (["offline"], ["consent"])
    cookie = admin.cookies[ATTEMPT]
    assert cookie not in url

    assert _come_back(admin, url) == "success"
    assert ATTEMPT not in admin.cookies
    assert google.requests == ["token"]
    assert _connected(admin)
    assert get_json(admin, "/api/gdrive/folders") == [{"id": "made-up-folder", "name": "Backups"}]

    everything = _everything_in(live_app)
    assert "encrypted:" in everything
    for secret in (*google.logins, *google.access_tokens, *google.used_codes, cookie):
        assert secret not in everything


@pytest.mark.parametrize("https", [False, True])
def test_the_cookie_follows_the_same_rules_as_the_one_for_logins(admin, google, monkeypatch, https):
    if https:
        monkeypatch.setattr(get_settings(), "TRUSTED_PROXIES", "127.0.0.1")
        admin.headers["X-Forwarded-Proto"] = "https"
    rules = checked(admin.get("/api/auth/login")).headers["set-cookie"].lower().split("; ")[1:]
    login_rules = checked(log_in(admin, "admin", "admin")).headers["set-cookie"].lower().split("; ")[1:]
    assert set(rules) - {"max-age=600"} == {rule for rule in login_rules if not rule.startswith("max-age=")}
    assert {"httponly", "samesite=lax"} <= set(rules)
    assert ("secure" in rules) is https


def _another_browser(admin, regular_user, new_client):
    client = new_client()
    checked(log_in(client, "admin", "admin"))
    return client


def _another_browser_that_knows_the_cookie(admin, regular_user, new_client):
    client = _another_browser(admin, regular_user, new_client)
    client.cookies.set(ATTEMPT, admin.cookies[ATTEMPT], domain="127.0.0.1")
    return client


def _the_same_login_without_the_cookie(admin, regular_user, new_client):
    return httpx.Client(base_url=admin.base_url, cookies={"access_token": admin.cookies["access_token"]})


def _another_user(admin, regular_user, new_client):
    return regular_user


def _another_user_in_the_same_browser(admin, regular_user, new_client):
    regular_user.cookies.set(ATTEMPT, admin.cookies[ATTEMPT], domain="127.0.0.1")
    return regular_user


def _another_user_who_has_started_too(admin, regular_user, new_client):
    _start(regular_user)
    return regular_user


@pytest.mark.parametrize(
    "someone_else",
    [
        _another_browser,
        _another_browser_that_knows_the_cookie,
        _the_same_login_without_the_cookie,
        _another_user,
        _another_user_in_the_same_browser,
        _another_user_who_has_started_too,
    ],
)
def test_nobody_else_can_complete_it(admin, regular_user, new_client, google, someone_else):
    url = _start(admin)
    other = someone_else(admin, regular_user, new_client)
    for answer in ({}, {"code": "made-up-code"}, {"error": "access_denied"}):
        assert _come_back(other, url, **answer) == "expired"
    assert google.requests == []
    assert not _connected(other) and not _connected(admin)

    # That takes nothing away from the person who started it
    assert _come_back(admin, url) == "success"
    assert _connected(admin) and not _connected(regular_user)


def test_logging_in_again_ends_an_attempt(admin, google):
    url = _start(admin)
    checked(admin.post("/api/user/logout"))
    assert _come_back(admin, url) == "login"
    checked(log_in(admin, "admin", "admin"))
    assert _come_back(admin, url) == "expired"
    assert (google.requests, _connected(admin)) == ([], False)


def test_an_attempt_works_only_once(admin, google):
    url = _start(admin)
    cookie = admin.cookies[ATTEMPT]
    assert _come_back(admin, url) == "success"
    checked(admin.post("/api/auth/disconnect"))
    google.requests.clear()

    admin.cookies.set(ATTEMPT, cookie, domain="127.0.0.1")
    assert _come_back(admin, url) == "expired"
    assert _come_back(admin, url, code="another-made-up-code") == "expired"
    assert (google.requests, _connected(admin)) == ([], False)


def test_only_one_of_several_requests_at_once_uses_the_attempt(admin, google):
    path = answer_from_google(_start(admin))
    answer_now = google.hold()
    cookies = dict(admin.cookies)

    def come_back(_):
        with httpx.Client(base_url=admin.base_url, cookies=cookies, timeout=30) as client:
            return _result(client.get(path))

    with ThreadPoolExecutor(8) as pool:
        results = pool.map(come_back, range(8))
        google.wait_for_requests(1)
        answer_now.set()
        assert sorted(results) == ["expired"] * 7 + ["success"]
    assert google.requests == ["token"]


def test_an_attempt_expires(live_app, admin, google, expire):
    url = _start(admin)
    expire()
    assert _come_back(admin, url) == "expired"
    assert (google.requests, _connected(admin)) == ([], False)

    # The next one works, and removes the old one
    connect_drive(admin)

    async def count():
        async with async_session_maker() as session:
            return len((await session.scalars(select(DriveAttempt))).all())

    assert live_app.run(count()) == 0


def test_an_attempt_lasts_ten_minutes(live_app, admin, google):
    before = datetime.now(timezone.utc)
    _start(admin)

    async def expiry():
        async with async_session_maker() as session:
            return (await session.scalars(select(DriveAttempt.expires_at))).one()

    left = live_app.run(expiry()).replace(tzinfo=timezone.utc) - before
    assert 600 <= left.total_seconds() < 610


@pytest.mark.parametrize("query", ["", "?code=x", "?state=&code=x", "?state=made-up&code=x", "?error=access_denied"])
def test_an_answer_without_an_attempt(admin, google, query):
    assert _result(admin.get(f"/api/auth/callback{query}")) == "expired"
    _start(admin)
    assert _result(admin.get(f"/api/auth/callback{query}")) == "expired"
    assert (google.requests, _connected(admin)) == ([], False)


def test_coming_back_without_a_login(admin, anonymous, google):
    path = answer_from_google(_start(admin))
    assert _result(anonymous.get(path)) == "login"
    assert _result(anonymous.get(path, headers={"Authorization": "Bearer mcp_made_up"})) == "login"
    assert google.requests == []


def test_a_code_from_another_attempt_is_no_use(admin, regular_user, google):
    """Someone could swap the code in the address for one of their own, so that their backups are imported here."""
    code = parse_qs(urlsplit(answer_from_google(_start(regular_user))).query)["code"][0]
    assert _come_back(admin, _start(admin), code=code) == "failed"
    assert not _connected(admin)


@pytest.mark.usefixtures("no_login")
def test_without_login(anonymous, new_client, google):
    """There are no login sessions then, so only the cookie tells browsers apart."""
    url = _start(anonymous)
    assert _come_back(httpx.Client(base_url=anonymous.base_url), url) == "expired"
    assert google.requests == []
    assert _come_back(anonymous, url) == "success"
    assert _connected(anonymous)


# ---- How it can fail


@pytest.mark.parametrize(("error", "result"), [("access_denied", "declined"), ("made-up-secret-error", "failed")])
def test_declining_at_google(admin, google, caplog, error, result):
    url = _start(admin)
    assert _come_back(admin, url, error=error) == result
    assert ATTEMPT not in admin.cookies
    assert _come_back(admin, url) == "expired"
    assert (google.requests, _connected(admin)) == ([], False)
    assert "made-up-secret" not in _own_lines(caplog)


def test_declining_keeps_an_earlier_connection(admin, google):
    connect_drive(admin)
    assert _come_back(admin, _start(admin), error="access_denied") == "declined"
    assert _connected(admin)


def _refuses(google):
    google.login_error = 401, {"error": "invalid_client", "error_description": "made-up-secret-text"}


def _is_broken(google):
    google.login_error = 502, "<html>made-up-secret-text</html>"


def _is_unreachable(google):
    google.url = UNREACHABLE


@pytest.mark.parametrize(
    ("google_does", "logged"),
    [(_refuses, "InvalidClientError"), (_is_broken, "Error"), (_is_unreachable, "ConnectionError")],
)
def test_google_does_not_give_a_login(admin, google, caplog, google_does, logged):
    google_does(google)
    url = _start(admin)
    state, cookie = parse_qs(urlsplit(url).query)["state"][0], admin.cookies[ATTEMPT]
    assert _come_back(admin, url) == "failed"
    assert not _connected(admin)
    log = _own_lines(caplog)
    assert re.search(rf"Google Drive couldn't be connected for user \S+ \(\w*{logged}\)", log)
    for secret in ("made-up-secret", "made-up-code", state, cookie):
        assert secret not in log


def test_the_google_credentials_are_missing(admin):
    answer = admin.get("/api/auth/login")
    assert answer.status_code == 400
    assert "Set GCP_CLIENT_ID and GCP_CLIENT_SECRET" in answer.json()["detail"]
    assert ATTEMPT not in admin.cookies


# ---- Disconnecting


async def _saved_login():
    async with async_session_maker() as session:
        columns = AppConfig.gdrive_refresh_token, AppConfig.gdrive_access_token, AppConfig.gdrive_token_expiry
        return [tuple(row) for row in await session.execute(select(*columns))]


NOTHING = [(None, None, None)]


def test_disconnecting_withdraws_the_access_at_google(live_app, admin, google):
    connect_drive(admin)
    answer_now = google.hold("revoke")
    with ThreadPoolExecutor(1) as pool:
        disconnected = pool.submit(admin.post, "/api/auth/disconnect")
        google.wait_for("revoke")
        # The login is deleted here first
        assert live_app.run(_saved_login()) == NOTHING
        assert google.logins
        answer_now.set()
        assert checked(disconnected.result()).json() == {"status": "success", "access_withdrawn": True}
    assert (google.logins, google.access_tokens) == (set(), set())
    assert not _connected(admin)

    # Once more changes nothing
    google.requests.clear()
    assert checked(admin.post("/api/auth/disconnect")).json()["access_withdrawn"] is True
    assert google.requests == []


def _never_answers(google):
    google.hold("revoke")


def _answers_with_an_error(google):
    google.revoke_error = 503, "<html>made-up-secret-text</html>"


@pytest.mark.parametrize("google_does", [_is_unreachable, _never_answers, _answers_with_an_error])
def test_disconnecting_when_google_does_not_help(live_app, admin, google, caplog, monkeypatch, google_does):
    monkeypatch.setattr(gdrive, "REVOKE_SECONDS", 0.5)
    connect_drive(admin)
    google_does(google)
    assert checked(admin.post("/api/auth/disconnect", timeout=5)).json()["access_withdrawn"] is False
    assert live_app.run(_saved_login()) == NOTHING
    assert "made-up-login" not in caplog.text and "made-up-secret" not in caplog.text


def test_disconnecting_after_the_access_was_withdrawn_at_google(admin, google):
    connect_drive(admin)
    google.logins.clear()
    google.access_tokens.clear()
    assert checked(admin.post("/api/auth/disconnect")).json()["access_withdrawn"] is True
    assert not _connected(admin)


def test_others_with_the_same_google_account_have_to_reconnect(live_app, user, regular_user, google, alerts):  # noqa: F811
    connect_drive(regular_user)
    checked(regular_user.post("/api/auth/disconnect"))
    assert _connected(user)
    assert _sync(live_app, user) == ("error", gdrive.LOGIN_EXPIRED)
    assert not _connected(user)
    assert alerts == [LOGIN_EXPIRED]
    connect_drive(user)
    assert _sync(live_app, user) == ("success", "")


# ---- In a browser


@pytest.fixture
def google_page(tab, live_app, google, monkeypatch):  # noqa: F811
    """Google's page, on its own site, where someone can agree or not. Both links lead through another address there.

    Returns the tab, which is on the app's page.
    """
    monkeypatch.setattr(get_settings(), "OAUTH_REDIRECT_URI", f"{live_app.url}/api/auth/callback")
    back = {}

    def show(route):
        url = route.request.url
        back["/agree"] = live_app.url + answer_from_google(url)
        back["/decline"] = live_app.url + answer_from_google(url, error="access_denied")
        route.fulfill(content_type="text/html", body='<a href="/agree">Agree</a> <a href="/decline">Decline</a>')

    def send_back(route):
        location = back[urlsplit(route.request.url).path]
        body = f'<meta http-equiv="refresh" content="0; url={html.escape(location)}">'
        route.fulfill(content_type="text/html", body=body)

    tab.route("https://accounts.google.com/o/oauth2/auth?**", show)
    tab.route(re.compile(r"^https://accounts\.google\.com/(agree|decline)$"), send_back)
    return tab


def _open_settings(tab):  # noqa: F811
    tab.goto("/")
    expect(tab.locator("#user-name-display")).to_have_text("admin")
    tab.evaluate("new bootstrap.Modal(document.getElementById('settingsModal')).show()")
    expect(tab.locator("#gdrive-status")).to_have_text("Not Connected")


@pytest.mark.parametrize("login", ["with login", "without login"])
def test_connecting_and_disconnecting_in_chrome(google_page, live_app, admin, google, request, login):
    if login == "without login":
        request.getfixturevalue("no_login")
    else:
        cookie = {"name": "access_token", "value": admin.cookies["access_token"], "sameSite": "Lax", "url": live_app.url}
        google_page.context.add_cookies([cookie])
    message, status = google_page.locator("#gdrive-message"), google_page.locator("#gdrive-status")

    _open_settings(google_page)
    google_page.locator("#btn-connect-gdrive").click()
    google_page.get_by_text("Decline").click()
    expect(message).to_have_text("Google Drive wasn't connected, because you didn't allow it at Google.")
    expect(message).to_be_visible()
    expect(status).to_have_text("Not Connected")
    assert google_page.url == f"{live_app.url}/static/index.html"

    google_page.locator("#btn-connect-gdrive").click()
    google_page.get_by_text("Agree").click()
    expect(status).to_have_text("Connected")
    expect(message).to_be_hidden()
    assert google_page.url == f"{live_app.url}/static/index.html"
    assert "drive_attempt" not in {cookie["name"] for cookie in google_page.context.cookies()}
    assert google_page.problems == []

    google.revoke_error = SERVER_ERROR
    google_page.locator("#btn-disconnect-gdrive").click()
    expect(message).to_contain_text("the app couldn't tell Google to withdraw its access.")
    expect(message.locator("a")).to_have_attribute("href", "https://myaccount.google.com/connections")
    expect(status).to_have_text("Not Connected")
    (question,) = google_page.problems
    assert "other users who have connected the same Google account have to reconnect" in question


@pytest.mark.parametrize("result", ["expired", "failed"])
def test_the_page_explains_what_went_wrong(tab, live_app, admin, result):  # noqa: F811
    tab.context.add_cookies([{"name": "access_token", "value": admin.cookies["access_token"], "url": live_app.url}])
    tab.goto(f"/static/index.html?auth={result}")
    expect(tab.locator("#settingsModal")).to_be_visible()
    expect(tab.locator("#gdrive-message")).to_contain_text("Try again.")
    assert tab.problems == []


def test_the_page_asks_for_a_login_first(tab):  # noqa: F811
    tab.goto("/static/index.html?auth=login")
    expect(tab.locator("#login-error")).to_be_visible()
    expect(tab.locator("#login-error")).to_contain_text("you aren't logged in at this address")
    expect(tab.locator("#settingsModal")).to_be_hidden()


@pytest.mark.parametrize("word", ["constructor", "<b>x</b>", "succes"])
def test_the_page_ignores_other_words(tab, live_app, admin, word):  # noqa: F811
    tab.context.add_cookies([{"name": "access_token", "value": admin.cookies["access_token"], "url": live_app.url}])
    tab.goto(f"/static/index.html?auth={word}")
    expect(tab.locator("#user-name-display")).to_have_text("admin")
    tab.wait_for_timeout(700)
    expect(tab.locator("#settingsModal")).to_be_hidden()


def test_the_page_warns_if_google_sends_people_to_another_address(tab, live_app, admin, google):  # noqa: F811
    """That address doesn't get the cookie, so connecting would fail after all the steps at Google."""
    tab.context.add_cookies([{"name": "access_token", "value": admin.cookies["access_token"], "url": live_app.url}])
    _open_settings(tab)
    with tab.expect_event("dialog"):
        tab.locator("#btn-connect-gdrive").click()
    assert f"send you back to http://localhost:8000, but you have opened the app at {live_app.url}." in tab.problems[0]


def test_the_page_says_what_is_missing(tab, live_app, admin, google, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")
    monkeypatch.setattr(get_settings(), "SECRET_KEY", "")
    _open_settings(tab)
    tab.locator("#btn-connect-gdrive").click()
    expect(tab.locator("#gdrive-message")).to_contain_text("SECRET_KEY is not set. Create a key")
