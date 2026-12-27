"""Threads with several people. The backup lists the members with ~ in between, and their names with commas."""

import csv
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import quote, unquote

import pytest
from playwright.sync_api import expect

from app.services.normalization import normalize_phone
from tests.support import ADA, BEN, CLEO, ai_client, checked, get_json, import_backup, import_record
from tests.test_switching_conversations import FAKE_PDF

UNKNOWN = "(Unknown)"
NOON = 1710504000000
FINN = "+14155550103"  # in the backup, but not in the phone's contacts
IN_THE_BACKUP = f"{ADA}~{BEN}~{FINN}"
TWENTY = [f"+141555502{n:02}" for n in range(20)]
MIXED = ["(415) 555-0101", "GOOGLE", "262966", "alerts@example.com"]  # not only numbers, and Ada's is written differently
PICTURE = "iVBORw0KGgo="


def _import_message(client, members, body="Hello", names=None, *, picture=False, date=NOON, **attributes):
    """Import a message with these people, who are all unknown unless `names` has the backup's text."""
    names = ", ".join([UNKNOWN] * len(members)) if names is None else names
    attributes = {"address": "~".join(members), "date": str(date), "msg_box": "1", "contact_name": names} | attributes
    backup = ET.Element("smses")
    parts = ET.SubElement(ET.SubElement(backup, "mms", attributes), "parts")
    ET.SubElement(parts, "part", ct="text/plain", text=body)
    if picture:
        ET.SubElement(parts, "part", ct="image/png", data=PICTURE)
    files = {"file": ("made-up.xml", ET.tostring(backup), "text/xml")}
    return checked(client.post("/api/upload", files=files, data={"file_type": "sms"})).json()["mms"]


def _import_text(client, address, name=UNKNOWN, body="Just us", date=NOON):
    import_record(client, "sms", address=address, date=str(date), type="1", body=body, contact_name=name)


def _path(kind, address):
    return f"/api/{kind}/{quote(address, safe='')}"


def _contacts(client, **params):
    return {contact["normalized_address"]: contact for contact in get_json(client, "/api/contacts", **params)}


def _group(client):
    """The only group in the contact list."""
    (group,) = [contact for contact in _contacts(client).values() if contact["is_group"]]
    return group


def _names(group):
    return {member["address"]: member["name"] for member in group["members"]}


@pytest.mark.parametrize(
    ("address", "normalized"),
    [
        (f"{ADA}~{BEN}~{CLEO}", f"{ADA}~{BEN}~{CLEO}"),
        (f"{CLEO}~{ADA}~{BEN}", f"{ADA}~{BEN}~{CLEO}"),
        (" 415-555-0102 ~(415) 555-0101", f"{ADA}~{BEN}"),
        (f"{BEN}~GOOGLE~262966~a@example.com", f"{BEN}~262966~GOOGLE~a@example.com"),
        ("+1415~5550101", "+1415~5550101"),  # together they would be Ada's number
        (f"{ADA}~262966", f"{ADA}~262966"),  # not Ada's number with an extension
        # Members without an address, and one that is listed twice
        (f"~{BEN}~null~{ADA}~ ~---", f"{ADA}~{BEN}"),
        (f"{BEN}~{ADA}~4155550102", f"{ADA}~{BEN}"),
        # Only one person is left, or nobody
        (f"{ADA}~null", ADA),
        (f"{ADA}~(415) 555-0101", ADA),
        ("GOOGLE~", "GOOGLE"),
        ("null~null", ""),
        ("~", ""),
    ],
)
def test_a_groups_address_has_each_member_once(address, normalized):
    assert normalize_phone(address, "US") == normalized
    assert normalize_phone(normalized, "US") == normalized


# ---- The thread and its members ----


