"""Without login (AUTH_MODE=NONE), the app answers only at trusted addresses, and never to other websites."""

import http.server
import re
import threading

import pytest
from playwright.sync_api import expect

from app.core.config import get_settings
from tests.support import AiClient, answer_from_google, checked, get_json, import_backup
from tests.test_api_tokens import create_token
from tests.test_logging import start  # noqa: F401, a fixture
from tests.test_upload_limits import MB, _status, _wait_until, connect  # noqa: F401, connect is a fixture

PROXY = "sms.example.com"
OTHER = "https://evil.example"
PAGE_LOAD = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


@pytest.fixture
def no_login(monkeypatch):
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")


@pytest.fixture
def trust(monkeypatch):
    """Call it with the value of TRUSTED_HOSTS."""
    return lambda hosts: monkeypatch.setattr(get_settings(), "TRUSTED_HOSTS", hosts)


def _is_answered(client, method="GET", path="/api/contacts", **headers):
    """Whether the app itself answers, which it doesn't do in plain text."""
    headers = {name.replace("_", "-"): value for name, value in headers.items()}
    with client.stream(method, path, headers=headers) as response:  # an answer to an AI assistant doesn't end
        refused = response.status_code == 403 and response.headers["content-type"].startswith("text/plain")
    assert refused or response.status_code != 403
    return not refused


# ---- Addresses


@pytest.mark.usefixtures("no_login")
@pytest.mark.parametrize("path", ["/", "/static/index.html", "/api/contacts", "/docs", "/openapi.json", "/mcp/sse/"])
@pytest.mark.parametrize(
    ("host", "answered"),
    [
        *((host, True) for host in ("localhost", "localhost:8000", "LocalHost:1", "127.0.0.1:8000", "[::1]", "[::1]:8000")),
        *((host, False) for host in ("evil.example", "evil.example:8000", "192.168.1.100:8000", "[::2]", "::1", "")),
        *((host, False) for host in ("localhost.evil.example", "127.0.0.1.evil.example", "evil@localhost", "localhost/x")),
    ],
)
def test_only_trusted_addresses_are_answered(anonymous, path, host, answered):
    assert _is_answered(anonymous, path=path, Host=host) == answered


@pytest.mark.usefixtures("no_login")
def test_a_refusal_says_what_to_do(anonymous):
    response = anonymous.get("/", headers={"Host": "192.168.1.100:8000"})
    assert response.status_code == 403
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert "doesn't answer at this address: 192.168.1.100\n" in response.text
    for text in ("AUTH_MODE=NONE", "TRUSTED_HOSTS", "AUTH_MODE=BASIC"):
        assert text in response.text


@pytest.mark.usefixtures("no_login")
def test_the_list_can_be_changed(anonymous, trust):
    trust(f" {PROXY} , 192.168.1.100,[FD00::1]")
    for host in (PROXY, "SMS.example.com:8443", "192.168.1.100:8000", "[fd00::1]:8000"):
        assert _is_answered(anonymous, Host=host)
    for host in ("localhost:8000", "127.0.0.1", "example.com", f"x{PROXY}"):
        assert not _is_answered(anonymous, Host=host)
    # Docker's health check always uses localhost
    assert get_json(anonymous, "/health") == {"status": "ok"}


@pytest.mark.usefixtures("no_login")
def test_only_the_host_header_counts(anonymous, connect):  # noqa: F811
    """Anyone can send the headers that a proxy adds."""
    assert not _is_answered(anonymous, Host="evil.example", X_Forwarded_Host="localhost", Forwarded="host=localhost")
    assert _is_answered(anonymous, X_Forwarded_Host="evil.example")

    two_hosts = connect(anonymous, "/api/sync", "text/plain", Host="localhost\r\nHost: evil.example", Content_Length=0)
    assert _status(two_hosts) in (400, 403)


@pytest.mark.parametrize("setting", ["", " ", '""'])
def test_an_empty_list_is_the_default(setting):
    settings = type(get_settings())(_env_file=None, TRUSTED_HOSTS=setting)
    assert settings.TRUSTED_HOSTS == "localhost,127.0.0.1,[::1]"


def test_nothing_changes_with_login_on(anonymous, admin):
    assert _is_answered(anonymous, "POST", "/api/user/logout", Host="evil.example", Origin=OTHER, Sec_Fetch_Site="cross-site")
    assert checked(admin.get("/api/contacts", headers={"Host": "192.168.1.100"})).json() == []


# ---- Other websites


