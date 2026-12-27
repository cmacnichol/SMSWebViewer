"""Messages in groups that an earlier version imported, which didn't store who sent them.

The upgrade makes room for the sender. Importing the backup again fills it in, and the next sync with Google Drive does
that by itself. The databases here are filled the way version 1.3.4 did it.
"""

import pytest
import sqlalchemy as sa

from tests.support import ADA, BACKUPS, BEN, get_json
from tests.test_contact_cards import card, picture, text
from tests.test_contact_cards_upgrade import MARK, _fill, _sync, web_app  # noqa: F401, a fixture
from tests.test_group_senders import FINN, conversation, make_backup, message, senders, upload
from tests.test_logging import google, start  # noqa: F401, fixtures
from tests.test_named_senders_upgrade import _run
from tests.test_upgrade import ONE_COPY_PER_MESSAGE, UPGRADE_AND_DIE, database  # noqa: F401, a fixture

BEFORE = "6c2f9a4d8b01"  # the last version that didn't store senders
STORES_SENDERS = "3f8d6b2e9c15"  # the first one that does
BEFORE_GROUPS = "2d7c91e4a6b8"  # the last version that made one number out of the members of a group

MESSAGES = [
    message("One", BEN),
    message("Two", "(415) 555-0101", second=1, members=[FINN, BEN, ADA]),
    message("Nobody knows", second=2),
    message("Mine", BEN, second=3, msg_box="2"),
    message(None, FINN, second=4, parts=[card()]),
    message(None, BEN, second=5, parts=[picture(), text("Look"), card()]),
    message("Just us", ADA, second=6, members=[ADA], names="Ada Example"),
]
SENDERS = [BEN, ADA, None, None, FINN, BEN]


def _upgrade_to_the_version_before(database, *backups):  # noqa: F811
    """Fill a database with version 1.3.4, and upgrade it to the last version that didn't store senders."""
    _fill(database, *backups)
    result = database.alembic("upgrade", BEFORE)
    assert result.returncode == 0, result.stderr
    # Other upgrades have the backup imported again too, for reasons of their own
    database.execute(f"UPDATE app_config SET last_sms_modified = '{MARK}', last_calls_modified = '{MARK}'")


def _columns(database):  # noqa: F811
    return _run(database.url, lambda connection: {column["name"] for column in sa.inspect(connection).get_columns("mms")})


@pytest.mark.parametrize("version", [ONE_COPY_PER_MESSAGE, BEFORE_GROUPS])
def test_importing_again_after_the_upgrade(web_app, version):  # noqa: F811
    bens = message("Hello", BEN, second=1000)
    _, ada, ben = web_app(("ada", make_backup(*MESSAGES)), ("ben", make_backup(bens)), version=version)
    assert (senders(ada), senders(ben)) == ([None] * 6, [None])
    ids = [found["id"] for found in conversation(ada)]

    for added in (4, 0):
        assert upload(ada, *MESSAGES) == (0, added)
        assert senders(ada) == SENDERS
        assert [found["id"] for found in conversation(ada)] == ids
        assert [len(found["media_parts"]) for found in conversation(ada)] == [0, 0, 0, 0, 1, 2]
        assert (senders(ada, ADA), senders(ben)) == ([None], [None])
    assert upload(ben, bens) == (0, 1)


def test_messages_that_kept_their_old_key(web_app):  # noqa: F811
    """A card and a picture of the same second were two messages before the upgrade, and stay two."""
    messages = [
        message(None, BEN, parts=[card()]), message(None, BEN, parts=[picture()]),
        message(None, ADA, second=1, parts=[text("Later"), card()]), message("Later", ADA, second=1),
    ]  # fmt: skip
    _, ada, _ = web_app(("ada", make_backup(*messages)))
    for added in (4, 0):
        assert upload(ada, *messages) == (0, added)
        assert senders(ada) == [BEN, BEN, ADA, ADA]
        assert [len(found["media_parts"]) for found in conversation(ada)] == [1, 1, 1, 0]