@pytest.mark.usefixtures("admin_backup")
def test_a_group_is_one_thread_that_lists_its_members(admin):
    group = _group(admin)
    assert group == {
        "normalized_address": IN_THE_BACKUP,
        "display_name": f"Ada Example, Ben Sample, {FINN}",
        "message_count": 2,
        "last_message_date": 1710849660000,
        "call_count": 0,
        "last_call_date": None,
        "is_group": True,
        "members": [
            {"address": ADA, "name": "Ada Example"},
            {"address": BEN, "name": "Ben Sample"},
            {"address": FINN, "name": None},
        ],
    }
    messages = get_json(admin, _path("conversations", IN_THE_BACKUP))
    assert [message["body"] for message in messages] == ["Who is bringing snacks?", "I will bring the snacks"]
    assert {message["contact_name"] for message in messages} == {group["display_name"]}
    assert _contacts(admin)[ADA]["members"] == []


@pytest.mark.usefixtures("admin_backup")
def test_importing_a_group_again_adds_nothing(admin):
    before = _contacts(admin)
    assert import_backup(admin, "messages.xml")["mms"] == 0
    assert _contacts(admin) == before


@pytest.mark.parametrize("members", [[ADA, BEN], [ADA, BEN, CLEO], TWENTY, MIXED], ids=["2", "3", "20", "mixed"])
def test_the_order_of_the_members_does_not_matter(admin, members):
    assert _import_message(admin, members, "First") == 1
    assert _import_message(admin, members[::-1], "Second", date=NOON + 1) == 1
    assert _import_message(admin, members[::-1], "First") == 0  # the same message as before

    group = _group(admin)
    assert group["message_count"] == 2
    assert set(_names(group)) == {ADA if member == MIXED[0] else member for member in members}
    messages = get_json(admin, _path("conversations", group["normalized_address"]))
    assert [message["body"] for message in messages] == ["First", "Second"]


def test_a_group_and_its_members_have_separate_threads(admin):
    _import_text(admin, ADA)
    _import_message(admin, [ADA, BEN])
    _import_message(admin, [ADA, BEN, CLEO])
    assert set(_contacts(admin)) == {ADA, f"{ADA}~{BEN}", f"{ADA}~{BEN}~{CLEO}"}
    (message,) = get_json(admin, _path("conversations", ADA))
    assert message["body"] == "Just us"


@pytest.mark.parametrize(
    ("members", "names", "shown"),
    [
        ([ADA, "(415) 555-0101"], "Ada Example, Ada Example", "Ada Example"),
        ([ADA, "null"], "Ada Example, (Unknown)", "Ada Example"),
        ([ADA, "null"], "Ada Example", "Ada Example"),
        ([ADA, "(415) 555-0101"], "(Unknown), (Unknown)", UNKNOWN),
        ([ADA, "(415) 555-0101"], "Example, Ada, Example, Ada", UNKNOWN),
    ],
)
def test_one_person_is_not_a_group(admin, members, names, shown):
    _import_message(admin, members, names=names)
    (contact,) = _contacts(admin).values()
    assert (contact["normalized_address"], contact["display_name"], contact["is_group"]) == (ADA, shown, False)


# ---- Names ----


@pytest.mark.parametrize("most_addresses", [1000, 0], ids=["few", "many"])
def test_a_member_has_the_name_from_their_own_thread_or_calls(admin, monkeypatch, most_addresses):
    """Also with more people than fit into one query."""
    monkeypatch.setattr("app.services.groups.MOST_ADDRESSES", most_addresses)
    _import_message(admin, [ADA, BEN, CLEO, FINN], names="Old Name, Ben from the group, Old Name, (Unknown)")
    _import_message(admin, [ADA, FINN], "Another group", names="Old Name, (Unknown)")
    _import_text(admin, ADA, "Ada Example")
    _import_text(admin, BEN)
    for number, name in (CLEO, "Callonly, Cleo"), (ADA, "Zoe from the calls"):
        import_record(admin, "call", number=number, date=str(NOON), type="1", duration="5", contact_name=name)

    group = _contacts(admin)[f"{ADA}~{BEN}~{FINN}~{CLEO}"]
    assert _names(group) == {ADA: "Ada Example", BEN: "Ben from the group", CLEO: "Callonly, Cleo", FINN: None}
    assert group["display_name"] == f"Ada Example, Ben from the group, Callonly, Cleo, {FINN}"
    (found,) = get_json(admin, "/api/search/global", q="Hello")
    assert found["members"] == group["members"]


