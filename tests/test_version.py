"""The version number, and that browsers show the new page after an update."""

import re

import pytest

from app.main import app
from tests.conftest import REPO


def _version_in(file, pattern):
    return re.search(pattern, (REPO / file).read_text(encoding="utf-8"), re.MULTILINE)[1]


def test_the_page_the_api_and_the_changelog_name_the_same_version():
    newest = _version_in("CHANGELOG.md", r"^## \[(\d+\.\d+\.\d+(?:-rc\.\d+)?)\]")

    assert _version_in("app/static/index.html", r">v(\d+\.\d+\.\d+(?:-rc\.\d+)?)</span") == newest
    assert app.version == newest


def test_the_start_address_leads_to_the_page_of_this_version(anonymous):
    """Browsers may still have the page of an older version under an address without its number."""
    page = anonymous.get("/", follow_redirects=True)

    assert page.url.path == "/static/index.html"
    assert page.url.params["v"] == app.version
    assert f">v{app.version}</span" in page.text


@pytest.mark.parametrize("file", ["index.html", "script.js", "dark-mode.css"])
def test_browsers_check_for_a_new_page_on_each_visit(anonymous, file):
    first = anonymous.get(f"/static/{file}")
    assert first.status_code == 200
    assert first.headers["Cache-Control"] == "no-cache"

    # A file that hasn't changed isn't sent again
    again = anonymous.get(f"/static/{file}", headers={"If-None-Match": first.headers["ETag"]})
    assert (again.status_code, again.content) == (304, b"")
    assert again.headers["Cache-Control"] == "no-cache"
