"""Text from backups, accounts and servers appears on the page exactly as written, never as HTML."""

import csv
import re

import pytest
from playwright.sync_api import expect

from tests.conftest import REPO
from tests.support import ADA, checked, import_record, log_in

# Shown as HTML, this would close the box it is in, run a script and lose most of its characters.
# Dates in a backup are cut off after 64 characters, so it is shorter than that.
MARKUP = """</div><img src=x onerror=alert(1)> "a" 'b' &amp; c"""


def _open(page):
    page.goto("/static/index.html")


def _open_conversation(page):
    _open(page)
    page.locator("#contact-list li[data-address]").click()
    page.locator("#chat-window .message-row").wait_for()  # loading it empties the search box


def _search_everywhere(page, text):
    page.locator("#global-search").fill(text)
    page.locator("#global-search").press("Enter")


def _open_dialog(page, dialog):
    """Bootstrap, which opens dialogs, is out of reach here. This is how it tells the page to fill one in."""
    _open(page)
    page.locator(dialog).dispatch_event("show.bs.modal")


def _answer(page, path, data, status=200):
    """Answer a request in place of the app, for text that only an outside service could send."""
    page.route(f"**{path}", lambda route: route.fulfill(json=data, status=status))


@pytest.fixture
def markup_backup(admin):
    text = {"readable_date": MARKUP, "contact_name": MARKUP}
    import_record(admin, "sms", address=ADA, date="1710504000000", type="1", body=MARKUP, **text)
    import_record(admin, "call", number=ADA, date="1710504000000", type="1", duration="5", **text)


@pytest.mark.usefixtures("markup_backup")
def test_search_results(page):
    _open(page)
    _search_everywhere(page, "<img")

    result = page.locator("#chat-window .card")
    expect(page.locator("#chat-window h5")).to_have_text('Global Search Results: "<img"')
    expect(result.locator("strong")).to_have_text(f"{MARKUP} ({ADA})")
    expect(result.locator("strong + small")).to_have_text(MARKUP)
    expect(result.locator(".message-bubble")).to_have_text(MARKUP)


def test_search_without_results(page):
    _open(page)
    _search_everywhere(page, MARKUP)
    expect(page.locator("#chat-window")).to_have_text(f'No messages found matching "{MARKUP}"')


@pytest.mark.parametrize("action", ["click", "Enter", "Space"])
@pytest.mark.usefixtures("markup_backup")
def test_a_search_result_opens_its_conversation(page, action):
    _open(page)
    _search_everywhere(page, "<img")
    result = page.locator("#chat-window .card")
    result.click() if action == "click" else result.press(action)
    expect(page.locator("#chat-window .message-row .message-bubble")).to_have_class(re.compile("highlight-pulse"))


def test_a_search_result_can_have_any_address(page):
    """Backups can have names for addresses, although importing turns them into numbers today (#59)."""
    address = "Bob's \"Pizza\" <b>&"
    message = {"id": 1, "source": "sms", "type": 1, "status": "Received", "body": "Hello", "date_ms": 1}
    _answer(page, "/api/search/global?*", [message | {"normalized_address": address}])
    _open(page)
    _search_everywhere(page, "Hello")

    result = page.locator("#chat-window .card")
    expect(result.locator("strong")).to_have_text(address)
    with page.expect_response("**/api/conversations/*") as conversation:
        result.click()
    assert conversation.value.url.endswith("/Bob's%20%22Pizza%22%20%3Cb%3E%26?")


@pytest.mark.usefixtures("markup_backup")
def test_contacts_conversation_and_call_log(page):
    _open_conversation(page)
    expect(page.locator(".contact-name")).to_have_text(MARKUP)
    expect(page.locator(".message-bubble > div").first).to_have_text(MARKUP)
    expect(page.locator(".call-item")).to_have_text(f"Incoming{MARKUP}5s")


@pytest.mark.parametrize("text", ["javascript:alert(1)", "https://example.com/?a=1&b=2"])
def test_an_address_in_a_message_is_not_a_link(page, admin, text):
    import_record(admin, "sms", address=ADA, date="1710504000000", type="1", body=text)
    _open_conversation(page)
    expect(page.locator(".message-bubble > div").first).to_have_text(text)
    expect(page.locator("#chat-window a")).to_have_count(0)


