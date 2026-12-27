"""What an API token may be used for, how long it lasts, and how the page creates and lists tokens."""

import re
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.routing import iter_route_contexts
from playwright.sync_api import expect
from starlette.routing import Mount

from app.core.config import get_settings
from app.main import app
from tests.conftest import REGULAR_PASSWORD
from tests.support import ADA, BACKUPS, DANA, checked, get_json, log_in
from tests.test_api_tokens import bearer, change_token, create_token, from_now

# Adding a route here lets an AI assistant, or anyone else who is given a token, use it.
# Only add routes that read messages.
OPEN_TO_TOKENS = {
    "GET /api/contacts",
    "GET /api/conversations/{normalized_address:path}",
    "GET /api/search/global",
    "GET /api/calls/{normalized_address:path}",
    "GET /api/stats",
    "GET /api/mms/{mms_id}/media/{part_id}",
    "GET /api/export/csv/{normalized_address:path}",
    "GET /api/export/json/{normalized_address:path}",
    "GET /api/export/media/{normalized_address:path}",
    "GET /api/sync/status",
    "POST /api/sync",
    "GET /mcp/sse",
    "POST /mcp/messages",
}
OPEN_TO_EVERYONE = {
    "GET /",
    "GET /health",
    "GET /static",
    "POST /api/user/login",
    "POST /api/user/logout",
    "GET /api/user/oidc/login",
    "GET /api/user/oidc/callback",
    "GET /api/auth/callback",  # only sends the browser to the page, see test_connecting_drive.py
}
# These don't say which method they take. A new one has to be added here
MOUNTS = {"/static": "GET", "/mcp/sse": "GET", "/mcp/messages": "POST"}


def _all_routes():
    """Return each route's name, and the method and path to request it with."""
    for route in iter_route_contexts(app.routes):
        is_mount = isinstance(route.original_route, Mount)
        for method in [MOUNTS[route.path]] if is_mount else route.methods - {"HEAD"}:
            yield f"{method} {route.path}", method, re.sub("{.+?}", "1", route.path) + "/" * is_mount


def _status(client, method, path, headers={}):
    # A connection that is accepted by /mcp/sse never ends, so don't wait for the whole answer
    with client.stream(method, path, headers=headers) as response:
        return response.status_code


def _wait_for_sync(client):
    deadline = time.monotonic() + 10
    while (sync := get_json(client, "/api/sync/status"))["status"] in ("never", "running"):
        assert time.monotonic() < deadline, f"The sync never finished: {sync}"
        time.sleep(0.05)
    return sync


def test_only_the_listed_routes_accept_a_token(admin, anonymous):
    open_to_everyone, open_to_tokens = set(), set()
    for route, method, path in _all_routes():
        # A new token each time, in case a route wrongly lets one revoke them all
        token = create_token(admin, is_global=True)
        if _status(anonymous, method, path) != 401:
            open_to_everyone.add(route)
        elif _status(anonymous, method, path, bearer(token)) != 403:
            open_to_tokens.add(route)
    _wait_for_sync(admin)

    assert open_to_everyone == OPEN_TO_EVERYONE
    assert open_to_tokens == OPEN_TO_TOKENS


def test_a_token_reads_what_its_owner_can_read(anonymous, regular_user, admin_backup, regular_user_backup):
    token = create_token(regular_user)
    message = get_json(regular_user, f"/api/conversations/{DANA}")[-1]
    paths = [
        "/api/contacts",
        f"/api/conversations/{DANA}",
        f"/api/conversations/{ADA}",
        f"/api/calls/{DANA}",
        "/api/search/global?q=party",
        "/api/stats",
        f"/api/mms/{message['id']}/media/{message['media_parts'][0]['id']}",
        f"/api/export/csv/{DANA}",
        f"/api/export/json/{DANA}",
        "/api/sync/status",
    ]
    for path in paths:
        answer = checked(anonymous.get(path, headers=bearer(token)))
        assert answer.content == checked(regular_user.get(path)).content != b"[]", path
    assert checked(anonymous.get(f"/api/export/media/{DANA}", headers=bearer(token))).content.startswith(b"PK")


def test_a_token_can_start_a_sync(anonymous, regular_user):
    headers = bearer(create_token(regular_user))
    assert get_json(regular_user, "/api/sync/status")["status"] == "never"
    assert checked(anonymous.post("/api/sync", headers=headers)).json()["status"] == "running"
    assert "Google Drive" in _wait_for_sync(regular_user)["error"]