def test_names_are_not_mixed_up_if_one_has_a_comma(admin):
    _import_message(admin, [ADA, BEN], names="Example, Ada, Ben Sample")
    assert _names(_group(admin)) == {ADA: None, BEN: None}
    _import_text(admin, BEN, "Ben Sample")
    assert _names(_group(admin)) == {ADA: None, BEN: "Ben Sample"}


@pytest.mark.parametrize("last", [0, 1])
def test_the_name_does_not_depend_on_a_single_message(admin, last):
    """Neither on how the names are ordered, nor on a message that doesn't have them."""
    messages = [([ADA, BEN], "Ada Example, Zoe"), ([BEN, ADA], "Zoe, Ada Example"), ([ADA, BEN], None), ([ADA, BEN], "")]
    for n, (members, names) in enumerate(messages[::-1] if last else messages):
        _import_message(admin, members, names=names, date=NOON + n)
    assert _group(admin)["display_name"] == "Ada Example, Zoe"


def test_names_of_another_user_are_not_shown(admin, regular_user):
    for user in admin, regular_user:
        _import_message(user, [ADA, BEN])
    _import_text(admin, ADA, "Ada Example")
    import_record(admin, "call", number=BEN, date=str(NOON), type="1", duration="5", contact_name="Ben Sample")

    assert _names(_group(admin)) == {ADA: "Ada Example", BEN: "Ben Sample"}
    assert _names(_group(regular_user)) == {ADA: None, BEN: None}
    assert _contacts(regular_user, search="Ada") == {}
    (found,) = get_json(regular_user, "/api/search/global", q="Hello")
    assert found["contact_name"] == f"{ADA}, {BEN}"


# ---- Finding a group ----


def test_searching_for_a_member_finds_their_groups(admin):
    _import_message(admin, [ADA, BEN])
    _import_message(admin, [ADA, CLEO, FINN], names=f"Example, Ada, {UNKNOWN}, {UNKNOWN}")
    _import_message(admin, ["GOOGLE", "(415) 555-0177"])
    _import_text(admin, BEN, "Ben Sample")
    import_record(admin, "call", number=CLEO, date=str(NOON), type="1", duration="5", contact_name="Cleo Callonly")
    two, three, google = f"{ADA}~{BEN}", f"{ADA}~{FINN}~{CLEO}", "+14155550177~GOOGLE"

    for search, found in {
        ADA: {two, three},
        "5550103": {three},
        "415) 555-0177": {google},  # as the backup has it
        "ben samp": {two, BEN},  # only known from Ben's own thread
        "callonly": {three, CLEO},  # only known from calls
        "Example, Ada": {three},  # only the backup says so
        "goo": {google},
        "nobody": set(),
    }.items():
        assert set(_contacts(admin, search=search)) == found, search


def test_a_group_is_named_if_a_member_is(admin):
    _import_message(admin, [ADA, BEN])
    _import_message(admin, [ADA, CLEO], names=f"{UNKNOWN}, Cleo")
    _import_message(admin, [BEN, "GOOGLE"], names="")
    _import_text(admin, BEN)
    unknown, named = {f"{ADA}~{BEN}", f"{BEN}~GOOGLE", BEN}, {f"{ADA}~{CLEO}"}
    assert set(_contacts(admin, filter="named")) == named
    assert set(_contacts(admin, filter="unknown")) == unknown
    assert set(_contacts(admin, filter="all")) == named | unknown
    assert set(_contacts(admin, filter="unknown", search="cleo")) == set()

    _import_text(admin, ADA, "Ada Example")
    assert set(_contacts(admin, filter="unknown")) == {f"{BEN}~GOOGLE", BEN}


