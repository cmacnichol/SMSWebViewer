"""What the app checks before it starts: the key that signs logins, and its Docker secrets."""

import os
import secrets
import subprocess
import sys

import pytest
import yaml

from app.core.config import PUBLISHED_SECRET_KEYS, Settings, require_private_signing_key
from tests.conftest import REPO

GOOD_KEY = secrets.token_hex(16)  # 32 characters, the shortest that is accepted
CREATE_A_KEY = "openssl rand -hex 32"
PREPARE_DATABASE = "import asyncio, app.worker; asyncio.run(app.worker.init_db())"

REFUSED_KEYS = {
    "missing": "",
    "blank": " \n",
    "too short": GOOD_KEY[:-1],
    "short, padded with spaces": GOOD_KEY[:-1] + "   ",
    **{f"published: {key}": key for key in PUBLISHED_SECRET_KEYS},
    # `docker run --env-file` keeps the quotes that .env.example has around each value
    "published, in quotes": '"change-me-in-production-long-random-string"',
}


def _settings(**values):
    return Settings(_env_file=None, **values)


@pytest.mark.parametrize("auth_mode", ["BASIC", "oidc"])
@pytest.mark.parametrize("key", REFUSED_KEYS.values(), ids=REFUSED_KEYS.keys())
def test_login_needs_a_private_key(auth_mode, key):
    with pytest.raises(SystemExit) as stopped:
        require_private_signing_key(_settings(AUTH_MODE=auth_mode, SECRET_KEY=key))

    message = str(stopped.value)
    assert "SECRET_KEY" in message
    assert CREATE_A_KEY in message
    assert not key.strip() or key.strip() not in message


@pytest.mark.parametrize("auth_mode", ["BASIC", "OIDC"])
def test_login_accepts_a_private_key(auth_mode):
    require_private_signing_key(_settings(AUTH_MODE=auth_mode, SECRET_KEY=GOOD_KEY))


@pytest.mark.parametrize("auth_mode", ["NONE", "none"])
def test_no_key_is_needed_when_login_is_off(auth_mode):
    require_private_signing_key(_settings(AUTH_MODE=auth_mode, SECRET_KEY=""))


def test_the_example_env_file_has_no_usable_key(monkeypatch):
    monkeypatch.delenv("SECRET_KEY")
    with pytest.raises(SystemExit):
        require_private_signing_key(Settings(_env_file=REPO / ".env.example", AUTH_MODE="BASIC"))


def test_the_readme_says_how_to_create_a_key():
    assert CREATE_A_KEY in (REPO / "README.md").read_text(encoding="utf-8")


def _run(code, folder, **settings):
    """Run code in a new process, as the container does, with only the given settings."""
    environment = {name: value for name, value in os.environ.items() if name not in Settings.model_fields}
    environment.update(settings, PYTHONPATH=str(REPO), DATABASE_URL=f"sqlite+aiosqlite:///{folder.as_posix()}/app.db")
    return subprocess.run(
        [sys.executable, "-c", code], env=environment, cwd=folder, capture_output=True, text=True, timeout=60
    )


def test_the_web_app_stops_without_a_private_key(tmp_path):
    key = "change-me-in-production"
    result = _run("import app.main", tmp_path, AUTH_MODE="BASIC", SECRET_KEY=key)

    assert result.returncode == 1
    assert CREATE_A_KEY in result.stderr
    assert "Traceback" not in result.stderr
    assert key not in result.stdout + result.stderr


def test_the_web_app_starts_without_a_key_when_login_is_off(tmp_path):
    result = _run("import app.main", tmp_path)
    assert result.returncode == 0, result.stderr


def test_the_worker_needs_no_key(tmp_path):
    """It signs nothing, and neither do the migrations it runs in another process."""
    result = _run(PREPARE_DATABASE, tmp_path, AUTH_MODE="BASIC")
    assert result.returncode == 0, result.stderr


def test_the_database_address_may_contain_a_percent_sign(tmp_path):
    """Passwords often need one, because special characters are written like %23 in an address."""
    folder = tmp_path / "made%23up"
    folder.mkdir()
    result = _run(PREPARE_DATABASE, folder)
    assert result.returncode == 0, result.stderr
    assert (folder / "app.db").exists()


def test_every_secret_in_the_swarm_example_is_read(tmp_path):
    stack = yaml.safe_load((REPO / "docker-stack.yml").read_text(encoding="utf-8"))
    names = set(stack["secrets"])
    assert {"database_url", "secret_key"} <= names
    for service in ("web", "worker"):
        assert set(stack["services"][service]["secrets"]) == names

    for name in names:
        (tmp_path / name).write_text(f"made-up {name}\n", encoding="utf-8")  # `echo` adds the line break

    settings = _settings(_secrets_dir=tmp_path).model_dump()
    assert {name: settings.get(name.upper()) for name in names} == {name: f"made-up {name}" for name in names}


def test_a_secret_wins_over_an_environment_variable(tmp_path, monkeypatch):
    """Compose files often set every variable, if only to a default. A secret is always there on purpose."""
    monkeypatch.setenv("SECRET_KEY", "from the environment")
    (tmp_path / "secret_key").write_text("from the secret", encoding="utf-8")
    assert _settings(_secrets_dir=tmp_path).SECRET_KEY == "from the secret"


@pytest.mark.parametrize("name", ["database_url", "secret_key", "SECRET_KEY"])
@pytest.mark.parametrize(
    "create",
    [
        lambda path: path.mkdir(),  # what Docker creates when the file it should mount doesn't exist
        lambda path: path.write_bytes(b"\xff\xfe\x00not text"),
    ],
    ids=["a folder", "not text"],
)
def test_an_unreadable_secret_stops_the_app(tmp_path, name, create):
    create(tmp_path / name)
    with pytest.raises(SystemExit, match=f"{name.upper()}.*can't be read"):
        _settings(_secrets_dir=tmp_path)


def test_settings_that_were_removed_are_ignored(tmp_path):
    old_env_file = tmp_path / "old.env"
    old_env_file.write_text('SYNC_SCHEDULE="0 2 * * *"\nDEFAULT_COUNTRY_CODE="GB"\n', encoding="utf-8")
    assert Settings(_env_file=old_env_file).DEFAULT_COUNTRY_CODE == "GB"
