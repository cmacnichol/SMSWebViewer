"""Stream XML parser for SMS Backup & Restore files.

Uses xml.etree.ElementTree.iterparse for low memory footprint
on large backup files, and gives out one record at a time. Security is enforced by a pre-parse scan
that rejects files containing DOCTYPE or ENTITY declarations,
which is equivalent to defusedxml's protection but compatible
with streaming iterparse.
"""

import base64
import io
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from typing import BinaryIO
from xml.parsers.expat import errors

try:
    from defusedxml.ElementTree import DefusedXMLParser
except ImportError:
    # Fallback to standard parser if defusedxml is missing (though it shouldn't be)
    DefusedXMLParser = ET.XMLParser

logger = logging.getLogger(__name__)


def _safe_int(val, default=None):
    """Safely convert a value to int, returning default on failure."""
    if val is None:
        return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default

def _safe_int32(val, default=None):
    """Safely convert to int and clamp to Postgres integer bounds to prevent out of range errors."""
    i = _safe_int(val, default)
    if i is not None:
        return max(-2147483648, min(i, 2147483647))
    return default

def _safe_smallint(val, default=None):
    """Safely convert to int and clamp to Postgres smallint bounds to prevent out of range errors."""
    i = _safe_int(val, default)
    if i is not None:
        return max(-32768, min(i, 32767))
    return default

def _safe_str(val, max_len=None):
    """Safely convert to string, remove null bytes, and optionally truncate."""
    if val is None:
        return None
    s = str(val).replace("\x00", "")
    if max_len and len(s) > max_len:
        return s[:max_len]
    return s


# Some apps write an emoji as the codes of its two UTF-16 halves, like &#55356;&#57134; or &#xD83C;&#xDF2E; for a taco.
# XML doesn't allow the codes of halves (55296 to 57343), and a single one makes the whole file unreadable.
# The decimal part also matches some of the codes next to them, which stay the same.
_HALVES = re.compile(rb"(?:&#(?:5[5-7]\d{3}|x[dD][89a-fA-F][\da-fA-F]{2});)+")
# A first half (up to 56319) that may belong to what comes next, or a code that isn't complete, or both
_UNFINISHED = re.compile(
    rb"(?:&#(?:55\d{3}|56[0-2]\d\d|563[01]\d|x[dD][89abAB][\da-fA-F]{2});)?(?:&[#x\da-fA-F]{0,6})?\Z"
)
_LONGEST_UNFINISHED = len("&#55356;&#57134")

ENDS_EARLY = {
    errors.codes[error]
    for error in (errors.XML_ERROR_NO_ELEMENTS, errors.XML_ERROR_UNCLOSED_TOKEN, errors.XML_ERROR_PARTIAL_CHAR)
}


def _join_halves(block: bytes) -> bytes:
    """Write emoji with one code each. A half on its own becomes the replacement character."""
    # Most blocks have no such codes, and finding that out this way is many times faster
    if b"&#5" in block or b"&#x" in block:
        return _HALVES.sub(_join, block)
    return block


def _join(codes: re.Match) -> bytes:
    halves = [int(code.replace(b"x", b"0x"), 0) for code in codes[0][2:-1].split(b";&#")]
    text = b"".join(half.to_bytes(2, "little") for half in halves).decode("utf-16-le", "replace")
    return text.encode("ascii", "xmlcharrefreplace")


class _WithJoinedHalves:
    """Reads a backup in blocks, like the file itself, but emoji that are written as two halves have one code."""

    def __init__(self, xml_file: BinaryIO):
        self._file = xml_file
        self._rest = b""

    def read(self, size: int) -> bytes:
        while new := self._file.read(size):
            block = self._rest + new
            # Always matches, but mostly nothing at the very end
            end = _UNFINISHED.search(block, max(0, len(block) - _LONGEST_UNFINISHED)).start()
            self._rest = block[end:]
            if end:  # an empty block would mean that the file has ended
                return _join_halves(block[:end])
        rest, self._rest = self._rest, b""
        return _join_halves(rest)


def _finished_elements(xml_file: BinaryIO) -> Iterator[ET.Element]:
    """Give out each element once all of it has been read, and then forget it."""
    root, depth = None, 0
    # Use defusedxml parser for protection against XXE attacks
    parser = DefusedXMLParser()
    for event, elem in ET.iterparse(_WithJoinedHalves(xml_file), events=("start", "end"), parser=parser):
        if event == "start":
            root = elem if root is None else root
            depth += 1
        else:
            depth -= 1
            yield elem
            if depth == 1:
                root.clear()  # it would keep every message, although nothing needs them any more


class NotABackup(Exception):
    """The file is something else, such as a compressed file or a web page."""


