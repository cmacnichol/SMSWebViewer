"""Saved Google logins are encrypted with SECRET_KEY: what happens without one, and with another one.

test_drive_upgrade.py starts the web app and the worker on a database from an earlier version, also with different
keys. test_connecting_drive.py checks that nothing readable is saved.
"""

import secrets

import pytest
from sqlalchemy import select

from app.api import auth
from app.core import db_migration, encryption
from app.core.config import PUBLISHED_SECRET_KEYS, get_settings
from app.core.database import async_session_maker, engine
from app.core.db_migration import encrypt_google_logins
from app.models import AppConfig
from app.services import gdrive
from tests.support import checked, connect_drive, get_json
from tests.test_drive_connection import (  # noqa: F401, alerts and user are fixtures
    LOGIN_EXPIRED,
    _change_saved,
    _connected,
    _finished,
    _status,
    _sync,
    _user_id,
    alerts,
    user,
)

KEY, OTHER_KEY = secrets.token_hex(32), secrets.token_hex(32)
BAD_KEYS = {"missing": "", "too short": "made-up-key", "published": PUBLISHED_SECRET_KEYS[0]}
NOT_SET = gdrive.NO_KEY.format("is not set")


@pytest.fixture
def set_key(monkeypatch):
    """Call it to give the app another SECRET_KEY for everything except logins, which it would end."""

    def replace_settings(key):
        settings = get_settings().model_copy(update={"SECRET_KEY": key})
        for module in (auth, db_migration, encryption):
            monkeypatch.setattr(module, "get_settings", lambda: settings)

    return replace_settings


async def _saved(user_id):
    async with async_session_maker() as session:
        columns = AppConfig.gdrive_refresh_token, AppConfig.gdrive_access_token
        return tuple((await session.execute(select(*columns).where(AppConfig.user_id == user_id))).one())


async def _as_saved_by_1_3_4(user_id):
    """Put the login back as that version saved it."""
    refresh_token, access_token = map(encryption.decrypt, await _saved(user_id))
    login = {"gdrive_refresh_token": refresh_token, "gdrive_access_token": access_token}
    await _change_saved(user_id, **login, gdrive_connection_id=None)
    return refresh_token, access_token


# ---- The key


def test_the_same_text_is_encrypted_differently_each_time(set_key):
    set_key(KEY)
    first, second = encryption.encrypt("made-up-login"), encryption.encrypt("made-up-login")
    assert first != second and "made-up" not in first
    assert encryption.decrypt(first) == encryption.decrypt(second) == "made-up-login"

    # `docker run --env-file` keeps the quotes, and Docker Compose removes them
    set_key(f'"{KEY}"')
    assert encryption.decrypt(first) == "made-up-login"

    set_key(OTHER_KEY)
    with pytest.raises(encryption.OtherSecretKey):
        encryption.decrypt(first)
    set_key(KEY)
    with pytest.raises(encryption.OtherSecretKey):
        encryption.decrypt(first[:-9] + ("A" if first[-9] != "A" else "B") + first[-8:])


@pytest.mark.parametrize("key", BAD_KEYS.values(), ids=BAD_KEYS.keys())
def test_a_key_that_others_could_know_is_not_used(set_key, key):
    set_key(key)
    for use in (encryption.encrypt, encryption.decrypt):
        with pytest.raises(encryption.NoSecretKey):
            use("made-up-login")


# ---- Without login, where the app also starts without a key


@pytest.mark.parametrize("key", BAD_KEYS.values(), ids=BAD_KEYS.keys())
def test_connecting_needs_a_key(anonymous, google, monkeypatch, set_key, key):
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")
    set_key(key)
    answer = anonymous.get("/api/auth/login")
    assert answer.status_code == 400
    for part in ("SECRET_KEY", "openssl rand -hex 32", "both the web app and the worker"):
        assert part in answer.json()["detail"]
    assert not key or key not in answer.text
    assert get_json(anonymous, "/api/auth/status")["problem"] is None
    # Nothing else needs it
    checked(anonymous.get("/api/contacts"))

    set_key(KEY)
    connect_drive(anonymous)
    assert _connected(anonymous)


# ---- A key that is missing or has changed


@pytest.mark.parametrize(("key", "problem"), [("", NOT_SET), (OTHER_KEY, gdrive.OTHER_KEY)], ids=["none", "another"])
def test_a_connection_waits_for_its_key(live_app, user, google, alerts, set_key, key, problem):  # noqa: F811
    set_key(KEY)
    connect_drive(user)
    before = live_app.run(_saved(_user_id(user)))
    google.requests.clear()

    set_key(key)
    status = get_json(user, "/api/auth/status")
    assert (status["connected"], status["problem"]) == (False, problem)
    assert user.get("/api/gdrive/folders").json()["detail"] == problem
    assert [_sync(live_app, user), _sync(live_app, user)] == [("error", f"{problem} An alert was sent.")] * 2
    ((title, text),) = alerts
    assert (title, problem in text) == ("SMS Web Viewer Sync Failed", True)
    assert google.requests == []
    assert live_app.run(_saved(_user_id(user))) == before

    set_key(KEY)
    assert _connected(user) and get_json(user, "/api/auth/status")["problem"] is None
    assert _sync(live_app, user) == ("success", "")