def test_an_admins_token_cannot_manage_anything(admin, regular_user, anonymous):
    token = create_token(admin, is_global=True)
    robin = get_json(regular_user, "/api/user/me")["id"]
    settings = {"folder_id": "made-up-folder", "sync_schedule": "0 2 * * *"}
    checked(admin.post("/api/gdrive/settings", json=settings))
    (token_id,) = [listed["id"] for listed in get_json(admin, "/api/user/tokens")]
    seen = "/api/user/all", "/api/user/tokens", "/api/auth/status", "/api/stats"
    before = [get_json(admin, path) for path in seen]

    new_account = {"username": "sneaky", "password": "made-up-password", "role": "admin"}
    new_password = {"current_password": "admin", "new_password": "another-made-up-password"}
    backup = {"file": ("messages.xml", (BACKUPS / "messages.xml").read_bytes(), "text/xml")}
    requests = {
        "see its account": ("GET", "/api/user/me", {}),
        "list users": ("GET", "/api/user/all", {}),
        "create an admin": ("POST", "/api/user/create", {"json": new_account}),
        "delete a user": ("DELETE", f"/api/user/{robin}", {}),
        "change the password": ("PUT", "/api/user/password", {"json": new_password}),
        "list tokens": ("GET", "/api/user/tokens", {}),
        "create a token": ("POST", "/api/user/tokens", {"json": {"is_global": True}}),
        "revoke a token": ("DELETE", f"/api/user/tokens/{token_id}", {}),
        "revoke all tokens": ("DELETE", "/api/user/tokens/all", {}),
        "read settings": ("GET", "/api/auth/status", {}),
        "change settings": ("POST", "/api/gdrive/settings", {"json": {"folder_id": "another-folder"}}),
        "disconnect Google Drive": ("POST", "/api/auth/disconnect", {}),
        "upload a backup": ("POST", "/api/upload", {"files": backup, "data": {"file_type": "sms"}}),
    }
    for action, (method, path, content) in requests.items():
        answer = anonymous.request(method, path, headers=bearer(token), **content)
        assert answer.status_code == 403, action
        assert "can only read messages, calls and statistics, and start a sync" in answer.json()["detail"], action

    assert [get_json(admin, path) for path in seen] == before
    assert log_in(anonymous, "admin", "admin").status_code == 200


def test_a_login_does_not_help_a_token(admin, regular_user, regular_user_backup):
    """The page's login cookie is ignored when a request also has a token."""
    robins = bearer(create_token(regular_user))
    assert admin.get("/api/user/all", headers=bearer(create_token(admin))).status_code == 403
    assert admin.get("/api/user/all", headers=bearer("mcp_made_up")).status_code == 401
    assert admin.get("/api/stats", headers=bearer("mcp_made_up")).status_code == 401
    assert admin.get("/api/contacts", headers=robins).json() == get_json(regular_user, "/api/contacts") != []


def test_a_global_token_reads_only_its_owners_messages_in_the_web_api(admin, anonymous, regular_user_backup):
    token = create_token(admin, is_global=True)
    assert checked(anonymous.get("/api/contacts", headers=bearer(token))).json() == []


def test_tokens_are_not_checked_when_login_is_off(admin, anonymous, monkeypatch):
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")
    for path in "/api/user/all", "/api/stats":
        assert anonymous.get(path, headers=bearer("mcp_made_up")).status_code == 200


# ---- How long a token lasts


def _days_left(token):
    if token["expires_at"] is None:
        return None
    left = datetime.fromisoformat(token["expires_at"]) - datetime.now(timezone.utc)
    return round(left / timedelta(days=1), 2)


@pytest.mark.parametrize(
    ("options", "days"),
    [({}, 90), ({"expires_in_days": None}, None), ({"expires_in_days": 7}, 7)],
    ids=["not given", "never", "a week"],
)
def test_the_lifetime_of_a_new_token(regular_user, options, days):
    create_token(regular_user, **options)
    (token,) = get_json(regular_user, "/api/user/tokens")
    assert _days_left(token) == days
    assert token["expired"] is False
    assert datetime.fromisoformat(token["created_at"]) > from_now(minutes=-1)


def test_an_expired_token_is_listed_as_expired(live_app, regular_user):
    change_token(live_app, create_token(regular_user), expires_at=from_now(minutes=-1))
    (token,) = get_json(regular_user, "/api/user/tokens")
    assert token["expired"] is True


