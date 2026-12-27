"""Logging in, and what only an admin may do."""

import pytest

from app.core.config import get_settings
from tests.conftest import REGULAR_PASSWORD, REGULAR_USERNAME
from tests.support import get_json, log_in

ME = "/api/user/me"


def test_the_app_starts_and_serves_its_page(anonymous):
    assert get_json(anonymous, "/health") == {"status": "ok"}
    page = anonymous.get("/", follow_redirects=True)
    assert page.status_code == 200
    assert "SMS Web Viewer" in page.text


def test_logging_in_and_out(anonymous):
    assert anonymous.get(ME).status_code == 401

    assert log_in(anonymous, "admin", "admin").status_code == 200
    me = get_json(anonymous, ME)
    assert (me["username"], me["role"]) == ("admin", "admin")

    assert anonymous.post("/api/user/logout").status_code == 200
    assert anonymous.get(ME).status_code == 401


@pytest.mark.parametrize(
    ("username", "password"), [("admin", "wrong"), ("nobody", "admin")], ids=["wrong password", "unknown user"]
)
def test_a_failed_login_gives_no_access(anonymous, username, password):
    assert log_in(anonymous, username, password).is_client_error
    assert anonymous.get(ME).status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/api/contacts",
        "/api/conversations/+14155550101",
        "/api/calls/+14155550102",
        "/api/search/global?q=lunch",
        "/api/stats",
        "/api/mms/1/media/1",
        "/api/export/csv/+14155550101",
        "/api/export/json/+14155550101",
        "/api/export/media/+14155550101",
        "/api/sync/status",
        "/api/user/all",
        "/api/user/tokens",
    ],
)
def test_nothing_can_be_read_without_logging_in(anonymous, admin_backup, path):
    assert anonymous.get(path).status_code == 401


def test_no_login_is_needed_when_it_is_turned_off(anonymous, admin_backup, monkeypatch):
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")
    assert get_json(anonymous, "/api/contacts")


def _account_id(admin, username):
    return next(user["id"] for user in get_json(admin, "/api/user/all") if user["username"] == username)


def test_an_admin_can_manage_accounts(admin, regular_user):
    assert {user["username"] for user in get_json(admin, "/api/user/all")} == {"admin", REGULAR_USERNAME}

    assert admin.delete(f"/api/user/{_account_id(admin, REGULAR_USERNAME)}").status_code == 200
    assert {user["username"] for user in get_json(admin, "/api/user/all")} == {"admin"}
    assert regular_user.get(ME).status_code == 401


def test_accounts_are_sorted_by_name(admin):
    for username in ("Zoe", "ben", "Ada"):
        account = {"username": username, "password": "made-up-password"}
        assert admin.post("/api/user/create", json=account).status_code == 200
    assert [user["username"] for user in get_json(admin, "/api/user/all")] == ["Ada", "admin", "ben", "Zoe"]


def test_a_regular_user_is_refused_admin_actions(admin, regular_user):
    accounts = get_json(admin, "/api/user/all")
    new_account = {"username": "sneaky", "password": "made-up-password", "role": "admin"}

    refused = {
        "list accounts": regular_user.get("/api/user/all"),
        "create an account": regular_user.post("/api/user/create", json=new_account),
        "delete an account": regular_user.delete(f"/api/user/{_account_id(admin, 'admin')}"),
        "create a token for everyone's data": regular_user.post("/api/user/tokens", json={"is_global": True}),
    }

    assert {action: response.status_code for action, response in refused.items()} == dict.fromkeys(refused, 403)
    assert get_json(admin, "/api/user/all") == accounts
    assert get_json(regular_user, "/api/user/tokens") == []


def test_a_regular_user_cannot_revoke_someone_elses_token(admin, regular_user):
    assert admin.post("/api/user/tokens", json={"description": "admin's own"}).status_code == 200
    (token,) = get_json(admin, "/api/user/tokens")

    assert regular_user.delete(f"/api/user/tokens/{token['id']}").status_code == 403
    assert get_json(admin, "/api/user/tokens") == [token]


def test_a_user_can_change_their_own_password(regular_user, anonymous):
    change = {"current_password": REGULAR_PASSWORD, "new_password": "another-made-up-password"}
    assert regular_user.put("/api/user/password", json=change).status_code == 200

    assert log_in(anonymous, REGULAR_USERNAME, REGULAR_PASSWORD).is_client_error
    assert log_in(anonymous, REGULAR_USERNAME, "another-made-up-password").status_code == 200
