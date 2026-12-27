"""Upgrading rebuilds the groups that were imported by an earlier version.

Those versions made one number out of all the members of a group, both in the thread's address and in the key that
recognizes a message when it is imported again. The databases here are filled the way version 1.3.4 did it.
"""

import xml.etree.ElementTree as ET
from collections import Counter

import httpx
import phonenumbers
import pytest

from app.models import Base
from tests.support import ADA, BEN, CLEO, checked, get_json, log_in_as_first_admin
from tests.test_logging import google, start  # noqa: F401, fixtures
from tests.test_named_senders_upgrade import NOON, _key, _keys, _row, _run, _stored
from tests.test_upgrade import ONE_COPY_PER_MESSAGE, UPGRADE_AND_DIE, Database, database  # noqa: F401, a fixture

VERSION_1_3_4 = ONE_COPY_PER_MESSAGE
BEFORE = "2d7c91e4a6b8"  # the last version that made one number out of a group
TWENTY = [f"+141555502{n:02}" for n in range(20)]

# Each group as a backup lists it, and the thread it belongs in
GROUPS = {
    f"{ADA}~{BEN}": f"{ADA}~{BEN}",
    f"{BEN}~(415) 555-0101": f"{ADA}~{BEN}",
    f"{CLEO}~{BEN}~{ADA}": f"{ADA}~{BEN}~{CLEO}",
    "~".join(TWENTY[::-1]): "~".join(TWENTY),
    f"GOOGLE~262966~a@example.com~{ADA}": f"{ADA}~262966~GOOGLE~a@example.com",
    "Verizon~GOOGLE": "GOOGLE~Verizon",
    # These looked like Ada's own number, the second one with an extension, so they were in the thread with her
    "+1415~555~0101": "+1415~0101~555",
    f"{ADA}~262966": f"{ADA}~262966",
    f"{ADA}~GOOGLE": f"{ADA}~GOOGLE",
    "GOOGLE~4155550101": f"{ADA}~GOOGLE",
    # Only one person, or nobody
    f"{BEN}~4155550102": BEN,
    f"null~{BEN}": BEN,
    "null~null": "",
}
OTHERS = [ADA, "(415) 555-0102", "262966", "null", "-2"]
BODIES = ["Hello", "", None, "a | b\nCafé 🌮"]


def _old_address(address):
    """What version 1.3.4 stored for any address."""
    try:
        parsed = phonenumbers.parse(address, "US")
        if phonenumbers.is_valid_number(parsed):
            return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    except phonenumbers.NumberParseException:
        pass
    return "+" * address.startswith("+") + "".join(c for c in address if c.isdigit())


def _old(table, address, date, user="ada", **values):
    column = "normalized_number" if table == "calls" else "normalized_address"
    return _row(table, address, date, user, **{column: _old_address(address)} | values)


def _fill(database, rows, version=VERSION_1_3_4):  # noqa: F811
    result = database.alembic("upgrade", version)
    assert result.returncode == 0, result.stderr
    database.execute("INSERT INTO users (id, username, role) VALUES ('ada', 'ada', 'admin'), ('ben', 'ben', 'user')")

    def insert(connection):
        for table, of_table in rows.items():
            connection.execute(Base.metadata.tables[table].insert(), of_table)

    _run(database.url, insert)
    return database.contents()


def _whole_backup():
    """Each group and each other sender with each kind of text, as stored rows and as the file they come from."""
    rows, backup = {"sms": [], "mms": [], "mms_parts": []}, ET.Element("smses")
    for number, address in enumerate([*GROUPS, *OTHERS]):
        for step, body in enumerate(BODIES):
            date = NOON + number * 1000 + step
            message = {"address": address, "date": str(date), "contact_name": "Somebody"}
            ET.SubElement(backup, "sms", message, type="2", **({} if body is None else {"body": body}))
            rows["sms"].append(_old("sms", address, date, type=2, body=body or "", contact_name="Somebody"))
            parts = ET.SubElement(ET.SubElement(backup, "mms", message, msg_box="1"), "parts")
            if body is not None:
                ET.SubElement(parts, "part", ct="text/plain", text=body)
            rows["mms"].append(_old("mms", address, date, body=body, contact_name="Somebody"))
            if body is not None:
                part = {"mms_id": len(rows["mms"]), "seq": 0, "content_type": "text/plain", "text": body}
                rows["mms_parts"].append(part)
    return rows, ET.tostring(backup)


