"""The first login of a new install, and accounts that must choose a new password before anything else.

How databases from earlier versions get those marked is in test_upgrade.py.
"""

import contextlib
import os
import re
import subprocess
import sys
import uuid

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from playwright.sync_api import expect
from sqlalchemy import update

from app.core.config import get_settings
from app.core.database import engine
from app.core.security import verify_password
from app.main import app
from app.models import User
from tests.conftest import POSTGRES_SERVER, REPO, SANDBOX, _temporary_postgres_database
from tests.support import ADA, ai_client, checked, get_json, import_backup, log_in
from tests.test_api_tokens import REQUESTS, bearer, connect, create_token, refusal
from tests.test_startup import run_sql

FIRST_PASSWORD_LINE = re.compile(
    r"\[CRITICAL\] .*First login: use the name admin and this password, which is shown only once: (\S+)$", re.MULTILINE
)
REFUSED = 403, {"detail": "Log in on the web page and choose a new password first."}
NEW_PASSWORD = "made-up-new-password"

# Prepares the database like the web app or the worker, once told to
START = """
import asyncio, sys
from app.core.database import init_db

print("ready", flush=True)
sys.stdin.readline()
asyncio.run(init_db(**({"web_app": True} if sys.argv[1] == "web" else {})))
"""


# ---- The first password


class Install:
    """A new database, and the processes that start on it."""

    def __init__(self, url):
        self.url = url

    def start(self, *kinds, **settings):
        """Start these processes ("web" or "worker") at the same moment. Returns the log of each."""
        environment = os.environ | {"DATABASE_URL": self.url, "PYTHONPATH": str(REPO), "ADMIN_PASSWORD": ""} | settings
        pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
        processes = [
            subprocess.Popen([sys.executable, "-c", START, kind], env=environment, text=True, **pipes) for kind in kinds
        ]
        for process in processes:
            assert process.stdout.readline() == "ready\n", process.stderr.read()
        for process in processes:
            process.stdin.write("\n")
            process.stdin.flush()
        logs = [process.communicate(timeout=90)[1] for process in processes]
        assert [process.returncode for process in processes] == [0] * len(processes), logs
        return logs

    def admin(self):
        """The hash of the admin's password, and whether the password must be changed."""
        (password_hash,) = run_sql(self.url, "SELECT password_hash FROM users WHERE username = 'admin'")
        (marked,) = run_sql(self.url, "SELECT must_change_password FROM users WHERE username = 'admin'")
        return password_hash, bool(marked)


@pytest.fixture
def install():
    name = f"smsviewer_test_{uuid.uuid4().hex}"
    if POSTGRES_SERVER is None:
        yield Install(f"sqlite+aiosqlite:///{(SANDBOX / name).as_posix()}.db")
    else:
        with _temporary_postgres_database(name):
            yield Install(POSTGRES_SERVER.set(database=name).render_as_string(hide_password=False))


def test_copies_that_start_together_make_one_password(install):
    *web_logs, worker_log = install.start("web", "web", "web", "worker")

    (password,) = FIRST_PASSWORD_LINE.findall("".join(web_logs))
    assert "password" not in worker_log
    password_hash, marked = install.admin()
    assert verify_password(password, password_hash) and marked

    # It isn't shown again, and stays the same, also if ADMIN_PASSWORD is set later
    for settings in ({}, {"ADMIN_PASSWORD": "made-up-later-password"}):
        logs = "".join(install.start("web", "worker", **settings))
        assert password not in logs and "First login" not in logs
        assert install.admin() == (password_hash, True)


@pytest.mark.parametrize("level", ["ERROR", "CRITICAL"])
def test_the_password_is_shown_at_every_log_level(install, level):
    (log,) = install.start("web", LOG_LEVEL=level)
    assert len(FIRST_PASSWORD_LINE.findall(log)) == 1


def test_a_chosen_first_password_is_not_logged(install):
    log = "".join(install.start("web", "worker", ADMIN_PASSWORD="made-up-chosen-password"))
    assert "use the name admin and the password in ADMIN_PASSWORD" in log
    assert "made-up-chosen-password" not in log
    password_hash, marked = install.admin()
    assert verify_password("made-up-chosen-password", password_hash) and marked


