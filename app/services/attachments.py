"""Decides which message attachments a browser may show, and what they are called when they are saved.

Their types and names come from backups, which can say anything, so neither is passed on as it is.
"""

import mimetypes
import re

# What the page shows inside a conversation, by the type sent to the browser, with the file extension. Everything
# else is only downloaded. That includes SVG, which can contain scripts. Not every browser can show HEIC, 3GPP and AMR.
DISPLAYABLE = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/3gpp": ".3gp",
    "video/3gpp2": ".3g2",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
    "audio/amr": ".amr",
    "audio/amr-wb": ".awb",
    "audio/3gpp": ".3gp",
    "audio/3gpp2": ".3g2",
}

# Python doesn't know all of these, or not on every computer
CARDS_AND_CALENDARS = {
    "text/vcard": ".vcf",
    "text/x-vcard": ".vcf",
    "text/directory": ".vcf",
    "text/calendar": ".ics",
    "text/x-vcalendar": ".vcs",
}

# Other names that phones use for the same types
ALIASES = {
    "image/jpg": "image/jpeg",
    "image/x-ms-bmp": "image/bmp",
    "video/3gp": "video/3gpp",
    "video/x-m4v": "video/mp4",
    "audio/mp3": "audio/mpeg",
    "audio/mpg": "audio/mpeg",
    "audio/mpeg3": "audio/mpeg",
    "audio/x-mp3": "audio/mpeg",
    "audio/x-mpg": "audio/mpeg",
    "audio/x-mpeg": "audio/mpeg",
    "audio/x-mpeg3": "audio/mpeg",
    "audio/m4a": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
    "audio/x-aac": "audio/aac",
    "audio/x-wav": "audio/wav",
    "audio/x-flac": "audio/flac",
}


def _known_type(content_type: str | None) -> str:
    """The type without parameters such as `; name=photo.jpg`, written the usual way."""
    cleaned = (content_type or "").partition(";")[0].strip().lower()
    return ALIASES.get(cleaned, cleaned)


def display_type(content_type: str | None) -> str | None:
    """The type to send to the browser for an attachment it may show, or None for one that is only downloaded."""
    known = _known_type(content_type)
    return known if known in DISPLAYABLE else None


def extension(content_type: str | None) -> str:
    known = _known_type(content_type)
    return (DISPLAYABLE | CARDS_AND_CALENDARS).get(known) or mimetypes.guess_extension(known) or ".bin"


def clean_name(text: str) -> str:
    """Take out what could end up in another folder, hide the real extension or not be allowed in a file name."""
    text = re.sub(r'[\\/:*?"<>|]', "_", re.sub(r"\s", " ", text))
    return "".join(character for character in text if character.isprintable()).strip(" .")


def download_name(name: str | None, content_type: str | None, part_id: int) -> str:
    name = clean_name(name or "")
    if name.lower() in ("", "null"):  # the backup app writes "null" when there is no name
        name = f"attachment_{part_id}"
    stem, own_extension = re.fullmatch(r"(.*?)(\.\w{1,10})?", name).groups()
    return stem[:100] + (own_extension or extension(content_type))
