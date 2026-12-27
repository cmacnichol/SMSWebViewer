"""Logins on the page: the server remembers each one, so that logging out or changing the password really ends it."""

import types
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from playwright.sync_api import expect
from sqlalchemy import delete, func, select, update

from app.api import user_auth
from app.core.config import get_settings
from app.core.database import engine
from app.core.security import get_password_hash
from app.models import LoginSession, User
from tests.conftest import REGULAR_PASSWORD, REGULAR_USERNAME
from tests.support import checked, get_json, log_in
from tests.test_api_tokens import bearer, create_token
from tests.test_first_login import _log_in, mark, tab  # noqa: F401, mark and tab are fixtures

ME = "/api/user/me"
NEW_PASSWORD = "made-up-new-password"
LOGIN_COOKIE = "access_token"


@pytest.fixture
def database(live_app):
    """Call it with a statement to run in the app's database. Returns the first value of the result, if any."""

    async def run(statement):
        async with engine.begin() as connection:
            result = await connection.execute(statement)
            return result.scalar() if result.returns_rows else None

    return lambda statement: live_app.run(run(statement))


@pytest.fixture
def count_logins(database):
    return lambda: database(select(func.count()).select_from(LoginSession))


@pytest.fixture
def log_in_again(new_client):
    """Call it to log in as the admin on another device."""

    def log_in_on_new_device(password="admin"):
        client = new_client()
        checked(log_in(client, "admin", password))
        return client

    return log_in_on_new_device


def _is_logged_in(client):
    status = client.get("/api/contacts").status_code
    assert status in (200, 401)
    assert client.get(ME).status_code == status
    return status == 200


def _copy_of(client):
    """Someone who has a copy of this client's cookie."""
    return httpx.Client(base_url=client.base_url, cookies={LOGIN_COOKIE: client.cookies[LOGIN_COOKIE]}, timeout=30)


def _change_password(client, current="admin", new=NEW_PASSWORD):
    return client.put("/api/user/password", json={"current_password": current, "new_password": new})


# ---- Ending logins


def test_logging_out_ends_this_login_on_the_server(log_in_again, count_logins):
    phone, laptop = log_in_again(), log_in_again()
    copy = _copy_of(phone)
    assert _is_logged_in(copy)

    checked(phone.post("/api/user/logout"))
    assert LOGIN_COOKIE not in phone.cookies
    assert not _is_logged_in(phone)
    assert not _is_logged_in(copy)
    assert _is_logged_in(laptop)
    assert count_logins() == 1

    # Once more changes nothing, with or without the cookie
    checked(copy.post("/api/user/logout"))
    checked(phone.post("/api/user/logout"))
    assert _is_logged_in(laptop)


def test_changing_the_password_ends_all_other_logins(log_in_again, regular_user):
    here, phone, laptop = log_in_again(), log_in_again(), log_in_again()
    assert _change_password(here, "wrong").status_code == 400
    assert _is_logged_in(phone)

    checked(_change_password(here))
    assert _is_logged_in(here)
    assert not _is_logged_in(phone) and not _is_logged_in(laptop)
    assert _is_logged_in(regular_user)
    assert _is_logged_in(log_in_again(password=NEW_PASSWORD))


def test_logging_out_everywhere(log_in_again, regular_user, count_logins):
    here, phone = log_in_again(), log_in_again()
    token = create_token(here)

    checked(here.post("/api/user/logout-everywhere"))
    assert LOGIN_COOKIE not in here.cookies
    assert not _is_logged_in(here) and not _is_logged_in(phone)
    assert _is_logged_in(regular_user)
    assert count_logins() == 1
    assert phone.post("/api/user/logout-everywhere").status_code == 401

    assert phone.get("/api/contacts", headers=bearer(token)).status_code == 200


