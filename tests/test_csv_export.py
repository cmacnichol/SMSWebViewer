"""Exporting a conversation as CSV, which people open in a spreadsheet."""

import csv
import io

import pytest

from tests.support import ADA, checked, import_record


def _export(client):
    """The exported rows after the header, the way a spreadsheet reads the file."""
    content = checked(client.get(f"/api/export/csv/{ADA}")).content
    header, *rows = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""))
    assert header == ["Name", "Phone", "Date", "Type", "Source", "Message"]
    return rows


def _import_message(client, body, contact_name="Ada Example", readable_date="Mar 15, 2024 12:00:00 PM"):
    import_record(
        client, "sms", address=ADA, date="1710504000000", type="1",
        body=body, contact_name=contact_name, readable_date=readable_date,
    )


@pytest.mark.parametrize("start", ["=", "+", "-", "@", "\t", "\r"])
def test_nothing_is_read_as_a_formula(admin, start):
    text = f"{start}1+1"
    _import_message(admin, text, contact_name=text, readable_date=text)
    assert _export(admin) == [[f"'{text}", f"'{ADA}", f"'{text}", "Received", "SMS", f"'{text}"]]


@pytest.mark.parametrize(
    "text",
    ['She said "hi", twice', "First line\nsecond line\r\nthird line", "Tacos 🌮 at the café", "1 + 1 = 2; ok?", "'quoted'"],
    ids=["quotes and commas", "line breaks", "emoji and accents", "formula characters inside", "apostrophe"],
)
def test_other_text_is_unchanged(admin, text):
    _import_message(admin, text)
    assert _export(admin) == [["Ada Example", f"'{ADA}", "Mar 15, 2024 12:00:00 PM", "Received", "SMS", text]]


def test_other_separators_do_not_split_a_message(admin):
    _import_message(admin, "x;=1+1;y")
    assert b',"x;=1+1;y"\r\n' in admin.get(f"/api/export/csv/{ADA}").content


def test_excel_can_tell_that_the_file_is_utf_8(admin):
    _import_message(admin, "🌮")
    assert admin.get(f"/api/export/csv/{ADA}").content.startswith(b"\xef\xbb\xbf")
