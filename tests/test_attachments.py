"""Common photos, videos and audio show in a conversation. Any other attachment is only ever downloaded.

The types and names of attachments come from backups, which anyone can write by hand.
"""

import base64
import io
import wave
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import unquote

import pytest
from playwright.sync_api import Error, expect
from sqlalchemy import update

from app.core.database import engine
from app.models.mms import MMSPart

from tests.support import ADA, BACKUPS, checked, get_json

PNG = base64.b64decode(ET.parse(BACKUPS / "messages.xml").find(".//part[@name='view.png']").get("data"))
SCRIPT = "document.documentElement.dataset.ran = 'yes'"
HTML = f"<!DOCTYPE html><title>Made up</title><script>{SCRIPT}</script>".encode()
SVG = f'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"><script>{SCRIPT}</script></svg>'.encode()
# One second of plain green
VIDEO = base64.b64decode(
    "GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibUKHgQJChYECGFOAZwEAAAAAAAHEEU2bdLpNu4tTq4QVSalmU6yBoU27i1OrhBZUrmtTrIHGTbuM"
    "U6uEElTDZ1OsggETTbuMU6uEHFO7a1OsggGu7AEAAAAAAABZAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAVSalmoCrXsYMPQkBNgIRMYXZmV0GETGF2ZkSJiECPQAAA"
    "AAAAFlSua8iuAQAAAAAAAD/XgQFzxYgAAAAAAAAAAZyBACK1nIN1bmSIgQCGhVZfVlA4g4EBI+ODhDuaygDgkLCBELqBEJqBAlWwhFW5gQESVMNn"
    "0HNzzWPAi2PFiAAAAAAAAAABZ8iYRaOHRU5DT0RFUkSHi0xhdmMgbGlidnB4Z8ihRaOIRFVSQVRJT05Eh5MwMDowMDowMS4wMDAwMDAwMDAAH0O2"
    "dcHngQCjvIEAAIDwAgCdASoQABAAAEcIhYWImYSIAgICdaoD+AP6Ag1NtgD+/W7z/+HH1GFB/4cp/9JUuIqq/9IAABxTu2uRu4+zgQC3iveBAfGC"
    "AWjwgQM="
)

# The type in the backup, and the type the browser should get
SHOWN = {
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "IMAGE/PNG": "image/png",
    " image/gif ": "image/gif",
    "image/webp; name=a.webp": "image/webp",
    "image/png\r\n": "image/png",
    "image/heic": "image/heic",
    "video/mp4": "video/mp4",
    "video/3gpp": "video/3gpp",
    "Video/QuickTime": "video/quicktime",
    "audio/mpeg": "audio/mpeg",
    "audio/amr": "audio/amr",
    'audio/ogg; codecs="opus"': "audio/ogg",
}
DOWNLOADED = [
    None,
    "",
    " ",
    "null",
    "text/html",
    "TEXT/HTML; charset=utf-8",
    "application/xhtml+xml",
    "image/svg+xml",
    "Image/SVG+XML",
    "application/pdf",
    "application/octet-stream",
    "image",
    "image/",
    "image/*",
    "image/png, text/html",
    "image/png\r\nX-Made-Up: 1",
    "text/html\nContent-Disposition: inline",
    "\n",
    "text/html\N{FULLWIDTH SEMICOLON}",
    "🌮/image/png",
    "x" * 100_000,
]


def _import(client, *parts, **message):
    """Import a message with these attachments, each a dict with its `type`, `name` and `data`."""
    backup = ET.Element("smses")
    message = {"address": ADA, "date": "1710504000000", "msg_box": "1", "readable_date": "Mar 15, 2024 12:00:00 PM"} | message
    group = ET.SubElement(ET.SubElement(backup, "mms", message), "parts")
    for part in parts:
        data = base64.b64encode(part.get("data", PNG)).decode()
        attributes = {"ct": part.get("type"), "name": part.get("name"), "data": data}
        ET.SubElement(group, "part", {name: value for name, value in attributes.items() if value is not None})
    files = {"file": ("made-up.xml", ET.tostring(backup), "text/xml")}
    assert checked(client.post("/api/upload", files=files, data={"file_type": "sms"})).json()["mms"] == 1