def test_groups_are_sorted_among_the_contacts(admin):
    _import_text(admin, ADA, date=NOON)
    _import_message(admin, [ADA, BEN], date=NOON + 1)
    _import_text(admin, BEN, date=NOON + 2)
    _import_message(admin, [ADA, CLEO], date=NOON - 1)
    assert list(_contacts(admin)) == [BEN, f"{ADA}~{BEN}", ADA, f"{ADA}~{CLEO}"]


@pytest.mark.usefixtures("admin_backup")
def test_global_search_lists_the_members(admin):
    (found,) = get_json(admin, "/api/search/global", q="bringing snacks")
    assert (found["normalized_address"], found["is_group"]) == (IN_THE_BACKUP, True)
    assert found["contact_name"] == f"Ada Example, Ben Sample, {FINN}"
    assert _names(found) == {ADA: "Ada Example", BEN: "Ben Sample", FINN: None}


# ---- Exports ----


@pytest.mark.usefixtures("admin_backup")
def test_exports_name_the_members(admin):
    exported = checked(admin.get(_path("export/csv", IN_THE_BACKUP)))
    _, *rows = csv.reader(io.StringIO(exported.text, newline=""), delimiter="\t")
    assert [row[:2] for row in rows] == [[f"Ada Example, Ben Sample, {FINN}", f"'{ADA}, {BEN}, {FINN}"]] * 2

    messages = get_json(admin, _path("export/json", IN_THE_BACKUP))
    assert [message["body"] for message in messages] == ["Who is bringing snacks?", "I will bring the snacks"]
    for message in messages:
        assert (message["name"], message["phone"]) == (f"Ada Example, Ben Sample, {FINN}", IN_THE_BACKUP)
        assert _names(message) == {ADA: "Ada Example", BEN: "Ben Sample", FINN: None}


@pytest.mark.parametrize("start", ["=", "+", "-", "@"])
def test_a_group_cannot_start_a_formula(admin, start):
    _import_message(admin, [f"{start}a", BEN], names=f"{start}1+1, {start}2")
    exported = checked(admin.get(_path("export/csv", _group(admin)["normalized_address"])))
    _, row = csv.reader(io.StringIO(exported.text, newline=""), delimiter="\t")
    assert row[0] == f"'{start}1+1, {start}2"
    assert not row[1].startswith(("=", "+", "-", "@"))


@pytest.mark.parametrize(
    ("members", "name"),
    [
        ([BEN, ADA], f"{ADA}~{BEN}"),
        (TWENTY, "~".join(TWENTY[:6]) + "_and_14_more"),
        (["What/Ever?", "x" * 300, ADA], f"{ADA}~What_Ever__and_1_more"),
        (["x" * 300, "y" * 300], "x" * 85 + "_and_1_more"),
    ],
    ids=["2", "20", "odd", "long"],
)
def test_exported_files_have_short_and_valid_names(admin, members, name):
    _import_message(admin, members, picture=True)
    group = _group(admin)["normalized_address"]
    for kind, expected in {"csv": f"conversation_{name}.csv", "json": f"conversation_{name}.json", "media": f"media_{name}.zip"}.items():
        answer = checked(admin.get(_path(f"export/{kind}", group)))
        header = answer.headers["content-disposition"]
        encoded = re.search(r"filename\*=utf-8''(\S+)$", header)
        assert (unquote(encoded[1]) if encoded else re.search(r'filename="(.+)"', header)[1]) == expected
        assert len(expected) <= 120
    assert len(zipfile.ZipFile(io.BytesIO(answer.content)).namelist()) == 1


# ---- AI tools ----


