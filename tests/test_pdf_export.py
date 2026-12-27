"""The PDF export has every line of the conversation.

In most tests, a small stand-in for the PDF library records where each line goes. The last one uses the real library.
"""

import re

import pytest

from tests.support import ADA
from tests.test_switching_conversations import MESSAGES, _import, _open, _text, conversations  # noqa: F401

BOTTOM = 290  # in mm, on paper that is 297 mm high
LINE_WIDTH = 90  # characters

PDF_STAND_IN = """
    window.pdf = [[]];
    window.jspdf = { jsPDF: class {
        setFontSize() {}
        setTextColor() {}
        addPage() { pdf.push([]); }
        splitTextToSize(text) { return text.split('\\n').flatMap(line => line.match(/.{1,WIDTH}/g) || ['']); }
        text(text, x, y) { pdf.at(-1).push([text, y]); }
        save() {}
    } };
""".replace("WIDTH", str(LINE_WIDTH))


def _export(page, name):
    """The pages of the PDF, each a list of lines with their height."""
    page.add_init_script(PDF_STAND_IN)
    page.goto("/static/index.html")
    _open(page, name)
    page.locator(".message-row").first.wait_for()
    page.locator("#export-pdf").dispatch_event("click")
    return page.evaluate("pdf")


def _import_messages(admin, bodies, **more):
    _import(admin, "sms", [_text(ADA, body, 200 + n) | {"contact_name": "Ada"} | more for n, body in enumerate(bodies)])


def test_a_message_longer_than_a_page(page, admin):
    lines = [f"Line {n:03}" for n in range(200)]
    word = "o" * LINE_WIDTH * 70  # without any place to break it
    _import_messages(admin, ["\n".join(lines), word, "The end"])
    pages = _export(page, "Ada")

    text = [line for page in pages for line, _ in page]
    first = text.index("Line 000")
    assert text[first : first + 200] == lines
    assert text.count("o" * LINE_WIDTH) == 70
    assert text[-1] == "The end"
    assert all(0 < height <= BOTTOM for page in pages for _, height in page)


def test_lines_do_not_overlap(page, admin):
    _import_messages(admin, ["\n".join(["line"] * n) for n in range(1, 60)])
    for lines in _export(page, "Ada"):
        heights = [height for _, height in lines]
        assert all(below - above >= 6 for above, below in zip(heights, heights[1:]))


@pytest.mark.parametrize("extra_lines", range(1, 7))
def test_a_heading_is_never_alone_at_the_bottom(page, admin, extra_lines):
    """These messages have different lengths, so that the end of a page comes at any place in one."""
    _import_messages(admin, ["\n".join(["line"] * (extra_lines + n % 7)) for n in range(80)])
    pages = _export(page, "Ada")
    headings = 0
    for lines in pages:
        assert "Received (" not in lines[-1][0]
        headings += sum("Received (" in line for line, _ in lines)
    assert headings == len(MESSAGES["Ada"]) + 80
    assert len(pages) > 5


def test_characters_that_the_font_does_not_have(page, admin):
    """Only they are replaced. In the library they would spoil the whole line, and a tab would make it too long."""
    body = "Tacos 🌮👨‍👩‍👧 at 8\u202fPM, “déjà vu”… 5 €\ttab\nжук a\u00a0b"
    _import_messages(admin, [body], readable_date="Mar 15, 2024 12:00:00\u202fPM", contact_name="Ada 🌮")
    text = [line for page in _export(page, "Ada") for line, _ in page]
    assert text[-3:] == [
        f"{len(MESSAGES['Ada']) + 1}. Received (Mar 15, 2024 12:00:00 PM)",
        "Tacos [?] at 8 PM, “déjà vu”… 5 €        tab",
        "[?] a b",
    ]


def test_a_sender_with_a_name_in_another_alphabet(page, admin):
    _import(admin, "sms", [_text("Bank Жук", "Hello", 200) | {"contact_name": "(Unknown)"}])
    text = [line for page in _export(page, "Bank Жук") for line, _ in page]
    assert text[1:3] == ["Contact: Bank [?]", "Number: Bank [?]"]


def test_drafts_are_not_called_sent(page, admin):
    more = {"contact_name": "Ada", "readable_date": "today"}
    _import(admin, "sms", [_text(ADA, "Hello", 200 + n) | more | {"type": kind} for n, kind in enumerate("23569")])
    text = [line for page in _export(page, "Ada") for line, _ in page][-10:]
    number = len(MESSAGES["Ada"])
    assert text[::2] == [
        f"{number + n}. {status} (today)"
        for n, status in enumerate(["Sent", "Draft", "Failed", "Not sent", "Unknown status"], start=1)
    ]


def _lines_in(pdf):
    """The lines on each page of a real PDF, with their height in mm from the top. The library doesn't compress them."""
    pages = re.findall(rb"\nstream\n(.*?)\nendstream", pdf, re.DOTALL)
    line = re.compile(rb"[\d.]+ ([\d.]+) Td\n\(((?:\\.|[^\\)])*)\) Tj", re.DOTALL)

    def read(height, text):
        return re.sub(rb"\\(.)", rb"\1", text).decode("cp1252"), 297 - float(height) * 25.4 / 72

    return [[read(*found) for found in line.findall(page)] for page in pages]


def test_the_real_library(complete_page, admin):
    awkward = [
        "Tacos 🌮 at 8\u202fPM, “déjà vu”… 5 €\ttab",
        "back\\slash (paren) ((unbalanced) <b>not bold</b> &amp; %PDF-1.3 endstream endobj",
        "Привет",
        "\n".join(f"Line {n:03}" for n in range(100)),
        "o" * 700,
        "The end",
    ]
    _import_messages(admin, awkward)
    complete_page.goto("/static/index.html")
    _open(complete_page, "Ada")
    complete_page.locator(".message-row").first.wait_for()
    with complete_page.expect_download() as download:
        complete_page.locator("#export-pdf").dispatch_event("click")
    assert download.value.suggested_filename == "Messages_Ada.pdf"
    pdf = download.value.path().read_bytes()
    assert pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF")

    pages = _lines_in(pdf)
    text = [line for page in pages for line, _ in page]
    assert text[:3] == ["Message Conversation", "Contact: Ada", f"Number: {ADA}"]
    number = len(MESSAGES["Ada"])
    first = text.index("Tacos [?] at 8 PM, “déjà vu”… 5 €" + " " * 8 + "tab")
    assert text[first + 2] == awkward[1]
    assert text[first + 3 : first + 5] == [f"{number + 3}. Received ()", "[?]"]
    assert text[first + 6 : first + 106] == awkward[3].split("\n")
    assert "".join(text[first + 107 : -2]) == awkward[4]
    assert text[-2:] == [f"{number + 6}. Received ()", "The end"]
    for page in pages:
        heights = [height for _, height in page]
        assert 0 < heights[0] and heights[-1] <= BOTTOM
        assert all(below - above > 5.9 for above, below in zip(heights, heights[1:]))