def test_the_next_sync_with_google_drive_fills_in_the_senders(web_app, google):  # noqa: F811
    """Although the backup there hasn't changed since the last sync."""
    database, ada, _ = web_app(("ada", (BACKUPS / "messages.xml").read_bytes()))  # noqa: F811
    google.logins.add("made-up-login")
    database.execute("UPDATE app_config SET gdrive_refresh_token = 'made-up-login', gdrive_sync_folder_id = 'made-up-folder'")
    assert _sync(ada)["missing_senders"] == 1
    (group,) = [contact["normalized_address"] for contact in get_json(ada, "/api/contacts") if contact["is_group"]]
    assert [found["sender"] for found in conversation(ada, group)] == [{"address": BEN, "name": "Ben Sample"}, None]


ALONE = {"members": [ADA], "names": "Ada Example"}


@pytest.mark.parametrize(
    ("messages", "again"),
    [
        ([message("Hello", BEN)], True),
        ([message("Hello")], True),  # only the backup knows whether it has the sender
        ([*(message(f"Text {n}", ADA, second=n, **ALONE) for n in range(3)), message("Hello", BEN)], True),
        ([message("Hello", BEN, msg_box="2"), message("Hello", BEN, msg_box="3")], False),
        ([message("Hello", ADA, **ALONE)], False),
        ([message("Hello", ADA, members=[ADA, "null"])], False),
        ([], False),
    ],
    ids=["received", "without a sender", "among others", "sent or draft", "one person", "listed twice", "nothing"],
)
def test_who_imports_the_drive_backup_again(database, messages, again):  # noqa: F811
    """A backup can be several GB, so it is only for those who have something to fill in."""
    bens = message("Hello", BEN, second=1000, members=[BEN], names="Ben Sample")
    adas = [("ada", make_backup(*messages))] if messages else []
    _upgrade_to_the_version_before(database, *adas, ("ben", make_backup(bens)))
    database.start_app()
    assert database.drive_marks() == {"ada": (not again, True), "ben": (True, True)}


def test_messages_without_an_owner(database):  # noqa: F811
    """They come from before there were accounts, and belong to the admin once the upgrade is done."""
    _upgrade_to_the_version_before(database, ("ada", make_backup(message("Hello", BEN))))
    database.execute("UPDATE mms SET user_id = NULL")
    database.start_app()
    assert database.drive_marks()["ada"] == (False, True)


@pytest.mark.parametrize("last_statement", ["ALTER TABLE mms", "UPDATE app_config"])
def test_an_interrupted_upgrade_changes_nothing_and_can_start_again(database, last_statement):  # noqa: F811
    _upgrade_to_the_version_before(database, ("ada", make_backup(*MESSAGES)))
    before = database.contents(), _columns(database)

    assert database.python(UPGRADE_AND_DIE, last_statement).returncode == 9

    assert (database.contents(), _columns(database)) == before
    for _ in range(2):
        database.start_app()
        assert _columns(database) == before[1] | {"sender"}
        assert database.drive_marks()["ada"] == (False, True)


def test_the_upgrade_can_be_undone(web_app):  # noqa: F811
    database, ada, _ = web_app(("ada", make_backup(*MESSAGES)))  # noqa: F811
    upload(ada, *MESSAGES)
    assert database.alembic("downgrade", STORES_SENDERS).returncode == 0  # what comes later isn't tested here
    before, columns = database.contents(), _columns(database)

    result = database.alembic("downgrade", BEFORE)

    assert result.returncode == 0, result.stderr
    assert (database.contents(), _columns(database)) == (before, columns - {"sender"})
    # Upgrading once more leads to the same as the first time
    database.start_app()
    assert upload(ada, *MESSAGES) == (0, 4)
    assert senders(ada) == SENDERS