def test_existing_groups_are_rebuilt_and_importing_again_adds_nothing(start):  # noqa: F811
    processes = start()
    database = Database(processes.environment["DATABASE_URL"])  # noqa: F811
    rows, backup = _whole_backup()
    before = _fill(database, rows)
    in_adas_thread = {row["address"] for row in rows["mms"] if row["normalized_address"] == ADA}
    assert in_adas_thread == {ADA, "+1415~555~0101", f"{ADA}~262966", f"{ADA}~GOOGLE", "GOOGLE~4155550101"}

    with httpx.Client(base_url=processes.web_app(), timeout=60) as client:
        database.execute("UPDATE users SET username = 'admin' WHERE id = 'ada'")
        log_in_as_first_admin(client)
        threads = {c["normalized_address"]: c["message_count"] for c in get_json(client, "/api/contacts")}
        in_each = 2 * len(BODIES)
        expected = Counter([*GROUPS.values(), ADA, BEN, "262966", "", "2"])
        assert threads == {thread: count * in_each for thread, count in expected.items()}
        assert len(get_json(client, f"/api/conversations/{ADA}")) == in_each

        after = database.contents()
        upload = {"files": {"file": ("made-up.xml", backup, "text/xml")}, "data": {"file_type": "sms"}}
        added = checked(client.post("/api/upload", **upload)).json()
        assert (added["sms"], added["mms"]) == (0, 0)

    assert [database.contents()[table] for table in rows] == [after[table] for table in rows]
    # Only the messages of groups changed, and those with an empty text, see test_contact_cards_upgrade.py
    of_groups = set(range(1, len(GROUPS) * len(BODIES) + 1))
    empty = {number for number, row in enumerate(rows["mms"], start=1) if row["body"] == ""}
    for table, expected in {"sms": of_groups, "mms": of_groups | empty, "mms_parts": set()}.items():
        changed = {old[0] for old, new in zip(before[table], after[table], strict=True) if old != new}
        assert changed <= expected and bool(changed) == bool(expected)


def test_calls_follow_the_same_rule(database):  # noqa: F811
    """An import normalizes the number of a call in the same way."""
    _fill(database, {"calls": [_old("calls", f"{BEN}~{ADA}", NOON), _old("calls", ADA, NOON)]})
    database.start_app()
    assert list(_stored(database, "calls").values()) == [f"{ADA}~{BEN}", ADA]
    assert _keys(database, "calls")[1] == _key(NOON, f"{ADA}~{BEN}", 1, 60)


def test_the_same_message_with_the_members_in_another_order(database):  # noqa: F811
    """Each was stored before, and nothing is deleted. Importing either again finds the one with the new key."""
    texts = [_old("sms", address, NOON) for address in (f"{ADA}~{BEN}", f"{BEN}~{ADA}")]
    _fill(database, {"sms": texts})
    database.start_app()
    assert _stored(database) == {1: f"{ADA}~{BEN}", 2: f"{ADA}~{BEN}"}
    assert _keys(database) == {1: _key(NOON, f"{ADA}~{BEN}", 1, "Hello"), 2: texts[1]["hash"]}


def test_each_user_keeps_their_own_messages(database):  # noqa: F811
    _fill(database, {"mms": [_old("mms", f"{BEN}~{ADA}", NOON, user) for user in ("ada", "ben")]}, BEFORE)
    database.start_app()
    assert database.execute("SELECT user_id, normalized_address, hash FROM mms ORDER BY id") == [
        (user, f"{ADA}~{BEN}", _key(NOON, f"{ADA}~{BEN}", 1, "Hello")) for user in ("ada", "ben")
    ]