def _attachments(client):
    """The attachments that the page is told about, each with its address."""
    (message,) = get_json(client, f"/api/conversations/{ADA}")
    parts = sorted(message["media_parts"], key=lambda part: part["id"])
    return [part | {"url": f"/api/mms/{message['id']}/media/{part['id']}"} for part in parts]


@pytest.fixture
def stored(live_app, admin):
    """Call it to store an attachment with exactly this type, as an earlier version may have, and get it back.

    Importing leaves out some of them today, such as contact cards (#61).
    """

    async def change_type(content_type):
        async with engine.begin() as connection:
            await connection.execute(update(MMSPart).values(content_type=content_type))

    def store(content_type, **part):
        _import(admin, {"type": "image/png"} | part)
        live_app.run(change_type(content_type))
        (attachment,) = _attachments(admin)
        return attachment

    return store


def _expect_download(response, name=None):
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    kind, _, encoded = response.headers["content-disposition"].partition("; filename*=utf-8''")
    assert kind == "attachment" and encoded.isascii()
    if name:
        assert unquote(encoded) == name


@pytest.mark.parametrize("content_type", SHOWN, ids=repr)
def test_common_types_are_shown(admin, stored, content_type):
    attachment = stored(content_type)
    assert attachment["display_type"] == SHOWN[content_type]

    response = checked(admin.get(attachment["url"]))
    assert response.headers["content-type"] == SHOWN[content_type]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-disposition" not in response.headers
    assert response.content == PNG


@pytest.mark.parametrize("content_type", DOWNLOADED[1:], ids=lambda content_type: repr(content_type[:40]))
def test_other_types_are_downloaded(admin, stored, content_type):
    attachment = stored(content_type, data=HTML)
    assert attachment["display_type"] is None

    response = admin.get(attachment["url"])
    _expect_download(response)
    assert "x-made-up" not in response.headers
    assert response.content == HTML


def test_odd_types_can_be_imported(admin):
    """Except for text, which is not kept as an attachment."""
    kept = [*SHOWN, *(kind for kind in DOWNLOADED if not (kind or "").startswith("text/"))]
    _import(admin, *({"type": content_type} for content_type in kept))

    attachments = _attachments(admin)
    assert [part["display_type"] for part in attachments] == [SHOWN.get(content_type) for content_type in kept]
    for part in attachments:
        response = checked(admin.get(part["url"]))
        assert response.headers["content-type"] == (part["display_type"] or "application/octet-stream")


@pytest.mark.parametrize(
    ("name", "content_type", "expected"),
    [
        ("Menu.pdf", "application/pdf", "Menu.pdf"),
        ("Crème brûlée 🌮.pdf", "application/pdf", "Crème brûlée 🌮.pdf"),
        ("menu", "application/pdf", "menu.pdf"),
        ("menu", "made/up", "menu.bin"),
        ("St. Mary's list", "application/pdf", "St. Mary's list.pdf"),
        (None, "application/pdf", "attachment_{id}.pdf"),
        ("null", "", "attachment_{id}.bin"),
        (" .. ", "", "attachment_{id}.bin"),
        ("../../etc/passwd.txt", "", "_.._etc_passwd.txt"),
        ("C:\\Windows\\a.txt", "", "C__Windows_a.txt"),
        ('a.txt"; filename="b.html', "", "a.txt_; filename=_b.html"),
        ("a\r\nSet-Cookie: b=c\r\n\r\n.txt", "", "a  Set-Cookie_ b=c    .txt"),
        ("harmless\N{RIGHT-TO-LEFT OVERRIDE}fdp.exe", "", "harmlessfdp.exe"),
        ("long" * 50_000 + ".pdf", "", "long" * 25 + ".pdf"),
    ],
    ids=lambda value: repr(value)[:40],
)
def test_file_names(admin, name, content_type, expected):
    _import(admin, {"type": content_type, "name": name})
    (attachment,) = _attachments(admin)
    response = admin.get(attachment["url"])
    _expect_download(response, expected.format(id=attachment["id"]))
    assert "set-cookie" not in response.headers


