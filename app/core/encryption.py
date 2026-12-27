"""Encrypts what gives access to someone's Google Drive before it is saved in the database.

The key is derived from SECRET_KEY, so a copy of the database is of no use without that. The web app and the worker
both need the same SECRET_KEY, because either can start a sync.
"""

import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import QUOTES_AND_SPACES, get_settings, secret_key_problem

ENCRYPTED = "encrypted:"  # comes before everything that is encrypted. Nothing from Google starts with this


class NoSecretKey(Exception):
    """SECRET_KEY can't be used. The text says why, see secret_key_problem()."""


class OtherSecretKey(Exception):
    """The text was encrypted with another SECRET_KEY."""


def _cipher() -> Fernet:
    settings = get_settings()
    if problem := secret_key_problem(settings):
        raise NoSecretKey(problem)
    # Logins are signed with SECRET_KEY itself. The label makes this a different key.
    key = HKDF(algorithm=SHA256(), length=32, salt=None, info=b"SMS Web Viewer: Google Drive connection")
    # Only one of the web app and the worker may have quotes around it
    derived = key.derive(settings.SECRET_KEY.strip(QUOTES_AND_SPACES).encode())
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt(text: str) -> str:
    """Encrypt a text. The result is different each time, so don't compare it with another."""
    return ENCRYPTED + _cipher().encrypt(text.encode()).decode()


def decrypt(saved: str) -> str:
    """Return the text that was given to encrypt(), or raise NoSecretKey or OtherSecretKey."""
    cipher = _cipher()
    if not saved.startswith(ENCRYPTED):
        return saved  # by version 1.3.4 or earlier. The web app encrypts it when it starts
    try:
        return cipher.decrypt(saved.removeprefix(ENCRYPTED)).decode()
    except InvalidToken:
        raise OtherSecretKey from None