def test_reconnecting_after_the_key_has_changed(live_app, user, google, set_key):  # noqa: F811
    set_key(OTHER_KEY)
    assert not _connected(user)
    connect_drive(user)
    assert _connected(user)
    assert _sync(live_app, user) == ("success", "")


def test_disconnecting_after_the_key_has_changed(live_app, user, google, set_key):  # noqa: F811
    set_key(OTHER_KEY)
    assert checked(user.post("/api/auth/disconnect")).json()["access_withdrawn"] is False
    assert live_app.run(_saved(_user_id(user))) == (None, None)
    assert google.requests == []
    assert get_json(user, "/api/auth/status")["problem"] is None


# ---- Logins saved by version 1.3.4


def test_an_old_login_is_encrypted_once(live_app, user, google):  # noqa: F811
    user_id = _user_id(user)
    old = live_app.run(_as_saved_by_1_3_4(user_id))
    live_app.run(encrypt_google_logins(engine))
    saved = live_app.run(_saved(user_id))
    assert all(text.startswith("encrypted:") for text in saved)
    assert tuple(map(encryption.decrypt, saved)) == old
    live_app.run(encrypt_google_logins(engine))
    assert live_app.run(_saved(user_id)) == saved
    assert _sync(live_app, user) == ("success", "")
    assert google.requests.count("token") == 0


@pytest.mark.parametrize("login", [None, ""])
def test_a_missing_login_stays_missing(live_app, user, login):  # noqa: F811
    live_app.run(_change_saved(_user_id(user), gdrive_refresh_token=login, gdrive_access_token=login))
    live_app.run(encrypt_google_logins(engine))
    assert live_app.run(_saved(_user_id(user))) == (login, login)
    assert not _connected(user)


def test_an_old_login_is_not_used_without_a_key(live_app, user, google, set_key):  # noqa: F811
    old = live_app.run(_as_saved_by_1_3_4(_user_id(user)))
    set_key("")
    live_app.run(encrypt_google_logins(engine))
    assert get_json(user, "/api/auth/status")["problem"] == NOT_SET
    assert _sync(live_app, user) == ("error", f"{NOT_SET} An alert was sent.")
    assert google.requests == []
    assert live_app.run(_saved(_user_id(user))) == old


def test_a_worker_that_starts_before_the_web_app(live_app, user, google):  # noqa: F811
    """It uses the old login as it is, and renews the access. The new one is encrypted."""
    live_app.run(_as_saved_by_1_3_4(_user_id(user)))
    google.access_tokens.clear()
    assert _sync(live_app, user) == ("success", "")
    refresh_token, access_token = live_app.run(_saved(_user_id(user)))
    assert refresh_token in google.logins
    assert encryption.decrypt(access_token) in google.access_tokens and access_token.startswith("encrypted:")


def test_access_that_was_saved_with_another_key_is_renewed(live_app, user, google, set_key):  # noqa: F811
    set_key(OTHER_KEY)
    access_token = encryption.encrypt("made-up-access")
    set_key(get_settings().SECRET_KEY)
    live_app.run(_change_saved(_user_id(user), gdrive_access_token=access_token))
    assert _connected(user)
    assert _sync(live_app, user) == ("success", "")
    assert google.requests.count("token") == 1


# ---- The web app starts for the first time after the upgrade while the worker is already syncing


@pytest.fixture
def user_since_1_3_4(live_app, user):  # noqa: F811
    live_app.run(_as_saved_by_1_3_4(_user_id(user)))
    return user


def test_a_sync_goes_on_while_its_login_is_encrypted(live_app, user_since_1_3_4, google):
    answer_now = google.hold()
    google.access_tokens.clear()
    checked(user_since_1_3_4.post("/api/sync"))
    google.wait_for_requests(1)
    live_app.run(encrypt_google_logins(engine))
    answer_now.set()
    live_app.run(_finished())
    assert _status(user_since_1_3_4) == ("success", "")
    # The renewed access was saved, so the next sync doesn't have to renew it again
    google.requests.clear()
    assert _sync(live_app, user_since_1_3_4) == ("success", "")
    assert "token" not in google.requests


@pytest.mark.parametrize("expired", [True, False])
def test_a_sync_that_fails_while_its_login_is_encrypted(live_app, user_since_1_3_4, google, alerts, expired):  # noqa: F811
    answer_now = google.hold()
    if expired:
        google.logins.clear()
        google.access_tokens.clear()
    else:
        google.drive_error = 500, {"error": {"code": 500, "message": "Internal Error"}}
    checked(user_since_1_3_4.post("/api/sync"))
    google.wait_for_requests(1)
    live_app.run(encrypt_google_logins(engine))
    answer_now.set()
    live_app.run(_finished())
    status, error = _status(user_since_1_3_4)
    assert status == "error"
    assert _connected(user_since_1_3_4) is not expired
    if expired:
        assert (error, alerts) == (gdrive.LOGIN_EXPIRED, [LOGIN_EXPIRED])
    else:
        assert error.startswith("Google Drive answered with error 500") and len(alerts) == 1