@pytest.mark.parametrize("first_mode", ["NONE", "OIDC"])
def test_turning_password_logins_on_later(install, first_mode):
    """A password made before anyone needs it would be lost by then."""
    log = "".join(install.start("web", "worker", AUTH_MODE=first_mode, ADMIN_PASSWORD="made-up-early-password"))
    assert "First login" not in log
    assert install.admin() == (None, False)

    (log,) = install.start("web")
    (password,) = FIRST_PASSWORD_LINE.findall(log)
    password_hash, marked = install.admin()
    assert verify_password(password, password_hash) and marked


def test_a_lost_first_password_can_be_replaced(install):
    """With the statement in the README."""
    install.start("web")
    (statement,) = re.findall(r"db\.execute\('(.*?)'\)", (REPO / "README.md").read_text(encoding="utf-8"))
    run_sql(install.url, statement)

    (log,) = install.start("web")
    (password,) = FIRST_PASSWORD_LINE.findall(log)
    assert verify_password(password, install.admin()[0])


# ---- Accounts that must choose a new password


@pytest.fixture
def mark(live_app):
    """Call it to make every account choose a new password, as after an upgrade with a password that is still `admin`."""

    async def mark_everyone():
        async with engine.begin() as connection:
            await connection.execute(update(User).values(must_change_password=True))

    return lambda: live_app.run(mark_everyone())


def _change_password(client, current="admin", new=NEW_PASSWORD):
    return client.put("/api/user/password", json={"current_password": current, "new_password": new})


NEEDS_NO_ACCOUNT = {"/", "/health", "/api/user/login", "/api/user/logout", "/api/user/oidc/login", "/api/user/oidc/callback"}
NEEDS_NO_ACCOUNT |= {"/api/auth/callback"}  # sends the browser to the page, see test_connecting_drive.py
ALLOWED_WHEN_MARKED = {"/api/user/me", "/api/user/password", "/api/user/logout-everywhere"}
ROUTES = [
    (method, route.path)
    for route in iter_route_contexts(app.routes)
    if isinstance(route.original_route, APIRoute)
    for method in sorted(route.methods)
]


def _answers(client, routes):
    """What each route answers. Every one of them checks the account before it looks at the rest of the request."""
    responses = {route: client.request(route[0], re.sub(r"\{\w+\}", "1", route[1])) for route in routes}
    return {route: (response.status_code, response.json()) for route, response in responses.items()}


def test_everything_needs_a_login(anonymous):
    """Also the pages about the API, and any route that is added later."""
    routes = [route for route in ROUTES if route[1] not in NEEDS_NO_ACCOUNT]
    assert {("GET", path) for path in ("/docs", "/redoc", "/openapi.json", "/api/contacts")} <= set(routes)
    assert _answers(anonymous, routes) == dict.fromkeys(routes, (401, {"detail": "Not authenticated"}))


def test_a_marked_account_can_only_change_its_password(admin, mark):
    mark()
    routes = [route for route in ROUTES if route[1] not in NEEDS_NO_ACCOUNT | ALLOWED_WHEN_MARKED]
    assert _answers(admin, routes) == dict.fromkeys(routes, REFUSED)

    me = get_json(admin, "/api/user/me")
    assert (me["username"], me["must_change_password"]) == ("admin", True)
    checked(admin.post("/api/user/logout"))
    assert admin.get("/api/user/me").status_code == 401


def test_changing_the_password_gives_access_without_another_login(admin, mark, new_client):
    mark()
    assert log_in(admin, "admin", "admin").is_success  # the old password still works, but only for this
    assert admin.get("/api/contacts").status_code == 403

    refused = [_change_password(admin, "wrong"), _change_password(admin, new="admin"), _change_password(admin, new="short")]
    assert [response.status_code for response in refused] == [400, 422, 422]
    assert admin.get("/api/contacts").status_code == 403

    checked(_change_password(admin))
    assert get_json(admin, "/api/user/me")["must_change_password"] is False
    assert get_json(admin, "/api/contacts") == []
    other = new_client()
    assert log_in(other, "admin", "admin").status_code == 400
    assert log_in(other, "admin", NEW_PASSWORD).is_success