# ---- The page


def _open_tokens(page):
    page.goto("/static/index.html")
    # Bootstrap, which opens dialogs, is out of reach here. This is how it tells the page to fill one in
    page.locator("#tokensModal").dispatch_event("show.bs.modal")


@pytest.mark.parametrize(
    ("choice", "days"),
    [(None, 90), ("30 days", 30), ("90 days", 90), ("1 year", 365), ("Never expires", None)],
)
def test_creating_a_token_on_the_page(page, admin, live_app, choice, days):
    _open_tokens(page)
    if choice:
        page.get_by_label("Lifetime").select_option(choice)
    page.locator("#btn-generate-token").click()

    page.locator("#new-token-alert:not(.d-none)").wait_for()
    token = page.locator("#new-token-value").inner_text()
    (listed,) = get_json(admin, "/api/user/tokens")
    assert _days_left(listed) == days
    assert listed["is_global"] is False
    expect(page.locator("#tokens-list")).to_contain_text("Never expires" if days is None else "Expires: ")
    assert admin.get("/api/stats", headers=bearer(token)).status_code == 200


def test_the_next_token_starts_from_the_safe_choices(page, admin):
    _open_tokens(page)
    page.get_by_label("Lifetime").select_option("Never expires")
    page.locator("#global-token-check").check()
    page.locator("#token-description-input").fill("Made-up assistant")
    page.locator("#token-description-input").press("Enter")

    page.locator("#new-token-alert:not(.d-none)").wait_for()
    (token,) = get_json(admin, "/api/user/tokens")
    assert (token["description"], token["expires_at"], token["is_global"]) == ("Made-up assistant", None, True)
    expect(page.locator("#token-description-input")).to_have_value("")
    expect(page.get_by_label("Lifetime")).to_have_value("90")
    expect(page.locator("#global-token-check")).not_to_be_checked()


def test_the_dialog_keeps_the_focus_after_revoking_a_token(page, admin):
    create_token(admin)
    _open_tokens(page)
    page.on("dialog", lambda question: question.accept())
    page.locator("#tokens-list button").press("Enter")
    expect(page.locator("#tokens-list")).to_contain_text("No API tokens")
    expect(page.locator("#tokensModal")).to_be_focused()


def test_the_list_shows_when_tokens_expire(page, admin, live_app):
    # At these times, it is already the next day in Auckland
    def utc(*date):
        return datetime(*date, 20, tzinfo=timezone.utc)

    for description, expires_at in {"current": utc(2090, 3, 31), "old": utc(2024, 6, 30)}.items():
        token = create_token(admin, description=description)
        change_token(live_app, token, created_at=utc(2024, 1, 31), expires_at=expires_at)
    create_token(admin, description="lasting", expires_in_days=None, is_global=True)

    time_zone = {"timezoneId": "Pacific/Auckland"}
    page.context.new_cdp_session(page).send("Emulation.setTimezoneOverride", time_zone)
    _open_tokens(page)

    def row(description):
        revoke = page.get_by_role("button", name=f"Revoke {description}", include_hidden=True)
        return page.locator("#tokens-list li").filter(has=revoke)

    expect(row("current")).to_contain_text("Created: 2/1/2024, 9:00:00 AM")
    expect(row("current")).to_contain_text("Expires: 4/1/2090, 9:00:00 AM")
    expect(row("current").locator(".badge")).to_have_count(0)
    expect(row("old")).to_contain_text("Expired: 7/1/2024, 8:00:00 AM")
    expect(row("old").locator(".badge")).to_have_text("Expired")
    expect(row("lasting")).to_contain_text("Never expires")
    expect(row("lasting").locator(".badge")).to_have_text("Global")


def test_the_page_explains_global_tokens_to_admins(page):
    _open_tokens(page)
    expect(page.locator("#global-token-container")).not_to_have_class(re.compile("d-none"))
    choice = page.get_by_role("checkbox", name="Make Global Token", include_hidden=True)
    expect(choice).to_have_accessible_description(re.compile("messages and calls of every user"))


def test_regular_users_are_not_offered_global_tokens(page, regular_user, live_app):
    cookie = {"name": "access_token", "value": regular_user.cookies["access_token"], "url": live_app.url}
    page.context.add_cookies([cookie])
    page.goto("/static/index.html")
    expect(page.locator("#user-name-display")).to_have_text("robin")
    expect(page.locator("#global-token-container")).to_have_class(re.compile("d-none"))
