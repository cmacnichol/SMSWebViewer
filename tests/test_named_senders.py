"""Senders that have a name or an email address instead of a number, and messages that have neither."""

import csv
import io
import re
import zipfile
from urllib.parse import quote, unquote

import pytest
from playwright.sync_api import expect

from app.services.normalization import normalize_phone
from tests.support import ADA, BACKUPS, ai_client, checked, get_json, import_backup, import_record
from tests.test_switching_conversations import FAKE_PDF

IN_THE_BACKUP = ["GOOGLE", "Verizon", "BANK24", "alerts@example.com"]
# Characters with a meaning in web addresses, headers, file names, formulas or searches, and other alphabets
UNUSUAL = [
    "T/Mobile", "/a//b/", "What?", "50% off", "a%2Fb", "A&B=C", "#1 Shop", "a+b", "My Bank", 'Bob\'s "Pizza"; <b>',
    "back\\slash", "=1+a", "@home", "a|1", "..a", "Банк", "三菱UFJ銀行", "Café 🌮", "x" * 300,
]  # fmt: skip


def _path(kind, address):
    return f"/api/{kind}/{quote(address, safe='')}"


def _import_text(client, address, body="Hello", **attributes):
    return import_record(client, "sms", **{"date": "1710504000000", "type": "1", "address": address, "body": body} | attributes)


def _contacts(client):
    return {contact["normalized_address"]: contact for contact in get_json(client, "/api/contacts")}


@pytest.mark.parametrize(
    ("address", "normalized"),
    [
        # Numbers, also with letters
        ("(415) 555-0101", ADA),
        ("1-800-FLOWERS", "+18003569377"),
        ("My Bank 415 555 0101", ADA),
        ("+14155550101/TYPE=PLMN", ADA),
        ("262966", "262966"),
        ("+999 12", "+99912"),
        ("-2", "2"),
        # Nothing at all, or what the backup app writes instead
        ("", ""),
        ("  ", "  "),
        ("---", ""),
        ("null", ""),
        # Groups (#60)
        (f"{ADA}~GOOGLE~a@example.com", ADA),
        ("GOOGLE~Verizon", ""),
        # Names and email addresses
        ("BANK24", "BANK24"),
        ("  GOOGLE \n", "GOOGLE"),
        ("google", "google"),
        ("4155550101@example.com", "4155550101@example.com"),
        ("@", "@"),
        ("銀行", "銀行"),
    ],
)
def test_only_names_and_email_addresses_are_kept_as_sent(address, normalized):
    assert normalize_phone(address, "US") == normalized


@pytest.mark.usefixtures("admin_backup")
def test_each_named_sender_has_a_thread(admin):
    contacts = _contacts(admin)
    assert "" not in contacts
    for name in IN_THE_BACKUP:
        assert contacts[name]["message_count"] == 1
        (message,) = get_json(admin, _path("conversations", name))
        assert message["normalized_address"] == name
    # Everything else is as it always was
    group = "+141555501011415555010214155550103"
    assert set(contacts) - set(IN_THE_BACKUP) == {ADA, "+14155550102", "+14155550103", "262966", group}


def test_capitals_make_a_different_sender(admin):
    for name in ("GOOGLE", "Google"):
        assert _import_text(admin, name)["sms"] == 1
    assert set(_contacts(admin)) == {"GOOGLE", "Google"}


@pytest.mark.parametrize("name", [*UNUSUAL, ""], ids=ascii)
def test_a_thread_opens_and_exports_whatever_its_name_is(admin, name):
    _import_text(admin, name)
    import_record(admin, "call", number=name, date="1710504000000", type="1", duration="5")
    _import_text(admin, "GOOGLE", "Not this one")

    assert name in _contacts(admin)
    (message,) = get_json(admin, _path("conversations", name))
    (found,) = get_json(admin, "/api/search/global", q="Hello")
    assert message == found
    assert (message["body"], message["normalized_address"]) == ("Hello", name)
    assert [call["duration"] for call in get_json(admin, _path("calls", name))] == [5]

    exported = checked(admin.get(_path("export/csv", name)))
    _, row = csv.reader(io.StringIO(exported.text, newline=""), delimiter="\t")
    assert (row[1].removeprefix("'"), row[-1]) == (name, "Hello")
    (entry,) = get_json(admin, _path("export/json", name))
    assert (entry["phone"], entry["body"]) == (name, "Hello")