def test_the_new_password_must_be_different(admin, mark):
    checked(_change_password(admin))
    mark()
    response = _change_password(admin, NEW_PASSWORD, NEW_PASSWORD)
    assert response.status_code == 400
    assert response.json()["detail"] == "The new password must be different from the current one"
    assert get_json(admin, "/api/user/me")["must_change_password"] is True


def test_accounts_made_by_an_admin_are_not_marked(regular_user):
    assert get_json(regular_user, "/api/user/me")["must_change_password"] is False


@pytest.mark.parametrize("request_kind", REQUESTS)
def test_tokens_of_a_marked_account_are_refused(anonymous, admin, mark, request_kind):
    token = create_token(admin)
    mark()
    assert refusal(anonymous, request_kind, bearer(token)) == REFUSED


def test_a_token_cannot_change_the_password(anonymous, admin, mark):
    token = create_token(admin)
    mark()
    anonymous.headers.update(bearer(token))
    assert _change_password(anonymous).status_code == 403


def test_an_open_mcp_connection_ends_when_its_account_is_marked(anonymous, admin, mark, monkeypatch):
    monkeypatch.setattr("app.main.MCP_RECHECK_SECONDS", 0.1)
    token = create_token(admin)
    with connect(anonymous, token) as connection:
        mark()
        assert connection.post("tools/list", id=2).status_code == 403
        connection.wait_until_ended()

    checked(_change_password(admin))
    with connect(anonymous, token) as connection:
        assert connection.call("get_database_stats")["total_sms"] == 0


def test_the_mark_does_nothing_without_login(live_app, admin, anonymous, mark, monkeypatch):
    assistant = ai_client(live_app, admin)
    mark()
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")
    assert get_json(anonymous, "/api/contacts") == []
    assert get_json(anonymous, "/api/user/me")["must_change_password"] is False
    assert "get_database_stats" in assistant.tool_names()


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_the_pages_about_the_api_work_after_logging_in(regular_user, path):
    response = checked(regular_user.get(path))
    assert "SMS Web Viewer" in response.text
    assert ("/openapi.json" if path != "/openapi.json" else "/api/contacts") in response.text


# ---- The dialog on the page

# Does what the page needs from Bootstrap, which is out of reach, including its ways to close a dialog
BOOTSTRAP_SCRIPT = """
const opened = new Map();
window.bootstrap = { Modal: class {
    constructor(dialog, options = {}) {
        this.dialog = dialog;
        this.options = { backdrop: dialog.dataset.bsBackdrop ?? true, keyboard: dialog.dataset.bsKeyboard !== "false", ...options };
    }
    show() {
        opened.set(this.dialog, this);
        this.dialog.classList.add("show");
        this.dialog.dispatchEvent(new Event("show.bs.modal"));
    }
    hide() { this.dialog.classList.remove("show"); }
} };
document.addEventListener("click", ({ target }) => {
    const opener = target.closest("[data-bs-toggle=modal]");
    if (opener) new bootstrap.Modal(document.querySelector(opener.dataset.bsTarget)).show();
    const modal = opened.get(target.closest(".modal"));
    if (!modal) return;
    if (target.closest("[data-bs-dismiss=modal]")) modal.hide();
    if (target === modal.dialog && modal.options.backdrop !== "static") modal.hide();
});
document.addEventListener("keydown", ({ key }) => {
    for (const modal of opened.values()) if (key === "Escape" && modal.options.keyboard) modal.hide();
});
"""
BOOTSTRAP_STYLE = """
    .d-none { display: none !important; }
    .modal { display: none; position: fixed; inset: 0; z-index: 9999; background: #0008; }
    .modal.show { display: block; }
    .modal-dialog { width: 500px; margin: 100px auto; background: white; }
"""


