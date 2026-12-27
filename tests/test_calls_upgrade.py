"""Calls from hidden numbers that an earlier version imported from a very old backup.

Such a backup has -1, -2 or -3 instead of the number, and those versions took that for the numbers 1, 2 and 3. The
databases here are filled the way they did it.
"""

import httpx
import pytest

from tests.support import ADA, checked, get_json, log_in_as_first_admin
from tests.test_keeping_your_place import _backup
from tests.test_logging import google, start  # noqa: F401, fixtures
from tests.test_named_senders_upgrade import NOON, _fill, _key, _keys, _row, _stored
from tests.test_upgrade import UPGRADE_AND_DIE, Database, database  # noqa: F401, a fixture

HIDDEN = {"-1": "1", "-2": "2", "-3": "3"}  # what the backup has, and what those versions stored
OTHERS = {"": "", "1": "1", "Private": "", ADA: ADA, "-4": "4"}
DAY = 24 * 60 * 60 * 1000


def _hidden_call(number, date=NOON, **values):
    row = _row("calls", number, date, **values)
    assert row["normalized_number"] == HIDDEN[number]
    return row


def test_importing_the_same_backup_after_the_upgrade_adds_nothing(start):  # noqa: F811
    processes = start()
    database = Database(processes.environment["DATABASE_URL"])  # noqa: F811
    numbers = [*HIDDEN, *OTHERS]
    before = _fill(database, {"calls": [_row("calls", number, NOON + n * DAY) for n, number in enumerate(numbers)]})
    calls = [
        {"number": number, "date": str(NOON + n * DAY), "type": "1", "duration": "60"} for n, number in enumerate(numbers)
    ]

    with httpx.Client(base_url=processes.web_app(), timeout=60) as client:
        database.execute("UPDATE users SET username = 'admin' WHERE id = 'ada'")
        log_in_as_first_admin(client)
        after = database.contents()["calls"]
        upload = {"files": {"file": ("calls.xml", _backup("call", calls), "text/xml")}, "data": {"file_type": "calls"}}
        assert checked(client.post("/api/upload", **upload)).json()["calls"] == 0
        contacts = {contact["normalized_address"]: contact["call_count"] for contact in get_json(client, "/api/contacts")}

    assert contacts == {"": 4, "1": 1, "Private": 1, ADA: 1, "4": 1}
    assert database.contents()["calls"] == after
    changed = [new[0] for old, new in zip(before["calls"], after, strict=True) if old != new]
    assert changed == [1, 2, 3, numbers.index("Private") + 1]  # the last one by the version for named senders


def test_each_user_keeps_their_own_calls(database):  # noqa: F811
    """Calls from before there were accounts have no owner until the end of the upgrade."""
    _fill(database, {"calls": [_hidden_call("-2", user=user) for user in ("ada", "ben")] + [_hidden_call("-1", 5, user=None)]})
    database.start_app()
    assert database.execute("SELECT user_id, normalized_number, hash FROM calls ORDER BY id") == [
        *((user, "", _key(NOON, "", 1, 60)) for user in ("ada", "ben")),
        ("ada", "", _key(5, "", 1, 60)),
    ]


def test_many_calls(database):  # noqa: F811
    """They are changed in several steps."""
    _fill(database, {"calls": [_hidden_call("-1", NOON + n) for n in range(2500)] + [_row("calls", ADA, NOON)]})
    database.start_app()
    assert list(_stored(database, "calls").values()) == [""] * 2500 + [ADA]
    assert _keys(database, "calls")[2500] == _key(NOON + 2499, "", 1, 60)


def test_calls_at_the_same_time_are_all_kept(database):  # noqa: F811
    """The same key belongs to one call only."""
    _fill(database, {"calls": [_row("calls", "", NOON), *(_hidden_call(number) for number in HIDDEN)]})
    before = _keys(database, "calls")
    database.start_app()
    assert set(_stored(database, "calls").values()) == {""}
    assert _keys(database, "calls") == before  # the first one has the key that the others would get


def test_only_calls_that_are_understood_change(database):  # noqa: F811
    unknown_key = _hidden_call("-1") | {"hash": "made in some other way"}
    other_number = _hidden_call("-2", NOON + 1) | {"normalized_number": ADA}
    _fill(database, {"calls": [unknown_key, other_number]})
    database.start_app()
    assert _stored(database, "calls") == {1: "", 2: ADA}
    assert _keys(database, "calls") == {1: unknown_key["hash"], 2: other_number["hash"]}


def test_an_interrupted_upgrade_changes_nothing_and_can_start_again(database):  # noqa: F811
    before = _fill(database, {"calls": [_hidden_call("-1")]})
    assert database.python(UPGRADE_AND_DIE, "UPDATE calls").returncode == 9
    assert database.contents() == before
    database.start_app()
    assert _stored(database, "calls") == {1: ""}


def test_the_upgrade_can_be_undone(database):  # noqa: F811
    calls = [_row("calls", number, NOON + n) for n, number in enumerate([*HIDDEN, *OTHERS] * 2)]
    before = _fill(database, {"calls": calls})
    database.start_app()
    assert set(_stored(database, "calls").values()) == {"", "1", "4", "Private", ADA}
    result = database.alembic("downgrade", "6c2f9a4d8b01")
    assert result.returncode == 0, result.stderr
    private = {number + 1 for number, call in enumerate(calls) if call["number"] == "Private"}
    changed = {old[0] for old, new in zip(before["calls"], database.contents()["calls"], strict=True) if old != new}
    assert changed == private  # they belong to the version for named senders