@pytest.fixture
def picture_senders(admin):
    """Every sender in UNUSUAL, and one without a name, has sent a picture."""
    picture = re.search(r'data="(.+?)"', (BACKUPS / "messages.xml").read_text(encoding="utf-8"))[1]
    for name in [*UNUSUAL, ""]:
        address = name.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        backup = (
            f'<smses><mms address="{address}" date="1710504000000" msg_box="1"><parts>'
            f'<part ct="image/png" data="{picture}"/></parts></mms></smses>'
        )
        files = {"file": ("made-up.xml", backup.encode(), "text/xml")}
        assert checked(admin.post("/api/upload", files=files, data={"file_type": "sms"})).json()["mms"] == 1
    return [*UNUSUAL, ""]


def test_exported_files_have_valid_names(admin, picture_senders):
    names = {}
    for sender in picture_senders:
        for kind, start, end in (
            ("export/csv", "conversation_", ".csv"),
            ("export/json", "conversation_", ".json"),
            ("export/media", "media_", ".zip"),
        ):
            answer = checked(admin.get(_path(kind, sender)))
            header = answer.headers["content-disposition"]
            encoded = re.search(r"filename\*=utf-8''([\w.%~-]+)$", header)
            name = unquote(encoded[1]) if encoded else re.search(r'filename="([^"]+)"$', header)[1]
            assert re.fullmatch(rf'{start}[^\\/:*?"<>|\x00-\x1f]+{re.escape(end)}', name), name
            assert len(name.encode()) <= 255
            if plain := re.search(r'filename="([^"]*)"', header):
                assert re.fullmatch(r'[^\\/:*?"<>|]+', plain[1]) and plain[1].isascii()
            names[sender, kind] = name
            if kind == "export/media":
                assert len(zipfile.ZipFile(io.BytesIO(answer.content)).namelist()) == 1
    assert names["T/Mobile", "export/csv"] == "conversation_T_Mobile.csv"
    assert names["Банк", "export/json"] == "conversation_Банк.json"
    assert names["", "export/media"] == "media_no_number.zip"


@pytest.mark.usefixtures("admin_backup")
def test_ordinary_exports_keep_their_names(admin):
    header = admin.get(f"/api/export/csv/{ADA}").headers["content-disposition"]
    assert header.startswith(f'attachment; filename="conversation_{ADA}.csv"')


def test_ai_tools_find_and_read_named_senders(live_app, admin):
    names = ["GOOGLE", "T/Mobile 50%", "alerts@example.com", ""]
    for name in names:
        _import_text(admin, name, f"From <{name}>")
        import_record(admin, "call", number=name, date="1710504000000", type="1", duration="5")
    ai = ai_client(live_app, admin)

    assert {contact["normalized_address"] for contact in ai.records("get_recent_active_contacts")} == set(names)
    for name in names:
        this_one = {"normalized_number": name}
        body = f"From <{name}>"
        if name:
            (contact,) = ai.records("query_contacts", search=name)
            assert contact["normalized_address"] == name
        (found,) = ai.records("search_messages", query=body)
        assert found["address"] == name
        assert [message["body"] for message in ai.records("get_conversation_context", **this_one)] == [body]
        days = {"start_date_iso": "2024-03-01T00:00:00Z", "end_date_iso": "2024-04-01T00:00:00Z"}
        assert [message["body"] for message in ai.records("get_messages_by_date_range", **this_one, **days)] == [body]
        assert body in ai.text("get_conversation_text", **this_one, days=365 * 100)
        assert ai.records("get_communication_frequency", **this_one)[0]["monthly_message_count"] == {"2024-03": 1}
        assert ai.records("get_call_stats", **this_one)[0]["total_calls"] == 1