def test_only_addresses_and_keys_that_are_understood_change(database):  # noqa: F811
    unknown_key = _old("sms", f"{ADA}~{BEN}", NOON) | {"hash": "made in some other way"}
    # When this was imported, another DEFAULT_COUNTRY_CODE made it a valid number with an extension
    other_country = _old("sms", "020 7946 0000~22395", NOON, normalized_address="+442079460000")
    # When this was imported, another DEFAULT_COUNTRY_CODE made no difference
    abroad = _old("sms", "+442079460001~+442079460000", NOON)
    _fill(database, {"sms": [unknown_key, other_country, abroad]})

    database.start_app()

    assert _stored(database) == {1: f"{ADA}~{BEN}", 2: "+442079460000", 3: "+442079460000~+442079460001"}
    keys = _keys(database)
    assert (keys[1], keys[2]) == (unknown_key["hash"], other_country["hash"])
    assert keys[3] == _key(NOON, "+442079460000~+442079460001", 1, "Hello")


def test_one_person_who_is_listed_twice_keeps_their_name(database):  # noqa: F811
    names = {
        f"{ADA}~(415) 555-0101": ("Ada Example, Ada Example", "Ada Example"),
        f"{BEN}~null": ("(Unknown), (Unknown)", "(Unknown)"),
        f"null~{CLEO}": ("Cleo", "Cleo"),
        f"{ADA}~{BEN}": ("Ada Example, (Unknown)", "Ada Example, (Unknown)"),
    }
    texts = [_old("sms", address, NOON, contact_name=before) for address, (before, _) in names.items()]
    _fill(database, {"sms": texts})
    database.start_app()
    stored = dict(database.execute("SELECT address, contact_name FROM sms"))
    assert stored == {address: after for address, (_, after) in names.items()}


def test_many_groups_and_a_large_one(database):  # noqa: F811
    """They are changed in several steps."""
    others = [f"+1415555{n:04}" for n in range(1000, 2200)]
    addresses = [f"{other}~{ADA}" for other in others] + [f"{BEN}~{ADA}"] * 2500
    _fill(database, {"sms": [_old("sms", address, NOON + n) for n, address in enumerate(addresses)]})
    database.start_app()
    assert list(_stored(database).values()) == [f"{ADA}~{other}" for other in others] + [f"{ADA}~{BEN}"] * 2500
    assert _keys(database)[3700] == _key(NOON + 3699, f"{ADA}~{BEN}", 1, "Hello")


@pytest.mark.parametrize("last_statement", ["UPDATE sms", "UPDATE calls"])
def test_an_interrupted_upgrade_changes_nothing_and_can_start_again(database, last_statement):  # noqa: F811
    before = _fill(database, {table: [_old(table, f"{BEN}~{ADA}", NOON)] for table in ("sms", "mms", "calls")})

    assert database.python(UPGRADE_AND_DIE, last_statement).returncode == 9

    assert database.contents() == before
    database.start_app()
    assert {_stored(database, table)[1] for table in ("sms", "mms", "calls")} == {f"{ADA}~{BEN}"}


def test_the_upgrade_can_be_undone(database):  # noqa: F811
    rows, _ = _whole_backup()
    before = _fill(database, rows, BEFORE)
    database.start_app()
    assert database.contents() != before
    # These two arrived after the upgrade. The earlier version would have kept only one of them
    added = [
        _row("sms", address, 1, normalized_address=thread, contact_name="Ann, Otto")
        for address, thread in (("Otto~Ann", "Ann~Otto"), ("Eve~Finn", "Eve~Finn"))
    ]
    _run(database.url, lambda connection: connection.execute(Base.metadata.tables["sms"].insert(), added))

    result = database.alembic("downgrade", BEFORE)

    assert result.returncode == 0, result.stderr
    after = database.contents()
    added, after["sms"] = after["sms"][-2:], after["sms"][:-2]
    assert after == before
    assert [_stored(database)[row[0]] for row in added] == ["", ""]
