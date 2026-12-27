"""Upgrading gives named senders that were imported by an earlier version their own threads.

Those versions only kept the digits of an address that isn't a number, both in the thread's address and in the key
that recognizes a message when it is imported again. The databases here are filled the way they did it.
"""

import asyncio
import hashlib
import re
import xml.etree.ElementTree as ET

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.models import Base
from tests.support import ADA, BEN, checked, get_json, log_in_as_first_admin
from tests.test_logging import google, start  # noqa: F401, fixtures
from tests.test_upgrade import UPGRADE_AND_DIE, Database, database  # noqa: F401, a fixture

BEFORE = "19ea70bc5f8d"  # the last version that only kept the digits
NOON = 1710504000000

NAMES = ["GOOGLE", " Verizon ", "BANK24", "alerts@example.com", "4155550101@example.com", "T/Mobile", "銀行", "A|1"]
GROUPS = [f"{ADA}~{BEN}", "GOOGLE~a@example.com"]  # these are repaired by the version after it, see test_groups_upgrade.py
NOT_NAMES = [ADA, "(415) 555-0102", "1-800-FLOWERS", f"{ADA}/TYPE=PLMN", "262966", "+999 12", "null", "", "---"]
VALID_NUMBERS = {
    ADA: ADA, "(415) 555-0102": BEN, "1-800-FLOWERS": "+18003569377", f"{ADA}/TYPE=PLMN": ADA,
}  # fmt: skip
# None means that the backup doesn't have that attribute
TEXTS = ["Hello", "", None, "null", "Café 🌮\nSecond line\ttab | & <b>", "  spaces  "]


def _old_address(address):
    return VALID_NUMBERS.get(address, "+" * address.startswith("+") + re.sub(r"\D", "", address))


def _key(*fields):
    return hashlib.sha256("|".join(map(str, fields)).encode()).hexdigest()


def _row(table, address, date, user="ada", **values):
    """A message or call as an earlier version stored it."""
    if table == "calls":
        row = {"duration": 60, "type": 1, "number": address, "normalized_number": _old_address(address)} | values
        in_key = row["normalized_number"], row["type"], row["duration"]
    else:
        kind = {"sms": "type", "mms": "msg_box"}[table]
        row = {"body": "Hello", kind: 1, "address": address, "normalized_address": _old_address(address)} | values
        in_key = row["normalized_address"], row[kind], row["body"]
    return {"hash": _key(date, *in_key), "date_ms": date, "user_id": user} | row


def _run(url, action):
    async def connect():
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                return await connection.run_sync(action)
        finally:
            await engine.dispose()

    return asyncio.run(connect())


def _fill(database, rows):  # noqa: F811
    """Fill a database of the version before this one. `rows` has a list for each table."""
    result = database.alembic("upgrade", BEFORE)
    assert result.returncode == 0, result.stderr
    database.execute(
        *(
            f"INSERT INTO users (id, username, role, must_change_password) VALUES ('{user}', '{user}', '{role}', false)"
            for user, role in (("ada", "admin"), ("ben", "user"))
        )
    )

    def insert(connection):
        for table, of_table in rows.items():
            connection.execute(Base.metadata.tables[table].insert(), of_table)

    _run(database.url, insert)
    return database.contents()


def _stored(database, table="sms"):  # noqa: F811
    column = "normalized_number" if table == "calls" else "normalized_address"
    return dict(database.execute(f"SELECT id, {column} FROM {table} ORDER BY id"))


def _keys(database, table="sms"):  # noqa: F811
    return dict(database.execute(f"SELECT id, hash FROM {table} ORDER BY id"))


def _whole_backup():
    """Each sender with each kind of text, as rows of an earlier version, and as the files they were imported from."""
    rows = {"sms": [], "mms": [], "calls": [], "mms_parts": []}
    messages, calls = ET.Element("smses"), ET.Element("calls")
    for number, address in enumerate(NAMES + GROUPS + NOT_NAMES):
        for step, body in enumerate(TEXTS):
            date = NOON + number * 1000 + step
            text = {} if body is None else {"body": body}
            ET.SubElement(messages, "sms", address=address, date=str(date), type="2", **text)
            rows["sms"].append(_row("sms", address, date, type=2, body=body or ""))

            parts = ET.SubElement(ET.SubElement(messages, "mms", address=address, date=str(date), msg_box="1"), "parts")
            ET.SubElement(parts, "part", ct="image/png", data="iVBORw0KGgo=")
            if body is not None:
                ET.SubElement(parts, "part", ct="text/plain", text=body)
            rows["mms"].append(_row("mms", address, date, body=body))
            part = {"mms_id": len(rows["mms"]), "seq": 0, "content_type": "image/png", "text": None, "data": b"\x89PNG\r\n\x1a\n"}
            rows["mms_parts"].append(part)
            if body is not None:
                rows["mms_parts"].append(part | {"seq": 1, "content_type": "text/plain", "text": body, "data": None})

            ET.SubElement(calls, "call", number=address, date=str(date), type="3", duration=str(step))
            rows["calls"].append(_row("calls", address, date, type=3, duration=step))
    return rows, {"sms": ET.tostring(messages), "calls": ET.tostring(calls)}


