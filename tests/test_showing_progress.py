"""The page shows how far an upload or a sync is, and what happens if there already is one."""

import asyncio

import pytest
from playwright.sync_api import expect

from app.services.pipeline import Progress

LAST_SYNC = {"status": "success", "timestamp": "2024-01-01T12:00:00Z", "error": None, "stats": {"sms": 3}}
NEVER = {"status": "never", "timestamp": None, "error": None, "stats": {}}
BUSY = "Another import of your messages is still running. Try again when it has finished."


def _running(**stats):
    return {"status": "running", "timestamp": "2024-01-02T12:00:00Z", "error": None, "stats": stats}


class App:
    """The app's answers to the page. The real one is only asked for contacts and conversations."""

    def __init__(self, page):
        self.status, self.uploads, self.refreshes, self.alerts = LAST_SYNC, [], 0, []
        self._page = page
        page.clock.install()
        page.on("dialog", lambda dialog: (self.alerts.append(dialog.message), dialog.accept()))
        page.on("request", self._count)
        page.route("**/api/sync/status", lambda route: route.fulfill(json=self.status) if self.status else route.abort())
        page.route("**/api/upload", self.uploads.append)

    def _count(self, request):
        self.refreshes += "/api/contacts" in request.url

    def open(self):
        with self._page.expect_response("**/api/contacts?*"):
            self._page.goto("/static/index.html")
        self.refreshes = 0

    def upload(self):
        file = {"name": "messages.xml", "mimeType": "text/xml", "buffer": b"<smses />"}
        self._page.locator("#xml-upload-input").set_input_files(file)

    def wait_for_upload(self):
        self._wait_until(lambda: self.uploads)
        return self.uploads[0]

    def wait_for_refresh(self):
        self._wait_until(lambda: self.refreshes)
        assert self.refreshes == 1

    def show(self, status, text, percentage=None):
        """The page asks for the status every two seconds."""
        self.status = status
        with self._page.expect_response("**/api/sync/status"):
            self._page.clock.run_for(2000)
        expect(self._page.locator("#sync-text")).to_have_text(text)
        bar = self._page.locator("#sync-progress-bar")
        if percentage is not None:
            assert bar.evaluate("bar => bar.style.width") == f"{percentage}%"

    def _wait_until(self, condition):
        for _ in range(1000):
            if condition():
                return
            self._page.wait_for_timeout(10)
        raise AssertionError("it didn't happen")


@pytest.fixture
def app(page):
    return App(page)


def _bar_is_shown(page):
    return "d-none" not in page.locator("#sync-progress-container").get_attribute("class")


def test_an_upload(page, app):
    app.open()
    last_sync = page.locator("#sync-text").inner_text()
    assert last_sync.startswith("Last synced: ")
    app.upload()
    upload = app.wait_for_upload()
    app.show(_running(uploading=40), "Uploading (40%)...", 40)
    app.show(NEVER, "Uploading (40%)...", 40)  # from a copy of the app that doesn't know about it
    app.show(_running(processing="SMS/MMS", processed=0), "Processing SMS/MMS (0%)...", 0)
    app.show(_running(processing="SMS/MMS", processed=70), "Processing SMS/MMS (70%)...", 70)
    assert _bar_is_shown(page)

    app.status = LAST_SYNC
    upload.fulfill(json={"message": "SMS/MMS ingested successfully", "sms": 1, "mms": 2})
    expect(page.locator("#sync-text")).to_have_text(last_sync)
    expect(page.locator("#sync-stats")).to_have_text("(3 SMS)")
    assert not _bar_is_shown(page)
    app.wait_for_refresh()
    assert app.alerts == ["Upload complete! SMS/MMS ingested successfully"]
    expect(page.locator("#manual-upload-btn")).to_be_enabled()


def test_a_sync(page, app):
    page.route("**/api/sync", lambda route: route.fulfill(json={}))
    app.open()
    page.locator("#sync-btn").click()
    app.show(_running(progress=30, progress_type="SMS"), "Downloading SMS (30%)...", 30)
    app.show(_running(processing="Calls", processed=50), "Processing Calls (50%)...", 50)
    several = {"backup": 2, "backups": 5}
    app.show(_running(progress=30, progress_type="SMS", **several), "Downloading SMS (backup 2 of 5, 30%)...", 30)
    app.show(_running(processing="Calls", processed=50, **several), "Processing Calls (backup 2 of 5, 50%)...", 50)
    app.show(LAST_SYNC, "Sync Complete!", 100)
    app.wait_for_refresh()
    assert app.alerts == []