@pytest.mark.usefixtures("no_login")
@pytest.mark.parametrize(
    ("headers", "answered"),
    [
        # The app's own page, in browsers that say where a request comes from, and in those that don't
        ({"Origin": "http://localhost:8000", "Sec-Fetch-Site": "same-origin"}, True),
        ({"Origin": "http://localhost:8000"}, True),
        # Programs that aren't browsers
        ({}, True),
        ({"Sec-Fetch-Mode": "cors"}, True),
        # Other websites, also on another port of this computer
        ({"Origin": OTHER, "Sec-Fetch-Site": "cross-site"}, False),
        ({"Origin": OTHER}, False),
        ({"Origin": "null"}, False),
        ({"Origin": ""}, False),
        ({"Sec-Fetch-Site": "cross-site"}, False),
        ({"Origin": "http://localhost:3000", "Sec-Fetch-Site": "same-site"}, False),
        ({"Origin": "http://localhost:3000"}, False),
        ({"Origin": "http://localhost"}, False),
        ({"Origin": "http://127.0.0.1:8000"}, False),
        # Even if a proxy changed the Host header, so that a made-up name for the app wasn't noticed there
        ({"Origin": "http://evil.example:8000", "Sec-Fetch-Site": "same-origin"}, False),
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_requests_from_other_websites_are_refused(anonymous, method, headers, answered):
    path = "/api/contacts" if method == "GET" else "/api/auth/disconnect"
    assert _is_answered(anonymous, method, path, Host="localhost:8000", **headers) == answered


@pytest.mark.usefixtures("no_login")
@pytest.mark.parametrize("site", ["cross-site", "same-site", "none"])
def test_links_to_the_app_work(anonymous, site):
    assert _is_answered(anonymous, path="/", Sec_Fetch_Site=site, **PAGE_LOAD)
    assert _is_answered(anonymous, path="/static/index.html", Sec_Fetch_Site=site, **PAGE_LOAD)


@pytest.mark.usefixtures("no_login")
def test_other_websites_can_not_send_forms_or_show_the_app_inside_themselves(anonymous):
    cross_site = {"Sec-Fetch-Site": "cross-site", **PAGE_LOAD}
    assert not _is_answered(anonymous, "POST", "/api/auth/disconnect", Origin=OTHER, **cross_site)
    for place in ("iframe", "embed", "object", "image", "empty"):
        assert not _is_answered(anonymous, path="/", **{**cross_site, "Sec-Fetch-Dest": place})


@pytest.mark.usefixtures("no_login")
@pytest.mark.parametrize("sent_from", [{"Sec-Fetch-Site": "same-origin"}, {}], ids=["new browser", "old browser"])
@pytest.mark.parametrize("port", ["", ":8443"])
def test_a_proxy_with_https(anonymous, trust, sent_from, port):
    proxied = {"Host": f"{PROXY}{port}", "Origin": f"https://{PROXY}{port}", "X-Forwarded-Proto": "https", **sent_from}
    assert not _is_answered(anonymous, "POST", "/api/auth/disconnect", **proxied)
    trust(f"localhost,{PROXY}")
    assert _is_answered(anonymous, "POST", "/api/auth/disconnect", **proxied)
    for other_website in ({"Origin": OTHER}, {"Sec-Fetch-Site": "cross-site"}):
        assert not _is_answered(anonymous, "POST", "/api/auth/disconnect", **proxied | other_website)


@pytest.mark.usefixtures("no_login")
@pytest.mark.parametrize(("scheme", "port"), [("https", 443), ("http", 80)])
def test_a_proxy_that_adds_the_usual_port(anonymous, trust, scheme, port):
    trust(PROXY)
    headers = {"Host": f"{PROXY}:{port}", "Origin": f"{scheme}://{PROXY}"}
    assert _is_answered(anonymous, "POST", "/api/auth/disconnect", **headers)


@pytest.mark.usefixtures("no_login")
def test_an_upload_from_another_website_is_refused_before_it_is_sent(anonymous, connect):  # noqa: F811
    connection = connect(anonymous, Origin=OTHER, Sec_Fetch_Site="cross-site", Content_Length=100 * MB)
    assert _status(connection) == 403
    assert get_json(anonymous, "/api/stats")["total_sms"] == 0
    assert import_backup(anonymous, "messages.xml")["sms"] == 11  # the app's own page can


# ---- AI assistants


@pytest.mark.parametrize("headers", [{"Host": "evil.example"}, {"Origin": OTHER}], ids=["address", "website"])
def test_assistants_follow_the_same_rules(live_app, admin, anonymous, monkeypatch, headers):
    token = create_token(admin)
    monkeypatch.setattr(get_settings(), "AUTH_MODE", "NONE")
    assert AiClient(live_app.url, token).records("get_database_stats")[0]["total_sms"] == 0
    for method, path in (("GET", "/mcp/sse/"), ("POST", "/mcp/messages/1")):
        assert not _is_answered(anonymous, method, path, Authorization=f"Bearer {token}", **headers)


# ---- Starting


def test_starting_without_login_logs_a_warning(start):  # noqa: F811
    settings = {"AUTH_MODE": "none", "SECRET_KEY": "", "ADMIN_PASSWORD": "", "TRUSTED_HOSTS": f"localhost,{PROXY}"}
    processes = start(LOG_LEVEL="warning", **settings)
    processes.web_app()
    processes.worker()
    _wait_until(lambda: "TRUSTED_HOSTS" in processes.log)
    assert processes.log.count("[WARNING] app.main: Login is turned off (AUTH_MODE=NONE).") == 1
    assert "Anyone who can reach this app can read and change everything in it." in processes.log
    assert f"(TRUSTED_HOSTS): localhost,{PROXY}" in processes.log
    assert not re.search("password", processes.log, re.IGNORECASE)


def test_starting_with_login_logs_no_warning(start):  # noqa: F811
    processes = start(LOG_LEVEL="warning")
    processes.web_app()
    assert "Login is turned off" not in processes.log


# ---- In a browser


class OtherWebsite(http.server.ThreadingHTTPServer):
    """A website that uses the app at `app_url`, and that sends people back to it at `answer` like Google does."""

    daemon_threads = True

    def __init__(self, app_url):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.app_url = app_url

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            app_url = self.server.app_url
            if self.path == "/agree":
                self.send_response(302)
                self.send_header("Location", f"{app_url}{self.server.answer}")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                f"""<a id="link" href="{app_url}/">Your messages</a> <a id="agree" href="/agree">Agree</a>
                <form id="form" method="post" action="{app_url}/api/auth/disconnect"><button>Win</button></form>
                <iframe src="{app_url}/static/index.html"></iframe>""".encode()
            )

        def log_message(self, *_):
            pass


UPLOAD = """async (url) => {
    const form = new FormData();
    form.append("file", new Blob(['<smses><sms address="+14155550101" date="1" type="1" body="Planted"/></smses>']), "x.xml");
    form.append("file_type", "sms");
    const answer = await fetch(`${url}/api/upload`, { method: "POST", body: form, mode: "no-cors" });
    return answer.type;
}"""


@pytest.fixture
def other_website(live_app):
    with OtherWebsite(live_app.url) as server:
        threading.Thread(target=server.serve_forever, args=[0.05], daemon=True).start()
        yield server
        server.shutdown()


@pytest.mark.parametrize("name", ["localhost", "127.0.0.1"])  # to the browser, the first is a different site
def test_a_website_in_chrome(browser, live_app, anonymous, other_website, google, no_login, name):
    with browser.new_context() as context:
        website = f"http://{name}:{other_website.server_port}/"
        context.route(lambda url: not url.startswith((live_app.url, website)), lambda route: route.abort())
        page = context.new_page()
        answers = []
        page.on("response", lambda answer: answers.append((answer.request.method, answer.url, answer.status)))
        page.goto(website)

        # It can't show the app, send it a file or a form
        assert ("GET", f"{live_app.url}/static/index.html", 403) in answers
        assert page.evaluate(UPLOAD, live_app.url) == "opaque"
        assert ("POST", f"{live_app.url}/api/upload", 403) in answers
        page.locator("#form button").click()
        expect(page.locator("body")).to_contain_text("it seems to come from another website")
        assert get_json(anonymous, "/api/stats")["total_sms"] == 0

        # Its link to the app works, and so does agreeing to let the app use Google Drive
        page.goto(website)
        page.locator("#link").click()
        expect(page.locator("#user-name-display")).to_have_text("admin")
        assert get_json(anonymous, "/api/auth/status")["connected"] is False
        page.goto(live_app.url)
        other_website.answer = answer_from_google(page.evaluate("fetch('/api/auth/login').then(r => r.json())")["url"])
        page.goto(website)
        page.locator("#agree").click()
        expect(page.locator("#user-name-display")).to_have_text("admin")
        assert get_json(anonymous, "/api/auth/status")["connected"] is True