def test_an_account_that_must_change_its_password_can_end_its_logins(log_in_again, mark):  # noqa: F811
    here, phone = log_in_again(), log_in_again()
    mark()
    assert get_json(here, ME)["must_change_password"] is True
    checked(phone.post("/api/user/logout"))
    assert phone.get(ME).status_code == 401
    checked(here.post("/api/user/logout-everywhere"))
    assert here.get(ME).status_code == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", ME), ("PUT", "/api/user/password"), ("POST", "/api/user/logout"), ("POST", "/api/user/logout-everywhere")],
)
def test_a_token_can_not_do_any_of_this(admin, method, path):
    token = create_token(admin)
    content = {"json": {"current_password": "admin", "new_password": NEW_PASSWORD}} if method == "PUT" else {}
    assert admin.request(method, path, headers=bearer(token), **content).status_code == 403
    assert admin.request(method, path, headers=bearer("mcp_made_up"), **content).status_code == 401
    assert _is_logged_in(admin)


def test_deleting_a_user_deletes_their_logins(admin, regular_user, count_logins):
    robin = get_json(regular_user, ME)["id"]
    assert count_logins() == 2
    checked(admin.delete(f"/api/user/{robin}"))
    assert count_logins() == 1
    assert not _is_logged_in(regular_user)


# ---- What counts as a login


def _cookie(**content):
    content = {"exp": datetime.now(timezone.utc) + timedelta(days=1)} | content
    return jwt.encode(content, get_settings().SECRET_KEY, algorithm="HS256")


def test_a_cookie_only_counts_with_a_login_that_the_server_knows(admin, anonymous, live_app):
    me = get_json(admin, ME)
    signed = jwt.decode(admin.cookies[LOGIN_COOKIE], options={"verify_signature": False})
    refused = {
        "from version 1.3.4": _cookie(sub=me["id"]),
        "of an unknown login": _cookie(sub=me["id"], sid="made-up"),
        "signed by someone else": jwt.encode(signed, "a made-up key that is long enough to sign", algorithm="HS256"),
        "not signed": jwt.encode(signed, None, algorithm="none"),
        "not a cookie of this app": "made-up",
        "empty": "",
    }
    for kind, cookie in refused.items():
        answer = httpx.get(f"{live_app.url}{ME}", cookies={LOGIN_COOKIE: cookie})
        assert answer.status_code == 401, kind
        checked(httpx.post(f"{live_app.url}/api/user/logout", cookies={LOGIN_COOKIE: cookie}))
    assert _is_logged_in(admin)


def test_a_login_ends_after_a_week(admin, log_in_again, database, count_logins):
    now = datetime.now(timezone.utc)
    ends = database(select(LoginSession.expires_at)).replace(tzinfo=timezone.utc)
    assert timedelta(days=6, hours=23) < ends - now < timedelta(days=7, minutes=1)

    database(update(LoginSession).values(expires_at=now - timedelta(seconds=1)))
    assert not _is_logged_in(admin)
    assert count_logins() == 1
    log_in_again()  # which removes it
    assert count_logins() == 1


@pytest.mark.parametrize("change", ["new password", "deleted"])
def test_a_login_does_not_start_if_the_account_changes_meanwhile(
    regular_user, anonymous, database, count_logins, monkeypatch, change
):
    """Checking a password takes a while. The logins that a change ends must include one that is just starting."""
    is_robin = User.username == REGULAR_USERNAME
    changes = {
        "new password": update(User).where(is_robin).values(password_hash=get_password_hash(NEW_PASSWORD)),
        "deleted": delete(User).where(is_robin),
    }
    check_password = user_auth.verify_password

    def check_while_the_account_changes(*arguments):
        result = check_password(*arguments)
        database(delete(LoginSession))
        database(changes[change])
        return result

    monkeypatch.setattr(user_auth, "verify_password", check_while_the_account_changes)
    assert log_in(anonymous, REGULAR_USERNAME, REGULAR_PASSWORD).status_code == 400
    assert LOGIN_COOKIE not in anonymous.cookies
    assert count_logins() == 0


def test_a_password_can_not_be_changed_twice_at_once(log_in_again, monkeypatch):
    here, phone = log_in_again(), log_in_again()
    hash_password = user_auth.get_password_hash

    def hash_while_the_phone_is_faster(password):
        monkeypatch.setattr(user_auth, "get_password_hash", hash_password)
        checked(_change_password(phone, new="made-up-password-from-the-phone"))
        return hash_password(password)

    monkeypatch.setattr(user_auth, "get_password_hash", hash_while_the_phone_is_faster)
    assert _change_password(here).status_code == 400
    assert _is_logged_in(phone) and not _is_logged_in(here)
    log_in_again(password="made-up-password-from-the-phone")