def test_ai_tools_return_the_members(live_app, admin, regular_user):
    _import_message(admin, [ADA, BEN], "Who is bringing snacks?", names="")
    _import_text(admin, BEN, "Ben Sample", date=NOON - 1)
    _import_message(regular_user, [ADA, CLEO], "Another user's snacks", names="Ada Secret, Cleo")
    ai = ai_client(live_app, admin)
    group = f"{ADA}~{BEN}"
    members = [{"address": BEN, "name": "Ben Sample"}, {"address": ADA, "name": None}]
    name = f"Ben Sample, {ADA}"
    this_one = {"normalized_number": group}

    # The name is only known from Ben's own thread
    ben, found = ai.records("query_contacts", search="ben")
    count = {"message_count": 1, "call_count": 0}
    assert ben == {"normalized_address": BEN, "contact_name": "Ben Sample"} | count
    assert found == {"normalized_address": group, "contact_name": name, "members": members} | count
    assert ai.records("query_contacts", search=ADA) == [found]
    assert ai.records("query_contacts", search="Secret") == []

    latest, second = ai.records("get_recent_active_contacts")
    assert (latest["normalized_address"], latest["contact_name"], latest["members"]) == (group, name, members)
    assert (latest["last_active_ms"], second["normalized_address"]) == (NOON, BEN)
    assert [contact["normalized_address"] for contact in ai.records("get_recent_active_contacts", limit=1)] == [group]

    (message,) = ai.records("search_messages", query="snacks")
    assert (message["address"], message["contact"], message["members"]) == (group, name, members)

    days = {"start_date_iso": "2024-03-01T00:00:00Z", "end_date_iso": "2024-04-01T00:00:00Z"}
    for tool, more in ("get_conversation_context", {}), ("get_messages_by_date_range", days):
        first, message = ai.records(tool, **this_one, **more)
        assert first == {"type": "group", "members": members}
        assert message["body"] == "Who is bringing snacks?"
        assert ai.records(tool, normalized_number=f"{ADA}~{CLEO}", **more) == []

    first, line = ai.text("get_conversation_text", **this_one, days=365 * 100).split("\n")
    assert first == f"Group conversation with Ben Sample ({BEN}), {ADA}"
    assert line.endswith("Unknown sender: Who is bringing snacks?")

    assert ai.records("get_communication_frequency", **this_one) == [
        {"normalized_number": group, "monthly_message_count": {"2024-03": 1}, "members": members}
    ]
    (calls,) = ai.records("get_call_stats", **this_one)
    assert (calls["total_calls"], calls["members"]) == (0, members)


# ---- On the page ----


def _open_page(page):
    page.add_init_script(FAKE_PDF.replace("save() {}", "save(name) { pdf.push(name); }"))
    page.goto("/static/index.html")


def test_the_page_marks_groups_and_lists_their_members(page, admin):
    _import_message(admin, [ADA, BEN, FINN], names=f"Ada Example, Ben Sample, {UNKNOWN}")
    _import_text(admin, ADA, "Ada Example", date=NOON - 1)
    _open_page(page)
    rows = page.locator("#contact-list li")
    expect(rows).to_have_count(2)
    # What a screen reader says. Icons have no text, and are hidden from it
    expect(rows.nth(0)).to_have_accessible_name(f"Ada Example, Ben Sample, {FINN} Group of 3 1")
    expect(rows.nth(0).locator("i.fa-users")).to_have_attribute("aria-hidden", "true")
    expect(rows.nth(1)).to_have_accessible_name(f"Ada Example {ADA} 1")

    info = page.locator("#group-info")
    expect(info).to_be_hidden()
    rows.nth(0).click()
    expect(page.locator(".message-row")).to_have_count(1)
    expect(info.locator("summary")).to_have_text(f"Group of 3: Ada Example, Ben Sample, {FINN}")
    expect(info.locator("li").first).to_be_hidden()
    info.locator("summary").focus()
    page.keyboard.press("Enter")
    expect(info.get_by_role("list", name="Group members").get_by_role("listitem")).to_have_text(
        [f"Ada Example{ADA}", f"Ben Sample{BEN}", FINN]
    )

    rows.nth(1).click()
    expect(info).to_be_hidden()
    expect(page.locator(".message-bubble > div:first-child")).to_have_text(["Just us"])
    rows.nth(0).click()
    expect(info.locator("summary")).to_be_visible()
    expect(info.locator("li").first).to_be_hidden()  # closed again


