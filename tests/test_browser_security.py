"""Browsers only run the app's own scripts, and other sites can't show the app. The libraries come with the app."""

import base64
import hashlib
import re
import threading

import pytest
from playwright.sync_api import expect

from app.core import api_docs
from app.core.browser_security import PAGE_POLICY
from app.core.config import get_settings
from tests.conftest import REPO
from tests.support import ADA, BEN, checked, get_json
from tests.test_api_tokens import bearer, connect, create_token
from tests.test_keeping_your_place import DESKTOP, PHONE
from tests.test_no_login import OtherWebsite

STATIC = REPO / "app/static"
LIBRARIES = STATIC / "vendor"


# ---- The headers


def _policy(response):
    """The content security policy as a dict, after checking that this response has each header once."""
    assert response.headers.get_list("x-content-type-options") == ["nosniff"]
    assert response.headers.get_list("x-frame-options") == ["DENY"]
    assert response.headers.get_list("referrer-policy") == ["same-origin"]
    assert "strict-transport-security" not in response.headers
    (policy,) = response.headers.get_list("content-security-policy")
    return dict(directive.split(" ", 1) for directive in policy.split("; "))


def test_the_policy(anonymous):
    policy = _policy(checked(anonymous.get("/static/index.html")))
    assert policy == {
        "default-src": "'none'",
        "script-src": "'self'",
        "style-src": "'self' 'unsafe-inline'",
        "img-src": "'self' data:",
        "font-src": "'self'",
        "media-src": "'self'",
        "connect-src": "'self'",
        "object-src": "'none'",
        "base-uri": "'none'",
        "form-action": "'self'",
        "frame-ancestors": "'none'",
    }


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", "/", b"", 307),
        ("GET", "/health", b"", 200),
        ("GET", "/static/vendor/bootstrap/bootstrap.min.css", b"", 200),
        ("GET", "/api/contacts", b"", 401),
        ("GET", "/mcp/sse/", b"", 401),
        ("GET", "/static/missing.js", b"", 404),
        ("DELETE", "/api/contacts", b"", 405),
        ("POST", "/api/user/login", b"", 422),
        ("POST", "/api/user/login", b"x" * 100_000, 413),
    ],
)
def test_every_answer_has_the_headers(anonymous, method, path, body, status):
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    response = anonymous.request(method, path, content=body, headers=form)
    assert response.status_code == status
    assert _policy(response)["script-src"] == "'self'"


def test_an_unchanged_file_has_the_headers(anonymous):
    """Browsers then replace the headers that they stored with the file."""
    first = anonymous.get("/static/index.html")
    again = anonymous.get("/static/index.html", headers={"If-None-Match": first.headers["ETag"]})
    assert again.status_code == 304
    assert _policy(again) == _policy(first)


def test_an_unexpected_error_has_the_headers(admin, monkeypatch):
    monkeypatch.setattr("app.api.routes.func", None)
    response = admin.get("/api/stats")
    assert response.status_code == 500
    assert _policy(response)["script-src"] == "'self'"


def test_a_refusal_without_login_has_the_headers(anonymous, monkeypatch):
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")
    response = anonymous.get("/api/contacts", headers={"Host": "made-up.example"})
    assert response.status_code == 403
    assert _policy(response)["script-src"] == "'self'"


@pytest.mark.usefixtures("admin_backup")
def test_an_attachment_keeps_its_own_stricter_policy(admin):
    messages = get_json(admin, f"/api/conversations/{ADA}")
    message = next(message for message in messages if message.get("media_parts"))
    response = checked(admin.get(f"/api/mms/{message['id']}/media/{message['media_parts'][0]['id']}"))
    assert _policy(response) == {"default-src": "'none'", "media-src": "'self'", "style-src": "'unsafe-inline'"}


def test_an_ai_assistant_gets_each_message_at_once(anonymous, admin):
    """The connection stays open for hours, so nothing may collect the answers on their way."""
    token = create_token(admin)
    with anonymous.stream("GET", "/mcp/sse/", headers=bearer(token), timeout=10) as response:
        assert _policy(response)["script-src"] == "'self'"
        assert next(response.iter_lines()) == "event: endpoint"
    with connect(anonymous, token) as connection:
        assert connection.call("get_database_stats")["total_sms"] == 0


# ---- The page


@pytest.mark.parametrize("file", ["index.html", "script.js", "api-docs.js"])
def test_the_page_has_nothing_that_the_policy_refuses(file):
    text = (STATIC / file).read_text(encoding="utf-8")
    assert re.findall(r"""<script(?![^>]*\ssrc=)|\son\w+\s*=\s*["'`\\]|javascript:|\beval\(|new Function""", text) == []
    assert re.findall(r"""(?:<script|<link|<img|<iframe)[^>]*(?:src|href)=["'](?:https?:)?//[^"']*""", text) == []


