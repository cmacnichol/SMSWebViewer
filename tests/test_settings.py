"""What the app checks before it starts: how people log in, the key that signs logins, and its Docker secrets."""

import os
import re
import secrets
import subprocess
import sys

import pytest
import yaml

from app.core.config import (
    AUTH_MODES,
    PUBLISHED_SECRET_KEYS,
    Settings,
    check_login_settings,
    require_private_signing_key,
)
from tests.conftest import REPO

GOOD_KEY = secrets.token_hex(16)  # 32 characters, the shortest that is accepted
CREATE_A_KEY = "openssl rand -hex 32"
NO_LOGIN = "AUTH_MODE=NONE and publish the port as 127.0.0.1:8000:8000"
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


@pytest.mark.parametrize(
    ("given", "mode"),
    [
        *((mode, mode) for mode in AUTH_MODES),
        ("basic", "BASIC"),
        ("None", "NONE"),
        ('"OIDC"', "OIDC"),  # `docker run --env-file` keeps the quotes
        ("", "BASIC"),
        (' "" ', "BASIC"),
    ],
)
def test_login_modes(monkeypatch, given, mode):
    monkeypatch.setenv("AUTH_MODE", given)
    settings = _settings()
    assert settings.AUTH_MODE == mode
    check_login_settings(settings)


def test_login_is_on_unless_someone_turns_it_off(monkeypatch):
    monkeypatch.delenv("AUTH_MODE")
    assert _settings().AUTH_MODE == "BASIC"


@pytest.mark.parametrize("given", ["off", "false", "0", "BASIC,OIDC", "NONE # only me"])
def test_an_unknown_login_mode_stops_the_app(given):
    with pytest.raises(SystemExit, match="AUTH_MODE is .* It must be BASIC .*, OIDC .* or NONE"):
        check_login_settings(_settings(AUTH_MODE=given))


@pytest.mark.parametrize("password", ["admin", "seven77"])
def test_the_first_password_must_be_long_enough(password):
    with pytest.raises(SystemExit) as stopped:
        check_login_settings(_settings(AUTH_MODE="BASIC", ADMIN_PASSWORD=password))
    assert "ADMIN_PASSWORD is shorter than 8 characters" in str(stopped.value)
    assert password not in str(stopped.value)

    check_login_settings(_settings(AUTH_MODE="NONE", ADMIN_PASSWORD=password))  # it isn't used


@pytest.mark.parametrize("password", ["", "eight888"])
def test_a_first_password_is_optional(password):
    check_login_settings(_settings(AUTH_MODE="BASIC", ADMIN_PASSWORD=password))


@pytest.mark.parametrize("auth_mode", ["BASIC", "oidc"])
@pytest.mark.parametrize("key", REFUSED_KEYS.values(), ids=REFUSED_KEYS.keys())
def test_login_needs_a_private_key(auth_mode, key):
    with pytest.raises(SystemExit) as stopped:
        require_private_signing_key(_settings(AUTH_MODE=auth_mode, SECRET_KEY=key))

    message = str(stopped.value)
    assert "SECRET_KEY" in message
    assert CREATE_A_KEY in message
    assert NO_LOGIN in message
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


def test_an_install_that_never_chose_a_login_mode_is_told_what_to_do(tmp_path):
    result = _run("import app.main", tmp_path)
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    for text in ("login is on (AUTH_MODE=BASIC)", "SECRET_KEY is not set", CREATE_A_KEY, NO_LOGIN):
        assert text in result.stderr


@pytest.mark.parametrize(
    ("settings", "problem"),
    [({"AUTH_MODE": "off"}, "AUTH_MODE is OFF"), ({"ADMIN_PASSWORD": "short"}, "ADMIN_PASSWORD is shorter")],
)
def test_the_web_app_stops_if_login_is_set_up_wrongly(tmp_path, settings, problem):
    result = _run("import app.main", tmp_path, SECRET_KEY=GOOD_KEY, **settings)
    assert result.returncode == 1
    assert f"The app did not start, because {problem}" in result.stderr
    assert "Traceback" not in result.stderr