def test_oidc_logins_are_the_same(anonymous, count_logins, monkeypatch):
    async def authorize_access_token(request):
        return {"userinfo": {"sub": "made-up-sub", "email": "robin@example.com"}}

    service = types.SimpleNamespace(authorize_access_token=authorize_access_token)
    monkeypatch.setattr(user_auth.oauth, "oidc", service, raising=False)
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "OIDC")

    for _ in range(2):  # the first time, the account doesn't exist yet
        assert anonymous.get("/api/user/oidc/callback").headers["location"] == "/"
        assert get_json(anonymous, ME)["username"] == "robin@example.com"
        copy = _copy_of(anonymous)
        checked(anonymous.post("/api/user/logout"))
        assert not _is_logged_in(copy)
    assert count_logins() == 0


def test_without_login_nothing_changes_and_nothing_is_stored(anonymous, count_logins, monkeypatch):
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")
    assert _is_logged_in(anonymous)
    for headers in ({}, bearer("mcp_made_up")):
        checked(anonymous.post("/api/user/logout", headers=headers))
        assert _is_logged_in(anonymous)
    assert log_in(anonymous, "admin", "admin").status_code == 400
    assert count_logins() == 0


# ---- HTTPS


@pytest.mark.parametrize(
    ("proxies", "scheme", "secure"),
    [("127.0.0.1", "https", True), ("127.0.0.1", "http", False), ("", "https", False), ("192.0.2.1", "https", False)],
)
def test_the_cookie_is_only_sent_over_https_if_the_login_was(anonymous, monkeypatch, proxies, scheme, secure):
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXIES", proxies)
    anonymous.headers["X-Forwarded-Proto"] = scheme
    for answer in checked(log_in(anonymous, "admin", "admin")), checked(anonymous.post("/api/user/logout")):
        attributes = answer.headers["set-cookie"].split("; ")[1:]
        assert ("Secure" in attributes) == secure
        assert {"HttpOnly", "SameSite=lax", "Path=/"} <= set(attributes)


# ---- The page


def test_logging_out_everywhere_on_the_page(tab, log_in_again):  # noqa: F811
    phone = log_in_again()
    _log_in(tab, "admin")
    name = tab.locator("#user-name-display")
    expect(name).to_have_text("admin")

    # Without agreeing to it, nothing happens
    tab.evaluate("() => { window.realConfirm = confirm; window.confirm = () => false; }")
    tab.locator("#btn-logout-everywhere").click()
    tab.evaluate("() => { window.confirm = window.realConfirm; }")
    assert _is_logged_in(phone)
    assert tab.problems == []

    with tab.expect_navigation():
        tab.locator("#btn-logout-everywhere").click()  # the menu is always open here, and `tab` agrees to everything
    assert tab.problems[0] == "Log out on all your devices, including this one? Your API tokens keep working."
    expect(tab.locator("#btn-show-login")).to_be_visible()
    expect(tab.locator("#loginModal")).to_be_visible()
    assert not _is_logged_in(phone)


def test_the_page_asks_for_a_login_after_it_was_ended_elsewhere(tab, log_in_again):  # noqa: F811
    _log_in(tab, "admin")
    expect(tab.locator("#user-name-display")).to_have_text("admin")
    tab.wait_for_load_state("networkidle")  # or a request that is still on its way would open the dialog
    expect(tab.locator("#loginModal")).to_be_hidden()
    checked(_change_password(log_in_again()))
    tab.locator("[data-bs-target='#tokensModal']").click()
    expect(tab.locator("#loginModal")).to_be_visible()


@pytest.mark.parametrize("auth_mode", ["BASIC", "NONE"])
def test_the_menu_offers_it_only_if_people_log_in(tab, admin, monkeypatch, auth_mode):  # noqa: F811
    monkeypatch.setattr(get_settings(), "AUTH_MODE", auth_mode)
    tab.context.add_cookies([{"name": LOGIN_COOKIE, "value": admin.cookies[LOGIN_COOKIE], "url": str(admin.base_url)}])
    tab.goto("/")
    expect(tab.locator("#user-name-display")).to_have_text("admin")
    expect(tab.locator("#btn-logout-everywhere")).to_be_visible(visible=auth_mode == "BASIC")