@pytest.mark.parametrize("status", ["success", "error"])
def test_files_that_were_skipped(page, app, status):
    skipped = "Skipped, because it isn't an XML backup: sms <img src=x>.zip"
    app.status = LAST_SYNC | {"status": status, "stats": {"sms": 3, "skipped": skipped}}
    app.open()
    expect(page.locator("#sync-stats")).to_have_text(f"(3 SMS) {skipped}")  # the name is only text


def test_an_upload_during_another_import_is_not_sent(page, app):
    app.open()
    app.status = _running(processing="SMS/MMS", processed=10)
    app.upload()
    app.show(_running(processing="SMS/MMS", processed=20), "Processing SMS/MMS (20%)...", 20)
    assert (app.uploads, app.alerts) == ([], [f"Upload failed: {BUSY}"])
    expect(page.locator("#manual-upload-btn")).to_be_enabled()
    app.show(LAST_SYNC, "Sync Complete!")
    app.wait_for_refresh()


@pytest.mark.parametrize("button", ["upload", "sync"])
def test_an_import_that_the_server_refuses(page, app, button):
    """Another one can begin just after the page has asked. How that one ends is no news about this one."""
    app.open()
    refusal = {"status": 409, "json": {"detail": BUSY}}
    if button == "upload":
        app.upload()
        app.wait_for_upload().fulfill(**refusal)
    else:
        page.route("**/api/sync", lambda route: route.fulfill(**refusal))
        page.locator("#sync-btn").click()
    app.show(_running(progress=30, progress_type="SMS"), "Downloading SMS (30%)...", 30)
    app.show(LAST_SYNC | {"status": "error", "error": "Made-up error"}, "Sync error: Made-up error")
    app.wait_for_refresh()
    assert app.alerts == [f"{button.capitalize()} failed: {BUSY}"]
    expect(page.locator("#sync-btn")).to_be_enabled()
    expect(page.locator("#manual-upload-btn")).to_be_enabled()


@pytest.mark.parametrize("lost", ["connection", "proxy"])
def test_an_upload_that_goes_on_without_an_answer(page, app, lost):
    """A proxy in front of the app may not wait until a large file has been imported."""
    app.open()
    app.upload()
    upload = app.wait_for_upload()
    app.show(_running(processing="SMS/MMS", processed=20), "Processing SMS/MMS (20%)...", 20)
    upload.abort() if lost == "connection" else upload.fulfill(status=504, body="<h1>Gateway Time-out</h1>")
    app.show(_running(processing="SMS/MMS", processed=60), "Processing SMS/MMS (60%)...", 60)
    (message,) = app.alerts
    assert message.startswith("The connection ended early, but an import is still running.")
    app.show(LAST_SYNC, "Sync Complete!")
    app.wait_for_refresh()


def test_an_upload_that_fails(page, app):
    app.open()
    app.upload()
    app.wait_for_upload().fulfill(status=500, json={"detail": "The file is damaged."})
    app.wait_for_refresh()  # because the first part of the file may have been added
    assert app.alerts == ["Upload failed: The file is damaged."]


def test_an_upload_that_ends_because_the_app_restarts(page, app):
    app.open()
    last_sync = page.locator("#sync-text").inner_text()
    app.upload()
    upload = app.wait_for_upload()
    app.show(_running(processing="SMS/MMS", processed=20), "Processing SMS/MMS (20%)...", 20)
    app.status = None
    upload.abort()
    expect(page.locator("#manual-upload-btn")).to_be_enabled()
    page.clock.run_for(4000)
    app.show(LAST_SYNC, last_sync)
    assert app.alerts == ["Upload failed: Failed to fetch"]


def test_a_page_that_is_opened_during_an_import(page, app):
    app.status = _running(uploading=10)
    app.open()
    expect(page.locator("#sync-text")).to_have_text("Uploading (10%)...")
    app.show(_running(uploading=20), "Uploading (20%)...", 20)
    app.show(LAST_SYNC, "Sync Complete!")
    app.wait_for_refresh()


def test_the_saved_step_is_never_an_older_one(live_app):
    """Other copies of the app show what is saved. The end of a download can still be on its way there."""
    saved = []

    async def begin_a_step_during_a_slow_save():
        slow = asyncio.Event()

        async def save(stats):
            stats = dict(stats)
            if stats == {"progress": 100}:
                await slow.wait()
            saved.append(stats)

        progress = Progress(save)
        download = asyncio.create_task(progress.show(progress=100))
        await asyncio.sleep(0)
        importing = asyncio.create_task(progress.show(processed=0))
        await asyncio.sleep(0)
        slow.set()
        await asyncio.gather(download, importing)

    live_app.run(begin_a_step_during_a_slow_save())
    assert saved == [{"progress": 100}, {"processed": 0}]
