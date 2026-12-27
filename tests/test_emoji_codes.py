"""Backups in which an emoji is written as two character codes, although XML doesn't allow those.

SMS Backup & Restore has made such backups, and so has the app Silence:
https://stackoverflow.com/questions/38156106 and https://github.com/tmo1/sms-ie/issues/121
"""

import io

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.models import MMS, SMS, Call, MMSPart
from app.services.xml_parser import parse_sms_mms_xml
from tests.support import ADA, checked
from tests.test_drive_connection import _sync, alerts, user  # noqa: F401
from tests.test_large_imports import _texts, _upload, small_batches  # noqa: F401

TACO = "🌮"
CODES = "&#55356;&#57134;"
WAYS_TO_WRITE_IT = {
    "decimal": CODES,
    "hexadecimal": "&#xD83C;&#xDF2E;",
    "small letters": "&#xd83c;&#xdf2e;",
    "both": "&#55356;&#xDF2E;",
}


def _messages(taco):
    return f"""<smses>
        <sms address="{ADA}" date="1710504000000" type="1" body="Lunch? {taco}{taco}" contact_name="Ada {taco}" />
        <mms address="{ADA}" date="1710504060000" msg_box="1" sub="Menu {taco}" contact_name="Ada {taco}">
            <parts>
                <part ct="text/plain" name="{taco}.txt" text="Look {taco}" />
                <part ct="image/png" name="{taco}.png" data="AAAA" />
            </parts>
        </mms>
    </smses>""".encode()


def _calls(taco):
    call = f'<call number="{ADA}" date="1710504000000" type="1" duration="5" contact_name="Ada {taco}" />'
    return f"<calls>{call}</calls>".encode()


async def _load_texts():
    columns = (
        [SMS.body, SMS.contact_name],
        [MMS.body, MMS.subject, MMS.contact_name],
        [MMSPart.name, MMSPart.text],
        [Call.contact_name],
    )
    async with async_session_maker() as session:
        return [[tuple(row) for row in await session.execute(select(*of_table))] for of_table in columns]


EXPECTED = [
    [(f"Lunch? {TACO}{TACO}", f"Ada {TACO}")],
    [(f"Look {TACO}", f"Menu {TACO}", f"Ada {TACO}")],
    [(f"{TACO}.txt", f"Look {TACO}"), (f"{TACO}.png", None)],
    [(f"Ada {TACO}",)],
]


@pytest.mark.parametrize("codes", WAYS_TO_WRITE_IT.values(), ids=WAYS_TO_WRITE_IT)
def test_uploads(admin, live_app, codes):
    checked(_upload(admin, _messages(codes)))
    checked(_upload(admin, _calls(codes), "calls"))
    assert live_app.run(_load_texts()) == EXPECTED


def test_syncs(live_app, user, google, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr("tests.support.BACKUPS", tmp_path)
    (tmp_path / "messages.xml").write_bytes(_messages(CODES))
    (tmp_path / "calls.xml").write_bytes(_calls(CODES))
    assert _sync(live_app, user)[0] == "success"
    assert live_app.run(_load_texts()) == EXPECTED


@pytest.mark.parametrize("ways", [(TACO, CODES), (CODES, TACO)], ids=["codes later", "codes first"])
def test_messages_that_are_already_there_are_recognised(admin, live_app, ways):
    counts = [checked(_upload(admin, _messages(taco))).json() for taco in ways]
    assert [(count["sms"], count["mms"]) for count in counts] == [(1, 1), (0, 0)]
    assert live_app.run(_load_texts())[:3] == EXPECTED[:3]


@pytest.mark.usefixtures("small_batches")
def test_attachments_that_are_already_there_are_recognised(admin, live_app):
    """The message comes up again much later in the same backup, when its attachments are compared one by one."""
    begin, end = b"<smses>", b"</smses>"
    first, others, again = (
        backup.removeprefix(begin).removesuffix(end) for backup in (_messages(TACO), _texts(12), _messages(CODES))
    )
    assert checked(_upload(admin, begin + first + others + again + end)).json()["mms"] == 1
    assert live_app.run(_load_texts())[2] == EXPECTED[2]


# ---- Reading codes


class _InPieces(io.BytesIO):
    """A file that gives out a few bytes at a time, so that codes are split in every possible place."""

    def __init__(self, content, length):
        super().__init__(content)
        self._length = length

    def read(self, size=-1):
        return super().read(self._length)


@pytest.mark.parametrize(
    "written, expected",
    [
        (CODES, TACO),
        (f"a{CODES}{CODES}b", f"a{TACO}{TACO}b"),
        ("&#55296;&#56320;", "\U00010000"),  # the first and the last character that need two codes
        ("&#56319;&#57343;", "\U0010ffff"),
        # Half a pair
        ("&#55356;", "\ufffd"),
        ("&#xDF2E;", "\ufffd"),
        ("&#57134;&#55356;", "\ufffd\ufffd"),
        (f"&#55356;{CODES}&#57134;", f"\ufffd{TACO}\ufffd"),
        ("&#55356; &#57134;", "\ufffd \ufffd"),
        ("&#55356;&#10;&#57134;", "\ufffd\n\ufffd"),
        # Allowed in XML
        (TACO, TACO),
        ("&#127790;&#x1F32E;", TACO * 2),
        ("&#55295;&#57344;", "\ud7ff\ue000"),  # the neighbours of the codes that come in pairs
        ("&#38;&lt;&amp;", "&<&"),
        # Only looks like a code
        ("&amp;#55356;&amp;#57134;", "&#55356;&#57134;"),
        ("&#38;#55356;#57134;", "&#55356;#57134;"),
    ],
)
def test_reading_codes(written, expected):
    backup = f'<smses><sms address="{ADA}" date="1" type="1" body="{written}" /></smses>'.encode()
    for length in (*range(1, 20), len(backup)):
        (message,) = parse_sms_mms_xml(_InPieces(backup, length))
        assert message["body"] == expected, f"read {length} bytes at a time"


@pytest.mark.parametrize(
    "backup",
    [
        '<smses><sms body="&#5535',
        '<smses><sms body="&#55356;',
        '<smses><sms body="&#55356" /></smses>',
        '<smses><sms body="&#0;" /></smses>',
        '<smses><sms body="&#x110000;" /></smses>',
        "<smses></smses>&#5",
        "<smses></smses>&#55356;&#57134;",
    ],
)
def test_damaged_files_are_reported(admin, backup):
    response = _upload(admin, backup.encode())
    assert response.status_code == 500
    assert response.json()["detail"].startswith("The file is damaged or incomplete.")


def test_entities_are_refused(admin):
    """They can make a small file grow until the memory is full."""
    entity = f'<!DOCTYPE smses [<!ENTITY taco "{CODES}">]>'
    response = _upload(admin, f'{entity}<smses><sms body="&taco;" /></smses>'.encode())
    assert response.status_code == 500
    assert "(EntitiesForbidden)" in response.json()["detail"]
