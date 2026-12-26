"""The tests never use the developer's real database, `.env` or data folder."""

import sqlite3
from pathlib import Path

import pytest

from app.core.config import Settings, get_settings
from tests.conftest import REPO, SANDBOX, TEST_DATABASE_NAME


def test_the_database_is_temporary():
    assert TEST_DATABASE_NAME in get_settings().DATABASE_URL


def test_the_env_file_is_not_looked_up_in_the_repo():
    assert Path(Settings.model_config["env_file"]).resolve().parent == SANDBOX


@pytest.mark.parametrize("open_it", [open, sqlite3.connect])
@pytest.mark.parametrize(
    "path",
    [REPO / ".env", REPO / "data" / "smsviewer.db", "/data/smsviewer.db", "/run/secrets/database_url"],
    ids=str,
)
def test_real_data_cannot_be_opened(open_it, path):
    with pytest.raises(RuntimeError, match="must not use real data"):
        open_it(path)