def test_media_export(admin):
    """Its files get their extension from the type and the rest of their name from the date, which can be anything too."""
    extensions = {
        "image/jpeg": ".jpg",
        "image/jpg; name=a": ".jpg",
        "IMAGE/WEBP": ".webp",
        "audio/amr": ".amr",
        "application/pdf": ".pdf",
        "image/svg+xml": ".svg",
        "image/png\r\nX-Made-Up: 1": ".bin",
        "🌮": ".bin",
        "": ".bin",
        None: ".bin",
    }
    _import(admin, *({"type": content_type, "data": repr(content_type).encode()} for content_type in extensions))
    ids = [part["id"] for part in _attachments(admin)]
    _import(admin, {"type": "image/png"}, date="1710504000001", readable_date='..\\..\\a/"b"\n')

    response = checked(admin.get(f"/api/export/media/{ADA}"))
    with zipfile.ZipFile(io.BytesIO(response.content)) as export:
        files = {name: export.read(name) for name in export.namelist()}

    expected = {
        f"Mar_15,_2024_12-00-00_PM_{part_id}{extension}": repr(content_type).encode()
        for part_id, (content_type, extension) in zip(ids, extensions.items(), strict=True)
    }
    assert files == expected | {f"_.._a-_b__{ids[-1] + 1}.png": PNG}


def _sound():
    with io.BytesIO() as file:
        with wave.open(file, "wb") as sound:
            sound.setparams((1, 1, 8000, 8000, "NONE", "made up"))
            sound.writeframes(bytes(8000))
        return file.getvalue()


def _open_attachments(page, count):
    page.goto("/static/index.html")
    page.locator("#contact-list li[data-address]").click()
    page.get_by_role("button", name=f"Load {count} Attachment(s)").click()
    return page.locator("#chat-window .message-media-container")


def test_photos_videos_and_audio_in_a_conversation(page, admin):
    _import(
        admin,
        {"type": "image/png"},
        {"type": " IMAGE/JPG; name=a.jpg"},
        {"type": "video/webm", "data": VIDEO},
        {"type": "audio/x-wav", "data": _sound()},
    )
    media = _open_attachments(page, 4)
    expect(media.locator("img")).to_have_count(2)
    expect(media.locator("a")).to_have_count(0)
    for image in media.locator("img").all():
        page.wait_for_function("image => image.naturalWidth === 8", arg=image.element_handle())
    for player in (media.locator("video"), media.locator("audio")):
        page.wait_for_function("player => player.readyState >= 2", arg=player.element_handle())

    media.locator("img").first.click()
    page.wait_for_function("document.querySelector('#lightbox-content').naturalWidth === 8")


@pytest.mark.parametrize(
    ("content_type", "data"),
    [("text/html", HTML), ("", HTML), ("made/up", HTML), ("image/svg+xml", SVG), ("application/xhtml+xml", HTML)],
    ids=["html", "missing", "unknown", "svg", "xhtml"],
)
def test_other_attachments_never_open_as_a_page(page, stored, content_type, data):
    attachment = stored(content_type, data=data, name="made-up.html")
    link = _open_attachments(page, 1).locator("a")
    expect(link).to_have_text(f"Download attachment ({content_type})" if content_type else "Download attachment")

    address = page.url
    with page.expect_download() as download:
        link.click()
    assert download.value.suggested_filename == "made-up.html"
    assert Path(download.value.path()).read_bytes() == data

    # Without the page, for example from the browser's history
    with page.expect_download(), pytest.raises(Error, match="Download is starting"):
        page.goto(attachment["url"])
    assert page.url == address
    assert len(page.context.pages) == 1


def test_a_photo_opened_by_its_address_cannot_run_scripts(page, stored):
    attachment = stored("image/png", data=HTML)
    policy = page.goto(attachment["url"]).headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert page.evaluate("document.documentElement.dataset.ran") is None