@pytest.mark.parametrize("search", ["<B", "a", "&", "&lt;", '"c"', "'", "*.*", "(", r"\d+", "$&", "[x]"])
def test_search_highlighting(page, admin, search):
    body = r"""If (a<b && b>"c") say '*.*' &lt; \d+ $& [x] <b>end</b>"""
    import_record(admin, "sms", address=ADA, date="1710504000000", type="1", body=body)
    found = re.findall(re.escape(search), body, re.IGNORECASE)
    _open_conversation(page)
    page.locator("#toggle-search").click()
    page.locator("#conversation-search").fill(search)
    expect(page.locator(".message-bubble mark")).to_have_text(found)
    expect(page.locator(".message-bubble > div").first).to_have_text(body)

    _search_everywhere(page, search)
    expect(page.locator(".card .message-bubble mark")).to_have_text(found)
    expect(page.locator(".card .message-bubble")).to_have_text(body)


def test_highlighting_a_very_long_message(page, admin):
    """The browser refuses a call with this many arguments, so the matches can't all be added in one."""
    length = 150_000
    import_record(admin, "sms", address=ADA, date="1710504000000", type="1", body="a" * length)
    _open_conversation(page)
    page.locator("#toggle-search").click()
    page.locator("#conversation-search").fill("a")
    expect(page.locator(".message-bubble mark")).to_have_count(length)

    _search_everywhere(page, "a")
    expect(page.locator(".card .message-bubble mark")).to_have_count(length)


def test_user_management(page, admin):
    account = {"username": MARKUP, "password": "made-up-password", "role": MARKUP}
    checked(admin.post("/api/user/create", json=account))
    _open_dialog(page, "#userManagementModal")

    expect(page.locator(".user-name")).to_have_text(["admin", MARKUP])
    expect(page.locator(".user-role")).to_have_text(["admin", MARKUP])

    page.on("dialog", lambda dialog: dialog.accept())
    delete = page.locator(".btn-delete-user").last
    expect(delete).to_have_attribute("aria-label", f"Delete user {MARKUP}")
    delete.click()
    expect(page.locator(".user-name")).to_have_text(["admin"])


def test_own_username(page, live_app, admin, new_client):
    account = {"username": MARKUP, "password": "made-up-password"}
    checked(admin.post("/api/user/create", json=account))
    user = new_client()
    checked(log_in(user, *account.values()))
    page.context.add_cookies([{"name": "access_token", "value": user.cookies["access_token"], "url": live_app.url}])
    _open(page)
    expect(page.locator("#user-name-display")).to_have_text(MARKUP)


def test_token_list(page, admin):
    checked(admin.post("/api/user/tokens", json={"description": MARKUP, "is_global": True}))
    _open_dialog(page, "#tokensModal")

    token = page.locator("#tokens-list li")
    expect(token.locator(".badge")).to_have_text("Global")
    expect(token.locator(".badge + div")).to_have_text(MARKUP)

    page.on("dialog", lambda dialog: dialog.accept())
    token.locator("button").click()
    expect(token).to_have_text("No API tokens generated yet.")


def test_drive_folders(page):
    _answer(page, "/api/auth/status", {"connected": True})
    _answer(page, "/api/gdrive/folders", [{"id": MARKUP, "name": MARKUP}])
    _open_dialog(page, "#settingsModal")
    expect(page.locator("#gdrive-folder-select option")).to_have_text(["-- Select Folder --", MARKUP])


def test_sync_error(page):
    _answer(page, "/api/sync/status", {"status": "error", "error": MARKUP})
    _open(page)
    expect(page.locator("#sync-text")).to_have_text(f"Sync error: {MARKUP}")


def test_notification_error(page):
    _answer(page, "/api/gdrive/test-notification", {"detail": MARKUP}, status=400)
    _open(page)
    page.locator("#notification-urls").fill("json://localhost")
    page.locator("#btn-test-notification").click()
    expect(page.locator("#notification-test-result")).to_have_text(MARKUP)


@pytest.mark.usefixtures("markup_backup")
def test_csv_export(page):
    _open_conversation(page)
    with page.expect_download() as download:
        page.locator("#export-csv").click()
    with open(download.value.path(), encoding="utf-16", newline="") as file:
        _, row = csv.reader(file, delimiter="\t")
    assert row == [MARKUP, f"'{ADA}", MARKUP, "Received", "SMS", MARKUP]


def test_html_in_the_script_is_fixed_text():
    """Anything that changes is shown with the script's `make`, so forgetting to escape it is not possible."""
    script = (REPO / "app/static/script.js").read_text(encoding="utf-8")
    fixed = r"""'[^'\n]*';|`[^`$]*`;|originalBtnText;"""  # the last one puts back a button's own label
    assert re.findall(rf"(?:inner|outer)HTML\s*\+?[=:](?!\s*(?:{fixed})).*", script) == []
    assert not re.search(r"insertAdjacentHTML|document\.write|createContextualFragment|\son\w+=[\"']", script)