# ---- On the page ----


def _row(page, name):
    return page.locator("#contact-list li").filter(has=page.locator(".contact-name").get_by_text(name, exact=True))


def _expect_open(page, name, body):
    expect(page.locator("#chat-window .message-bubble > div:first-child")).to_have_text([body])
    expect(page.locator("#contact-list .active .contact-name")).to_have_text([name])


def test_the_page_shows_names_as_sent(page, admin):
    for address, contact in {
        "GOOGLE": "(Unknown)", "Verizon": "Phone company", "+14155550103": "(Unknown)", "": "(Unknown)"
    }.items():  # fmt: skip
        _import_text(admin, address, contact_name=contact)
    _import_text(admin, "262966")  # some backups leave out the names of contacts
    page.goto("/static/index.html")

    rows = page.locator("#contact-list li")
    expect(rows).to_have_count(5)
    shown = {tuple(row.locator(".contact-name, .contact-number").all_text_contents()) for row in rows.all()}
    assert shown == {
        ("GOOGLE", ""), ("Phone company", "Verizon"), ("(Unknown)", "+14155550103"), ("No number", ""), ("Unknown", "262966")
    }  # fmt: skip

    page.locator("#global-search").fill("Hello")
    page.locator("#global-search").press("Enter")
    results = page.locator("#chat-window .card strong")
    expect(results).to_have_count(5)
    assert {text.strip() for text in results.all_text_contents()} == {
        "GOOGLE", "Phone company (Verizon)", "(Unknown) (+14155550103)", "No number", "262966"
    }  # fmt: skip


@pytest.mark.parametrize("name", ["T/Mobile", "What? 50% #1 & co", 'Bob\'s "Pizza"', ""])
def test_a_named_sender_can_be_opened_searched_refreshed_and_exported(page, admin, name):
    shown = name or "No number"
    _import_text(admin, name, contact_name="(Unknown)")
    import_record(admin, "call", number=name, date="1710504000000", type="1", duration="5")
    _import_text(admin, "GOOGLE", "Not this one")
    page.add_init_script(FAKE_PDF.replace("save() {}", "save(name) { pdf.push(name); }"))
    page.goto("/static/index.html")

    _row(page, shown).click()
    _expect_open(page, shown, "Hello")
    expect(page.locator(".call-item")).to_have_count(1)
    expect(_row(page, "GOOGLE")).not_to_have_class(re.compile("active"))

    # A search result opens the same thread, at that message
    _row(page, "GOOGLE").click()
    _expect_open(page, "GOOGLE", "Not this one")
    page.locator("#global-search").fill("Hello")
    page.locator("#global-search").press("Enter")
    page.locator("#chat-window .card").click()
    _expect_open(page, shown, "Hello")
    expect(page.locator("#chat-window .message-bubble")).to_have_class(re.compile("highlight-pulse"))

    for kind, encoding in (("csv", "utf-16"), ("json", "utf-8")):
        with page.expect_download() as download:
            page.locator(f"#export-{kind}").click()
        assert download.value.suggested_filename.endswith(f".{kind}")
        assert "Hello" in download.value.path().read_text(encoding=encoding)
    page.locator("#export-pdf").click()
    assert page.evaluate("pdf[pdf.length - 1]") == f"Messages_{shown}.pdf"

    # What an import adds appears in the open thread
    _import_text(admin, name, "Another one", date="1710504000001")
    page.evaluate("refreshPage()")
    expect(page.locator("#chat-window .message-bubble > div:first-child")).to_have_text(["Hello", "Another one"])


@pytest.mark.usefixtures("admin_backup")
def test_importing_named_senders_again_adds_nothing(admin):
    before = _contacts(admin)
    assert import_backup(admin, "messages.xml")["sms"] == 0
    assert _contacts(admin) == before