@pytest.mark.parametrize("how", ["click", "Enter", " "])
def test_buttons_that_had_inline_scripts(page, how):
    """The dialog with the second one is always open here."""
    asked = []
    page.route("**/api/sync", lambda route: (asked.append(route.request.method), route.fulfill(status=409, json={})))
    page.route("**/api/sync/status", lambda route: route.fulfill(json={"status": "never"}))
    page.route("**/api/user/oidc/login", lambda route: route.fulfill(body="The login service"))
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto("/static/index.html")
    expect(page.locator("#user-name-display")).to_have_text("admin")

    def use(button):
        page.locator(button).click() if how == "click" else page.locator(button).press(how)

    use("#sync-btn")
    expect(page.locator("#sync-btn")).to_have_text(re.compile("Sync"))
    page.wait_for_function("document.querySelector('#sync-btn').textContent.trim() === 'Sync Now'")
    assert asked == ["POST"]

    use("#btn-oidc-login")
    expect(page.locator("body")).to_have_text("The login service")


@pytest.mark.usefixtures("google")
def test_connecting_google_drive_leaves_the_page(page, live_app, monkeypatch):
    monkeypatch.setattr(get_settings(), "OAUTH_REDIRECT_URI", f"{live_app.url}/api/auth/callback")
    page.goto("/static/index.html")
    with page.expect_request(re.compile("^https://accounts.google.com/")) as request:
        page.locator("#btn-connect-gdrive").dispatch_event("click")
    assert request.value.is_navigation_request()


def test_scripts_that_end_up_in_the_page_do_not_run(complete_page):
    page = complete_page
    page.goto("/static/index.html")
    page.evaluate("""() => {
        window.ran = [];
        const add = (html) => document.body.insertAdjacentHTML("beforeend", html);
        add('<img src="data:," onerror="ran.push(1)"><button id="made-up" onclick="ran.push(2)">Made up</button>');
        const script = document.createElement("script");
        script.textContent = "ran.push(3)";
        document.body.append(script);
        const other = document.createElement("script");
        other.src = "https://made-up.example/script.js";
        document.body.append(other);
    }""")
    page.locator("#made-up").dispatch_event("click")
    page.wait_for_timeout(200)
    assert page.evaluate("ran") == []
    assert len(page.refused) >= 4
    page.refused.clear()


@pytest.mark.parametrize("name", ["localhost", "127.0.0.1"])  # to the browser, the first is a different site
def test_another_site_cannot_show_the_app_in_a_frame(complete_page, live_app, name):
    page = complete_page
    with OtherWebsite(live_app.url) as website:
        threading.Thread(target=website.serve_forever, args=[0.05], daemon=True).start()
        page.context.unroute_all()
        page.goto(f"http://{name}:{website.server_port}/")
        page.wait_for_load_state("networkidle")
        website.shutdown()
    (frame,) = page.main_frame.child_frames
    assert frame.url == "chrome-error://chromewebdata/"
    assert any("frame-ancestors" in problem for problem in page.refused)
    page.refused.clear()


# ---- The libraries


def test_the_libraries_are_the_published_files():
    sources = (LIBRARIES / "SOURCES.txt").read_text(encoding="utf-8")
    listed = {file: checksum for checksum, file in re.findall(r"^([0-9a-f]{64})  (\S+)$", sources, re.MULTILINE)}
    files = {path.relative_to(LIBRARIES).as_posix(): path for path in LIBRARIES.rglob("*") if path.is_file()}
    del files["SOURCES.txt"]
    assert {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()} == listed
    for folder in {name.partition("/")[0] for name in files}:
        assert any(name.startswith(f"{folder}/LICENSE") for name in files)


def test_every_icon_is_in_the_library():
    """The browser shows nothing at all for an icon that Font Awesome only has in its paid version."""
    styles = (LIBRARIES / "fontawesome/css/all.min.css").read_text(encoding="utf-8")
    solid, brands = (
        {name for names in re.findall(r"([^{}]+)\{--fa:", part) for name in re.findall(r"\.(fa-[a-z0-9-]+)", names)}
        for part in styles.split("--fa-style-family-brands", 1)
    )
    assert "fa-phone" in solid - brands and "fa-google" in brands - solid
    not_icons = {"fa-solid", "fa-brands", "fa-fw", "fa-spin"}

    used = set()
    for file in STATIC.glob("*.*"):
        for names in re.findall(r"(?:\bfa[a-z]? )?\bfa-[a-z0-9-]+(?: fa-[a-z0-9-]+)*", file.read_text(encoding="utf-8")):
            icons = brands if names.startswith(("fab ", "fa-brands ")) else solid
            assert not names.startswith(("far ", "fa-regular ")), f"{names} in {file.name}: this font isn't bundled"
            missing = set(re.findall(r"fa-[a-z0-9-]+", names)) - not_icons - icons
            assert not missing, f"{file.name} has icons that the library doesn't have"
            used.add(names)
    assert len(used) > 30


@pytest.fixture(params=["desktop light", "desktop dark", "phone light", "phone dark"])
def look(request, complete_page, admin_backup):
    """The page with its libraries, on a computer or a phone, in light or dark mode."""
    size, _, mode = request.param.partition(" ")
    complete_page.set_viewport_size(PHONE if size == "phone" else DESKTOP)
    complete_page.add_init_script(f"localStorage.setItem('darkMode', {str(mode == 'dark').lower()})")
    complete_page.goto("/static/index.html")
    expect(complete_page.locator("#user-name-display")).to_have_text("admin")
    return size, mode