@pytest.fixture
def tab(browser, live_app, anonymous):
    """A browser tab where nobody has logged in, with everything that went wrong on the page in `tab.problems`."""
    with browser.new_context(base_url=live_app.url) as context, contextlib.closing(context.new_page()) as page:
        context.route(lambda url: not url.startswith(live_app.url), lambda route: route.abort())
        page.route("**/bootstrap.bundle.min.js", lambda route: route.fulfill(body=BOOTSTRAP_SCRIPT))
        page.route("**/bootstrap.min.css", lambda route: route.fulfill(body=BOOTSTRAP_STYLE, content_type="text/css"))
        page.problems = []
        page.on("dialog", lambda dialog: (page.problems.append(dialog.message), dialog.accept()))
        page.on("pageerror", lambda error: page.problems.append(str(error)))
        page.on("response", lambda answer: answer.status >= 400 and page.problems.append(f"{answer.status} {answer.url}"))
        yield page


def _log_in(tab, password):
    tab.goto("/")
    tab.locator("#login-username").fill("admin")
    tab.locator("#login-password").fill(password)
    tab.problems.clear()  # it asked who is logged in, to find out that a login is needed
    with tab.expect_navigation():
        tab.locator("#login-form button").click()


def _choose_password(tab, current, new):
    tab.locator("#current-password").fill(current)
    tab.locator("#new-password").fill(new)
    tab.locator("#password-form button").click()


@pytest.fixture
def marked_admin_with_messages(admin, mark):
    import_backup(admin, "messages.xml")
    mark()


@pytest.mark.usefixtures("marked_admin_with_messages")
def test_the_page_asks_for_a_new_password_and_nothing_else(tab):
    _log_in(tab, "admin")
    dialog = tab.locator("#passwordModal")
    expect(dialog).to_be_visible()
    expect(tab.locator("#password-required")).to_contain_text("other people may know it. Choose a new one to continue.")

    # Nothing closes it
    expect(dialog.locator(".btn-close")).to_be_hidden()
    tab.keyboard.press("Escape")
    tab.mouse.click(5, 5)
    expect(dialog).to_be_visible()
    # Also not loading the page again, where nothing else has happened either
    tab.reload()
    expect(dialog).to_be_visible()
    tab.wait_for_load_state("networkidle")
    assert tab.locator(".modal.show").count() == 1
    assert tab.locator("#contact-list li[data-address]").count() == 0
    assert tab.problems == []

    # A mistake is explained in the dialog
    problem = tab.locator("#password-error")
    _choose_password(tab, "wrong", NEW_PASSWORD)
    expect(problem).to_have_text("Incorrect current password")
    tab.problems.clear()

    # The page works right after the change
    with tab.expect_navigation():
        _choose_password(tab, "admin", NEW_PASSWORD)
    expect(tab.locator(f"#contact-list li[data-address='{ADA}']")).to_be_visible()
    expect(tab.locator("#user-name-display")).to_have_text("admin")
    assert tab.locator(".modal.show").count() == 0
    assert tab.problems == []


def test_changing_the_password_from_the_menu_is_as_before(tab, admin):
    _log_in(tab, "admin")
    expect(tab.locator("#user-name-display")).to_have_text("admin")
    assert tab.locator(".modal.show").count() == 0
    tab.locator("[data-bs-target='#passwordModal']").click()
    expect(tab.locator("#password-required")).to_be_hidden()
    _choose_password(tab, "admin", NEW_PASSWORD)
    expect(tab.locator("#password-success")).to_have_text("Password updated successfully!")
    tab.locator("#passwordModal .btn-close").click()
    expect(tab.locator("#passwordModal")).to_be_hidden()
    assert tab.problems == []


@pytest.mark.parametrize("auth_mode", ["BASIC", "NONE"])
def test_the_menu_offers_a_new_password_only_if_people_log_in(tab, admin, monkeypatch, auth_mode):
    monkeypatch.setattr(get_settings(), "AUTH_MODE", auth_mode)
    tab.context.add_cookies([{"name": "access_token", "value": admin.cookies["access_token"], "url": str(admin.base_url)}])
    tab.goto("/")
    expect(tab.locator("#user-name-display")).to_have_text("admin")
    expect(tab.locator("[data-bs-target='#passwordModal']")).to_be_visible(visible=auth_mode == "BASIC")
