"""Exporting a conversation as CSV, which people open in a spreadsheet.

Excel reads UTF-16 with tabs in the same way in every region. UTF-8 it splits at commas or at semicolons,
depending on the region.
"""

import csv
import io

import pytest

from tests.support import ADA, checked, import_record

LONGEST = 32757  # what fits into a cell in Excel, with an apostrophe in front


def _export(client):
    """The exported rows after the header, the way a spreadsheet reads the file."""
    content = checked(client.get(f"/api/export/csv/{ADA}")).content
    header, *rows = csv.reader(io.StringIO(content.decode("utf-16"), newline=""), delimiter="\t")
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
    [
        'She said "hi", twice',
        "First line\nsecond line\r\nthird line",
        "Tacos 🌮 at the café",
        "1 + 1 = 2; ok?",
        "'quoted'",
        "one\ttwo, three; four",
        "00420",
        "a" * LONGEST,
    ],
    ids=[
        "quotes and commas",
        "line breaks",
        "emoji and accents",
        "formula characters inside",
        "apostrophe",
        "separators",
        "leading zeros",
        "as long as a cell can be",
    ],
)
def test_other_text_is_unchanged(admin, text):
    _import_message(admin, text)
    assert _export(admin) == [["Ada Example", f"'{ADA}", "Mar 15, 2024 12:00:00 PM", "Received", "SMS", text]]


def test_separators_do_not_split_a_message(admin):
    _import_message(admin, "x;=1+1,=1+1\t=1+1\n=1+1")
    line = '\t"SMS"\t"x;=1+1,=1+1\t=1+1\n=1+1"\r\n'
    assert admin.get(f"/api/export/csv/{ADA}").content.endswith(line.encode("utf-16-le"))


def test_the_format_is_marked(admin):
    """Excel needs the byte order mark, and doesn't read the other byte order. Scripts can use the header."""
    _import_message(admin, "🌮")
    response = admin.get(f"/api/export/csv/{ADA}")
    assert response.content.startswith("\ufeff".encode("utf-16-le"))
    assert response.headers["Content-Type"] == "text/csv; charset=utf-16"
    assert f'filename="conversation_{ADA}.csv"' in response.headers["Content-Disposition"]
    assert response.text.endswith('"🌮"\r\n')


def test_a_message_that_is_too_long_for_one_cell(admin):
    """It goes on in the next columns of the same row. Excel counts an emoji as two characters."""
    tacos = "🌮" * (LONGEST // 2)
    text = f"{tacos}🌮\n\"x\"\t" + "b" * LONGEST + "=1+1"
    _import_message(admin, text)
    [[*_, source, first, second, third]] = _export(admin)
    assert (source, first) == ("SMS", tacos)  # half an emoji would still fit
    assert (second[:5], len(second.encode("utf-16-le")) // 2) == ('🌮\n"x"', LONGEST)
    assert first + second + third == text


def test_no_part_of_a_long_message_is_read_as_a_formula(admin):
    _import_message(admin, "=" * LONGEST + "=1+1")
    assert _export(admin)[0][5:] == ["'" + "=" * LONGEST, "'=1+1"]