def test_importing_the_same_backup_after_the_upgrade_adds_nothing(start):  # noqa: F811
    processes = start()
    database = Database(processes.environment["DATABASE_URL"])  # noqa: F811
    rows, files = _whole_backup()
    before = _fill(database, rows)
    assert set(_stored(database).values()) >= {"", "24", "4155550101", "1"}

    with httpx.Client(base_url=processes.web_app(), timeout=60) as client:
        database.execute("UPDATE users SET username = 'admin' WHERE id = 'ada'")
        log_in_as_first_admin(client)
        threads = {contact["normalized_address"]: contact["message_count"] for contact in get_json(client, "/api/contacts")}
        in_each = 2 * len(TEXTS)
        assert {name: threads.pop(name.strip()) for name in NAMES + GROUPS} == dict.fromkeys(NAMES + GROUPS, in_each)
        assert threads == {
            "": 3 * in_each, ADA: 2 * in_each, BEN: in_each, "+18003569377": in_each, "262966": in_each, "+99912": in_each,
        }  # fmt: skip
        assert len(get_json(client, "/api/conversations/T%2FMobile")) == in_each

        after = database.contents()
        for kind, content in files.items():
            upload = {"files": {"file": ("made-up.xml", content, "text/xml")}, "data": {"file_type": kind}}
            added = checked(client.post("/api/upload", **upload)).json()
            assert (added.get("sms", 0), added.get("mms", 0), added.get("calls", 0)) == (0, 0, 0)

    assert {table: database.contents()[table] for table in rows} == {table: after[table] for table in rows}
    # Only the messages of named senders and groups changed, and those without a real text, see test_contact_cards_upgrade.py
    named = set(range(1, len(NAMES + GROUPS) * len(TEXTS) + 1))
    without_text = {number for number, row in enumerate(rows["mms"], start=1) if row["body"] in ("", "null")}
    for table, expected in {"sms": named, "mms": named | without_text, "calls": named, "mms_parts": set()}.items():
        changed = {old[0] for old, new in zip(before[table], after[table], strict=True) if old != new}
        assert changed == expected


def test_each_user_keeps_their_own_messages(database):  # noqa: F811
    texts = [_row("sms", "GOOGLE", NOON, user) for user in ("ada", "ben")]
    _fill(database, {"sms": texts})
    database.start_app()
    assert database.execute("SELECT user_id, normalized_address, hash FROM sms ORDER BY id") == [
        (user, "GOOGLE", _key(NOON, "GOOGLE", 1, "Hello")) for user in ("ada", "ben")
    ]


def test_messages_without_an_owner_are_repaired_too(database):  # noqa: F811
    """They come from before there were accounts, and belong to the admin once the upgrade is done."""
    _fill(database, {"sms": [_row("sms", "GOOGLE", NOON, user=None), _row("sms", "GOOGLE", NOON + 1)]})
    database.start_app()
    assert database.execute("SELECT DISTINCT user_id, normalized_address FROM sms") == [("ada", "GOOGLE")]


def test_a_sender_with_many_messages(database):  # noqa: F811
    """They are changed in several steps."""
    _fill(database, {"calls": [_row("calls", "GOOGLE", NOON + n) for n in range(2500)] + [_row("calls", ADA, NOON)]})
    database.start_app()
    assert list(_stored(database, "calls").values()) == ["GOOGLE"] * 2500 + [ADA]
    assert _keys(database, "calls")[2500] == _key(NOON + 2499, "GOOGLE", 1, 60)


def test_only_addresses_and_keys_that_are_understood_change(database):  # noqa: F811
    unknown_key = _row("sms", "GOOGLE", NOON) | {"hash": "made in some other way"}
    # When this was imported, another DEFAULT_COUNTRY_CODE made this a valid number
    other_country = _row("sms", "0800 GOOGLE", NOON, normalized_address="+448004664530")
    _fill(database, {"sms": [unknown_key, other_country]})

    database.start_app()

    assert _stored(database) == {1: "GOOGLE", 2: "+448004664530"}
    assert _keys(database) == {1: unknown_key["hash"], 2: other_country["hash"]}


def test_two_messages_never_get_the_same_key(database):  # noqa: F811
    """The key joins its parts with |, so a name that contains one can make it look like another message's."""
    texts = [_row("sms", "A", NOON, body="1|x"), _row("sms", "A|1", NOON, body="x")]
    _fill(database, {"sms": texts})
    assert _key(NOON, "A", 1, "1|x") == _key(NOON, "A|1", 1, "x")

    database.start_app()

    assert _stored(database) == {1: "A", 2: "A|1"}
    keys = _keys(database)
    assert _key(NOON, "A", 1, "1|x") in keys.values()
    assert len(set(keys.values())) == 2


@pytest.mark.parametrize("last_statement", ["UPDATE sms", "UPDATE calls"])
def test_an_interrupted_upgrade_changes_nothing_and_can_start_again(database, last_statement):  # noqa: F811
    before = _fill(database, {table: [_row(table, "GOOGLE", NOON)] for table in ("sms", "mms", "calls")})

    assert database.python(UPGRADE_AND_DIE, last_statement).returncode == 9

    assert database.contents() == before
    database.start_app()
    assert {_stored(database, table)[1] for table in ("sms", "mms", "calls")} == {"GOOGLE"}


def test_the_upgrade_can_be_undone(database):  # noqa: F811
    rows, _ = _whole_backup()
    before = _fill(database, rows)
    database.start_app()
    assert database.contents() != before
    # These two arrived after the upgrade. The earlier version would have kept only one of them
    new = {"normalized_address": "Anna", "hash": _key(1, "Anna", 1, "Hello")}
    other = {"normalized_address": "Otto", "hash": _key(1, "Otto", 1, "Hello")}
    added = [_row("sms", "Anna", 1) | new, _row("sms", "Otto", 1) | other]
    _run(database.url, lambda connection: connection.execute(Base.metadata.tables["sms"].insert(), added))

    result = database.alembic("downgrade", BEFORE)

    assert result.returncode == 0, result.stderr
    after = database.contents()
    added, after["sms"] = after["sms"][-2:], after["sms"][:-2]
    assert after == before
    assert [_stored(database)[row[0]] for row in added] == ["", ""]