# Bootstrap doesn't close a dialog that is still appearing
FULLY_OPEN = "dialog => !bootstrap.Modal.getInstance(dialog)._isTransitioning"


def test_the_libraries_on_the_page(complete_page, look):
    page, (size, mode) = complete_page, look
    expect(page.locator(".modal:visible")).to_have_count(0)

    # The menu and its dialogs open and close, also with the keyboard
    for dialog in "#tokensModal", "#passwordModal", "#userManagementModal":
        page.locator("#userDropdown").press("Enter")
        page.locator(f".dropdown-item[data-bs-target='{dialog}']").click()
        expect(page.locator(dialog)).to_have_class(re.compile(r"\bshow\b"))
        expect(page.locator(f"{dialog} .modal-content")).to_have_css(
            "background-color", "rgb(30, 30, 30)" if mode == "dark" else "rgb(255, 255, 255)"
        )
        page.wait_for_function(FULLY_OPEN, arg=dialog)
        page.keyboard.press("Escape")
        expect(page.locator(dialog)).to_be_hidden()
    page.locator("#settings-btn").click()
    expect(page.locator("#db-stats-container")).to_contain_text("Total Contacts")
    page.wait_for_function(FULLY_OPEN, arg="#settingsModal")
    page.locator("#settingsModal .btn-close").click()
    expect(page.locator("#settingsModal")).to_be_hidden()

    # A phone shows the contacts or a conversation, a computer shows both
    page.locator(f"#contact-list li[data-address='{BEN}']").click()
    expect(page.locator(".message-row").first).to_be_visible()
    expect(page.locator("#sidebar")).to_be_visible(visible=size == "desktop")
    page.locator("#calls-tab").click()
    expect(page.locator("#calls-pane")).to_be_visible()
    expect(page.locator("#messages-pane")).to_be_hidden()

    # The icons and the text have their own fonts
    page.evaluate("document.fonts.ready.then(() => true)")
    loaded = page.evaluate("[...document.fonts].filter(font => font.status === 'loaded').map(font => font.family)")
    assert {name.strip('"') for name in loaded} == {"Inter Variable", "Font Awesome 6 Free", "Font Awesome 6 Brands"}
    without_symbol = """icons => icons.filter(icon => getComputedStyle(icon, "::before").content === "none")
        .map(icon => icon.className)"""
    icons = page.locator(".app-header i, #sync-bar i, #sidebar i, .nav-tabs i, .modal i")
    assert icons.evaluate_all(without_symbol) == []


# ---- The pages about the API


@pytest.mark.parametrize("path", ["/docs", "/redoc"])
def test_the_pages_about_the_api_only_load_exact_files(admin, path):
    response = checked(admin.get(path))
    tags = re.findall(r"<(?:script|link)[^>]*>", response.text)
    from_other_sites = [tag for tag in tags if "//" in tag]
    assert from_other_sites
    for tag in from_other_sites:
        assert re.search(r'"https://cdn\.jsdelivr\.net/npm/[\w-]+@\d+\.\d+\.\d+/[\w./-]+"', tag)
        assert re.search(r' integrity="sha384-[\w+/]{64}" crossorigin\b', tag)

    policy = _policy(response)
    assert "unsafe" not in policy["script-src"]
    allowed = re.findall(r"https:\S+", f"{policy['script-src']} {policy['style-src']}")
    assert sorted(allowed) == sorted(re.findall(r'"(https:[^"]+)"', "".join(from_other_sites)))
    for name in PAGE_POLICY.keys() - {"script-src", "style-src"}:
        assert policy[name] == PAGE_POLICY[name]


def _integrity(content):
    return "sha384-" + base64.b64encode(hashlib.sha384(content.encode()).digest()).decode()


def _serve(page, address, content, content_type="text/javascript"):
    headers = {"Access-Control-Allow-Origin": "*"}
    page.route(address, lambda route: route.fulfill(body=content, content_type=content_type, headers=headers))


@pytest.mark.parametrize("is_expected_file", [True, False])
def test_swagger_ui_starts_if_it_is_the_expected_file(page, monkeypatch, is_expected_file):
    """The real one isn't within reach of the tests."""
    script = "window.SwaggerUIBundle = (options) => { window.started = options; };"
    if is_expected_file:
        monkeypatch.setattr(api_docs, "SWAGGER_SCRIPT_CHECKSUM", _integrity(script))
        monkeypatch.setattr(api_docs, "SWAGGER_STYLE_CHECKSUM", _integrity(""))
    _serve(page, api_docs.SWAGGER_SCRIPT, script)
    _serve(page, api_docs.SWAGGER_STYLE, "", "text/css")
    page.goto("/docs")
    assert page.evaluate("window.started?.url") == ("/openapi.json" if is_expected_file else None)