def test_a_group_opens_from_global_search(page, admin):
    _import_message(admin, TWENTY, "Hello from a group")
    _import_text(admin, ADA, "Ada Example", "Hello from Ada")
    _open_page(page)
    expect(page.locator("#contact-list li")).to_have_count(2)
    # So that the group isn't known from the contact list
    page.evaluate("groupMembers.clear()")
    page.locator("#global-search").fill("Hello from")
    page.locator("#global-search").press("Enter")
    results = page.locator("#chat-window .card strong")
    expect(results).to_have_count(2)
    group = results.filter(has=page.locator(".fa-users"))
    expect(group).to_have_text(f"{', '.join(TWENTY)} Group of 20")
    expect(page.locator("#group-info")).to_be_hidden()

    group.click()
    expect(page.locator(".message-sender + div")).to_have_text(["Hello from a group"])
    expect(page.locator(".message-bubble")).to_have_class(re.compile("highlight-pulse"))
    expect(page.locator("#contact-list .active .group-mark")).to_have_text("Group of 20")
    expect(page.locator("#group-info li")).to_have_text(TWENTY)


def test_searching_the_page_for_a_member(page, admin):
    _import_message(admin, [ADA, BEN])
    _import_message(admin, [ADA, FINN])
    _import_text(admin, BEN, "Ben Sample", date=NOON - 1)
    _open_page(page)
    expect(page.locator("#contact-list .contact-name")).to_have_count(3)
    page.locator("#contact-search").fill("sample")
    expect(page.locator("#contact-list .contact-name")).to_have_text([f"Ben Sample, {ADA}", "Ben Sample"])
    page.locator("#contact-search").fill("")
    page.locator("#contact-filter").select_option("unknown")
    expect(page.locator("#contact-list .contact-name")).to_have_text([f"{ADA}, {FINN}"])


def test_an_open_group_shows_a_name_that_an_import_adds(page, admin):
    _import_message(admin, [ADA, BEN])
    _open_page(page)
    page.locator("#contact-list .group-names").click()
    summary = page.locator("#group-info summary")
    expect(summary).to_have_text(f"Group of 2: {ADA}, {BEN}")
    summary.click()
    _import_text(admin, BEN, "Ben Sample")
    page.evaluate("refreshPage()")
    expect(summary).to_have_text(f"Group of 2: Ben Sample, {ADA}")
    expect(page.locator("#group-info li").first).to_be_visible()  # it stays open


@pytest.mark.parametrize(
    ("members", "names", "title", "file"),
    [
        ([ADA, BEN], f"Ada Жук, {UNKNOWN}", f"Group of 2: Ada [?] ({ADA}), {BEN}", f"Ada Жук, {BEN}"),
        (TWENTY, None, f"Group of 20: {', '.join(TWENTY)}", f"{TWENTY[0]}, {TWENTY[1]} and 18 more"),
    ],
    ids=["2", "20"],
)
def test_a_group_can_be_exported_from_the_page(page, admin, members, names, title, file):
    _import_message(admin, members, names=names, picture=True, readable_date="today")
    _open_page(page)
    page.locator("#contact-list .group-names").click()
    expect(page.locator(".message-row")).to_have_count(1)

    page.locator("#export-pdf").click()
    assert page.evaluate("pdf") == ["Message Conversation", title, "1. Received from an unknown sender (today)", "Hello", f"Messages_{file}.pdf"]
    for kind in "csv", "json", "media":
        with page.expect_download() as download:
            page.locator(f"#export-{kind}").click()
        assert download.value.failure() is None