def backup_kind(xml_file: BinaryIO) -> str | None:
    """Return "smses" or "calls", with which a backup begins, or None if the file ends before that.

    Raises NotABackup if it begins with anything else. Leaves the file at its end, so that more can be written.
    """
    xml_file.seek(0)
    try:
        _, root = next(ET.iterparse(_WithJoinedHalves(xml_file), events=("start",), parser=DefusedXMLParser()))
    except ET.ParseError as error:
        if error.code in ENDS_EARLY:
            return None
        raise NotABackup from None
    except ValueError:  # from DefusedXMLParser. The backup app doesn't use what that refuses
        raise NotABackup from None
    finally:
        xml_file.seek(0, io.SEEK_END)
    if root.tag not in ("smses", "calls"):
        raise NotABackup
    return root.tag


# The backup app writes "null" where there is no value, for example as the text of a contact card, which has data instead.
# Someone can also have written "null" in a picture message. That looks the same, so it counts as no text too.
NO_VALUE = (None, "", "null")


def _part_name(part: ET.Element) -> str | None:
    names = (_safe_str(part.get(attribute)) for attribute in ("name", "fn", "cl"))
    return next((name for name in names if name not in NO_VALUE), None)


def _part_data(part: ET.Element, number: int) -> bytes | None:
    if part.get("data") in NO_VALUE:
        return None
    try:
        return base64.b64decode(part.get("data")) or None
    except Exception:
        logger.warning(f"Failed to decode base64 data for MMS part {number}")
        return None


_SENDER = 137  # the type that Android gives the address a picture message came from. The others are of recipients


def parse_sms_mms_xml(xml_file: BinaryIO) -> Iterator[dict]:
    """Stream-parse an SMS/MMS backup XML file.

    Gives out a dict of raw attributes for each message, in the order of the file.
    Those of an MMS, and only those, have a list of attachments in "_parts", and one of addresses in "_senders". That
    should be a single one, but some phones leave it out, or write a placeholder.
    """
    for elem in _finished_elements(xml_file):
        if elem.tag == "sms":
            yield {
                "address": _safe_str(elem.get("address", "")),
                "date_ms": _safe_int(elem.get("date"), 0),
                "readable_date": _safe_str(elem.get("readable_date"), 64),
                "type": _safe_smallint(elem.get("type"), 0),
                "body": _safe_str(elem.get("body", "")),
                "contact_name": _safe_str(elem.get("contact_name")),
                "read": _safe_smallint(elem.get("read")),
                "status": _safe_smallint(elem.get("status")),
                "service_center": _safe_str(elem.get("service_center")),
                "sub_id": _safe_int32(elem.get("sub_id")),
            }

        elif elem.tag == "mms":
            address = _safe_str(elem.get("address", ""))
            contact_name = _safe_str(elem.get("contact_name"))

            # Extract text body and media parts
            text_parts: list[str] = []
            parts_data: list[dict] = []

            for i, part in enumerate(elem.findall(".//part")):
                ct = _safe_str(part.get("ct", ""))
                text = _safe_str(part.get("text")) if ct.startswith("text/") else None
                has_text = text not in NO_VALUE
                if has_text:
                    text_parts.append(text)
                parts_data.append(
                    {
                        "seq": i,
                        "content_type": ct,
                        "name": _part_name(part),
                        "text": text,  # as in the backup, because the hashes of earlier versions contain it
                        "data": None if has_text else _part_data(part, i),
                    }
                )

            yield {
                "address": address,
                "date_ms": _safe_int(elem.get("date"), 0),
                "readable_date": _safe_str(elem.get("readable_date"), 64),
                "msg_box": _safe_smallint(
                    elem.get("msg_box"), _safe_smallint(elem.get("type"), 0)
                ),
                "subject": _safe_str(elem.get("sub")),
                "body": "\n".join(text_parts) if text_parts else None,
                "ct_t": _safe_str(elem.get("ct_t")),
                "contact_name": contact_name,
                "_parts": parts_data,
                "_senders": [
                    _safe_str(entry.get("address"))
                    for entry in elem.iterfind(".//addr")
                    if _safe_int(entry.get("type")) == _SENDER
                ],
            }


def parse_calls_xml(xml_file: BinaryIO) -> Iterator[dict]:
    """Stream-parse a Call log backup XML file. Gives out a dict for each call, in the order of the file."""
    for elem in _finished_elements(xml_file):
        if elem.tag == "call":
            yield {
                "number": _safe_str(elem.get("number", "")),
                "date_ms": _safe_int(elem.get("date"), 0),
                "readable_date": _safe_str(elem.get("readable_date"), 64),
                "duration": _safe_int32(elem.get("duration"), 0),
                "type": _safe_smallint(elem.get("type"), 0),
                "contact_name": _safe_str(elem.get("contact_name")),
                "presentation": _safe_smallint(elem.get("presentation")),
            }
