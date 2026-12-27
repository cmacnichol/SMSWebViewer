"""Application configuration using Pydantic Settings."""

import re

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SecretsSettingsSource, SettingsConfigDict

AUTH_MODES = ("BASIC", "OIDC", "NONE")
DEFAULT_TRUSTED_HOSTS = "localhost,127.0.0.1,[::1]"
QUOTES_AND_SPACES = "\"' \t\r\n"  # `docker run --env-file` keeps the quotes around a value in the file
MIN_PASSWORD_LENGTH = 8
MIN_SECRET_KEY_LENGTH = 32

# Every SECRET_KEY this public repo has ever contained. Add any new example here.
PUBLISHED_SECRET_KEYS = (
    "change-me-in-production",
    "change-me-in-production-long-random-string",
    "your_super_secret_key",
    "a-made-up-key-that-only-the-tests-use",
)


class SecretFiles(SecretsSettingsSource):
    """Reads Docker secrets: files named after a setting, in small or capital letters.

    A secret that is there but can't be read stops the app. Carrying on with a default could mean,
    for example, using a new empty database without anyone noticing.
    """

    def get_field_value(self, field, field_name):
        try:
            for folder in self.secrets_paths:
                path = self.find_case_path(folder, field_name, case_sensitive=False)
                if path:
                    return path.read_text(encoding="utf-8").strip(), field_name, False
            return None, field_name, False
        except OSError as error:
            problem = str(error)
        except UnicodeError:
            problem = f"{path} is not a text file"
        raise SystemExit(
            f"The app did not start, because the secret for {field_name} can't be read: {problem}\n"
            "Check that it is a text file, and that the user the app runs as (appuser in the container) may read it."
        )


class Settings(BaseSettings):
    """Central configuration loaded from Docker secrets, environment variables and .env file."""

    DATABASE_URL: str = "sqlite+aiosqlite:////data/smsviewer.db"

    # Google OAuth2 Credentials
    GCP_CLIENT_ID: str = ""
    GCP_CLIENT_SECRET: str = ""
    OAUTH_REDIRECT_URI: str = "http://localhost:8000/api/auth/callback"

    # Default country code for phone normalization (E.164)
    DEFAULT_COUNTRY_CODE: str = "US"

    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000

    LOG_LEVEL: str = "INFO"  # see logs.py

    # Largest backup that can be uploaded, in GB (1 GB = 1024 MB)
    MAX_UPLOAD_GB: float = Field(default=4, gt=0, allow_inf_nan=False)

    # Authentication
    AUTH_MODE: str = "BASIC"  # one of AUTH_MODES
    SECRET_KEY: str = ""  # signs logins and encrypts Google logins, see secret_key_problem()
    ADMIN_PASSWORD: str = ""  # the first admin's first password, see give_admin_a_password()
    TRUSTED_HOSTS: str = DEFAULT_TRUSTED_HOSTS  # only used without login, see no_login.py
    TRUSTED_PROXIES: str = ""  # see proxies.py

    # OIDC Configuration
    OIDC_CLIENT_ID: str = ""
    OIDC_CLIENT_SECRET: str = ""
    OIDC_ISSUER_URL: str = ""

    # Whether notifications may go to private and local network addresses. Off by default, because
    # any user could otherwise make the app send requests to other devices on the owner's network.
    ALLOW_PRIVATE_NOTIFICATION_ADDRESSES: bool = False

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        secrets_dir="/run/secrets",
        # Existing .env files may hold settings that have since been removed
        # (such as SYNC_SCHEDULE). Without this, they stop the app from starting.
        extra="ignore",
    )

    # Compose files pass on an empty value for a setting that nobody chose

    @field_validator("AUTH_MODE")
    @classmethod
    def _tidy_auth_mode(cls, value: str) -> str:
        return value.strip(QUOTES_AND_SPACES).upper() or "BASIC"

    @field_validator("ADMIN_PASSWORD")
    @classmethod
    def _remove_quotes_around_password(cls, value: str) -> str:
        return re.sub(r"""^(["'])(.*)\1$""", r"\2", value)

    @field_validator("TRUSTED_HOSTS")
    @classmethod
    def _tidy_trusted_hosts(cls, value: str) -> str:
        return value.strip(QUOTES_AND_SPACES) or DEFAULT_TRUSTED_HOSTS

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        # Secrets come before the environment, because Compose files often set every variable, if only
        # to a default, which would hide a secret
        secret_files = SecretFiles(settings_cls, secrets_dir=file_secret_settings.secrets_dir)
        return init_settings, secret_files, env_settings, dotenv_settings


def check_login_settings(settings: Settings) -> None:
    """Stop the app if it can't tell how people log in, or if the first password would be too short."""
    if settings.AUTH_MODE not in AUTH_MODES:
        raise SystemExit(
            f"The app did not start, because AUTH_MODE is {settings.AUTH_MODE}. It must be BASIC (log in with a "
            "password), OIDC (log in with an OpenID Connect service) or NONE (no login)."
        )
    if settings.AUTH_MODE == "BASIC" and 0 < len(settings.ADMIN_PASSWORD) < MIN_PASSWORD_LENGTH:
        raise SystemExit(
            f"The app did not start, because ADMIN_PASSWORD is shorter than {MIN_PASSWORD_LENGTH} characters. "
            "Choose a longer one, or leave it out to get a random password in the log."
        )


def secret_key_problem(settings: Settings) -> str | None:
    """Say why SECRET_KEY could be known to, or guessed by, someone else. The text continues "SECRET_KEY ..."."""
    key = settings.SECRET_KEY.strip(QUOTES_AND_SPACES)
    if not key:
        return "is not set"
    if key in PUBLISHED_SECRET_KEYS:
        return "is an example that was published with this project"
    if len(key) < MIN_SECRET_KEY_LENGTH:
        return f"is shorter than {MIN_SECRET_KEY_LENGTH} characters"
    return None


def require_private_signing_key(settings: Settings) -> None:
    """Stop the app if login is on and SECRET_KEY can't be used."""
    problem = secret_key_problem(settings)
    if settings.AUTH_MODE == "NONE" or not problem:
        return

    raise SystemExit(f"""
The app did not start, because login is on (AUTH_MODE={settings.AUTH_MODE}) and SECRET_KEY {problem}.
Anyone who knows or guesses this key can log in as any user, so it must be private to your install.

1. Create a key with one of these commands:
     openssl rand -hex 32
     docker run --rm python:3.11-slim python -c "import secrets; print(secrets.token_hex(32))"
2. Give it to the web app and the worker as the SECRET_KEY environment variable (with Docker Compose,
   usually a line in the .env file) or as a Docker secret named secret_key. If there are both, the
   secret is used.
3. Start the app again, and keep this key. Changing it later logs everyone out, and everyone has to
   reconnect Google Drive.

Login is on unless you turn it off. If only you use the app, on the computer it runs on, you can do without:
set AUTH_MODE=NONE and publish the port as 127.0.0.1:8000:8000, so that no other computer can reach it.
""")


_settings: Settings | None = None


def get_settings() -> Settings:
    """Return the cached singleton Settings instance."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