def test_the_web_app_starts_without_a_key_when_login_is_off(tmp_path):
    result = _run("import app.main", tmp_path, AUTH_MODE="NONE")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("auth_mode", ["BASIC", "", "off"])
def test_the_worker_needs_no_login_settings(tmp_path, auth_mode):
    """It signs nothing, and neither do the migrations it runs in another process."""
    result = _run(PREPARE_DATABASE, tmp_path, AUTH_MODE=auth_mode)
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


@pytest.mark.parametrize(
    ("given", "password"),
    [('"made-up-password"', "made-up-password"), ("'made up'", "made up"), ('made-up "word"', 'made-up "word"')],
)
def test_quotes_around_the_first_password_are_not_part_of_it(monkeypatch, given, password):
    monkeypatch.setenv("ADMIN_PASSWORD", given)  # `docker run --env-file` keeps them
    assert _settings().ADMIN_PASSWORD == password


def test_the_first_password_can_be_a_secret(tmp_path):
    (tmp_path / "admin_password").write_text("made-up-password\n", encoding="utf-8")
    assert _settings(_secrets_dir=tmp_path).ADMIN_PASSWORD == "made-up-password"


def _environments(services):
    """The environment of each service in a Compose file, except the database's."""
    environments = {name: service["environment"] for name, service in services.items() if name != "db"}
    return {
        name: dict(entry.split("=", 1) for entry in values) if isinstance(values, list) else values
        for name, values in environments.items()
    }


def _documented_setups():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    texts = {name: (REPO / name).read_text(encoding="utf-8") for name in ("docker-compose.yml", "docker-stack.yml")}
    texts["README.md"] = re.search(r"```yaml\n(services:.*?)```", readme, re.DOTALL)[1]
    return {name: _environments(yaml.safe_load(text)["services"]) for name, text in texts.items()}


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-stack.yml", "README.md"])
def test_every_documented_setup_has_login_on(name):
    environments = _documented_setups()[name]
    worker = environments.pop("worker")
    (web_app,) = environments.values()

    assert web_app["AUTH_MODE"] == "${AUTH_MODE:-BASIC}"
    assert web_app["ADMIN_PASSWORD"] == "${ADMIN_PASSWORD:-}"
    assert web_app["TRUSTED_HOSTS"] == "${TRUSTED_HOSTS:-}"
    assert web_app["TRUSTED_PROXIES"] == "${TRUSTED_PROXIES:-}"
    # Only the web app needs these
    assert worker.keys().isdisjoint({"AUTH_MODE", "ADMIN_PASSWORD", "TRUSTED_HOSTS", "TRUSTED_PROXIES"})
    # Both need the key. In a Swarm, it is a Docker secret, see test_every_secret_in_the_swarm_example_is_read
    key = None if name == "docker-stack.yml" else "${SECRET_KEY:-}"
    assert web_app.get("SECRET_KEY") == worker.get("SECRET_KEY") == key


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-stack.yml"])
def test_the_address_that_google_sends_people_back_to_can_be_changed(name):
    environments = _documented_setups()[name]
    environments.pop("worker")
    (web_app,) = environments.values()
    default = Settings.model_fields["OAUTH_REDIRECT_URI"].default
    assert web_app["OAUTH_REDIRECT_URI"] == f"${{OAUTH_REDIRECT_URI:-{default}}}"


def test_the_example_env_file_has_login_on(monkeypatch):
    for name in ("AUTH_MODE", "ADMIN_PASSWORD"):
        monkeypatch.delenv(name)
    settings = Settings(_env_file=REPO / ".env.example")
    assert (settings.AUTH_MODE, settings.ADMIN_PASSWORD) == ("BASIC", "")


def test_the_example_without_login_can_only_be_reached_from_the_same_computer():
    """Also the way to turn login off that the message of an app that doesn't start explains."""
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    examples = [block for block in re.findall(r"```\w*\n(.*?)```", readme, re.DOTALL) if "AUTH_MODE=NONE" in block]
    assert examples
    for example in examples:
        assert re.findall(r"-p (\S+)", example) in ([], ["127.0.0.1:8000:8000"])
    assert any("-p " in example for example in examples)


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
