"""Messages with contact cards and calendar items that an earlier version imported.

Those versions stored such a part without its content, and its placeholder "null" as text of the message. The upgrade
takes the placeholder out, and importing the backup again adds the content. The databases here are filled the way
version 1.3.4 did it.
"""

import base64
import hashlib
import time
import xml.etree.ElementTree as ET

import httpx
import pytest

from app.models import Base
from tests.conftest import POSTGRES_SERVER
from tests.support import ADA, BACKUPS, BEN, checked, get_json, log_in, log_in_as_first_admin
from tests.test_contact_cards import (
    CARD,
    EVENT,
    IN_THE_BACKUP,
    LAYOUT,
    NOON,
    PICTURE,
    a_part,
    calendar_item,
    card,
    make_backup,
    picture,
    read,
    text,
    upload,
)
from tests.test_logging import google, start  # noqa: F401, fixtures
from tests.test_named_senders_upgrade import _old_address, _run
from tests.test_upgrade import ONE_COPY_PER_MESSAGE, UPGRADE_AND_DIE, Database, _hash, database  # noqa: F401, a fixture

BEFORE = "08d96fab4e7c"  # a version that stored placeholders, and made one number out of the members of a group
MARK = "2024-03-21T00:00:00.000Z"  # when the newest backup on Google Drive was made, if it has been imported
BENS_PASSWORD = "made-up-bens-password"

# Each message with its text and how many attachments it has before and after importing again
MESSAGES = [
    ([card()], None, 0, 1),
    ([LAYOUT, text("Two"), card("A.vcf", b"A"), card("B.vcf", b"B")], "Two", 0, 2),
    ([picture(), calendar_item()], None, 1, 2),
    ([card(), text("After"), text("it")], "After\nit", 0, 1),
    ([a_part("text/x-vcard", CARD, text="", name="empty.vcf"), text("Empty")], "Empty", 0, 1),
    ([a_part("text/x-vcard", CARD, text=None, name="missing.vcf")], None, 0, 1),
    ([a_part("TEXT/X-VCARD", CARD, name="capitals.vcf"), text("Capitals")], "Capitals", 1, 1),
    ([a_part("text/calendar; charset=utf-8", EVENT, name="event.ics")], None, 0, 1),
    ([a_part("text/x-vcard", "QkVHSU4", name="broken.vcf"), text("Broken")], "Broken", 0, 0),
    ([text("null")], None, 0, 0),
    ([picture(), text("")], None, 1, 1),
    # Nothing to change in these
    ([text("One"), picture()], "One", 1, 1),
    ([picture()], None, 1, 1),
    ([text("One\nnull\n\nTwo")], "One\nnull\n\nTwo", 0, 0),
    ([LAYOUT, text(" null")], " null", 0, 0),
]
UNCHANGED = 4


def _key(*fields):
    return hashlib.sha256("|".join(map(str, fields)).encode()).hexdigest()


def _as_stored_before(backup, user="ada", first_id=1):
    """The rows that version 1.3.4 made of a backup. It stored messages with the same key as one, with all their parts."""
    messages, parts = {}, []
    for mms in ET.fromstring(backup).iter("mms"):
        texts, of_message = [], []
        for number, part in enumerate(mms.iter("part")):
            is_text, data = part.get("ct").startswith("text/"), part.get("data")
            if is_text:
                texts.append(part.get("text", ""))
            of_message.append(
                {
                    "seq": number,
                    "content_type": part.get("ct"),
                    "name": part.get("name") or part.get("fn"),
                    "text": part.get("text") if is_text else None,
                    "data": base64.b64decode(data) if data and not is_text else None,
                }
            )
        date, address, box = int(mms.get("date")), mms.get("address"), int(mms.get("msg_box"))
        normalized, body = _old_address(address), "\n".join(texts) if texts else None
        message = {"id": first_id + len(messages), "user_id": user, "hash": _key(date, normalized, box, body)}
        message |= {"address": address, "normalized_address": normalized, "date_ms": date, "msg_box": box, "body": body}
        message |= {"readable_date": mms.get("readable_date"), "contact_name": mms.get("contact_name")}
        message = messages.setdefault(message["hash"], message)
        parts += [{"mms_id": message["id"]} | part for part in of_message]
    return list(messages.values()), parts


def _fill(database, *backups, version=ONE_COPY_PER_MESSAGE):  # noqa: F811
    """Fill a database of an earlier version. Each backup is given as (user, content), and ends up as (messages, parts)."""
    result = database.alembic("upgrade", version)
    assert result.returncode == 0, result.stderr
    database.execute(
        f"INSERT INTO users (id, username, role, password_hash) VALUES ('ada', 'admin', 'admin', NULL),"
        f" ('ben', 'ben', 'user', '{_hash(BENS_PASSWORD)}')",
        "INSERT INTO app_config (id, user_id, sync_schedule, gdrive_sync_folder_id, last_sms_modified,"
        " last_calls_modified) VALUES"
        f" (1, 'ada', 'manual', 'made-up-folder', '{MARK}', '{MARK}'),"
        f" (2, 'ben', 'manual', 'made-up-folder', '{MARK}', '{MARK}')",
    )
    first_id = 1
    for user, content in backups:
        messages, parts = content if isinstance(content, tuple) else _as_stored_before(content, user, first_id)
        first_id += len(messages)
        tables = Base.metadata.tables

        def insert(connection):
            connection.execute(tables["mms"].insert(), messages)
            connection.execute(tables["mms_parts"].insert(), parts)

        _run(database.url, insert)
    if POSTGRES_SERVER:  # it doesn't notice ids that it didn't choose
        database.execute("SELECT setval('mms_id_seq', (SELECT max(id) FROM mms))")


def _stored(database):  # noqa: F811
    return {row[0]: row[1:] for row in database.execute("SELECT id, body, hash FROM mms ORDER BY id")}


def _key_of(second, body):
    return _key(NOON + second * 1000, ADA, 1, body)


def _whole(messages=MESSAGES, first_second=0):
    return make_backup(*((first_second + second, parts) for second, (parts, *_) in enumerate(messages)))


@pytest.fixture
def web_app(start):  # noqa: F811
    """Call it with backups that an earlier version imported, to start the app on that database. Returns a login each."""
    processes = start(GCP_CLIENT_ID="made-up-client", GCP_CLIENT_SECRET="made-up-client-secret")
    clients = []

    def upgrade(*backups, **options):
        database = Database(processes.environment["DATABASE_URL"])  # noqa: F811
        _fill(database, *backups, **options)
        url = processes.web_app()
        clients.extend(httpx.Client(base_url=url, timeout=60) for _ in range(2))
        log_in_as_first_admin(clients[0])
        checked(log_in(clients[1], "ben", BENS_PASSWORD))
        return database, *clients

    yield upgrade
    for client in clients:
        client.close()


def _import_as_new_user(ada, backup):
    """What the conversation looks like for someone who imports the backup for the first time."""
    account = {"username": "cleo", "password": BENS_PASSWORD, "role": "user"}
    checked(ada.post("/api/user/create", json=account))
    with httpx.Client(base_url=ada.base_url, timeout=60) as client:
        checked(log_in(client, "cleo", BENS_PASSWORD))
        upload(client, backup)
        return read(client)


@pytest.mark.parametrize("version", [ONE_COPY_PER_MESSAGE, BEFORE])
def test_importing_again_after_the_upgrade(web_app, version):
    whole, bens = _whole(), _whole(MESSAGES[:2], first_second=1000)
    database, ada, ben = web_app(("ada", whole), ("ben", bens), version=version)  # noqa: F811
    assert [(body, len(attachments)) for body, attachments in read(ada)] == [(body, old) for _, body, old, _ in MESSAGES]
    assert [body for body, _ in read(ben)] == [None, "Two"]
    with_null = [m for m in get_json(ada, f"/api/conversations/{ADA}")[::-1] if "null" in (m["body"] or "")]
    assert [found["id"] for found in get_json(ada, "/api/search/global", q="null")] == [m["id"] for m in with_null]
    parts = database.execute("SELECT id, mms_id, seq, content_type, text FROM mms_parts ORDER BY id")

    missing = sum(new - old for _, _, old, new in MESSAGES)
    for added in (missing, 0):
        assert upload(ada, whole) == (0, added)
        assert [(body, len(attachments)) for body, attachments in read(ada)] == [
            (body, new) for _, body, _, new in MESSAGES
        ]
        # Completed and not added a second time, and the other user's are still waiting
        assert database.execute("SELECT id, mms_id, seq, content_type, text FROM mms_parts ORDER BY id") == parts
        assert [len(attachments) for _, attachments in read(ben)] == [0, 0]
    assert upload(ben, bens) == (0, 3)
    assert read(ada) == _import_as_new_user(ada, whole)


@pytest.mark.parametrize("apart", [False, True], ids=["together", "in different batches"])
def test_messages_of_the_same_second(web_app, apart):
    """A card and a picture were two messages before the upgrade, and stay two. Each card is added to its own one.

    Several cards were stored as one message, with all their placeholders but only one in its text.
    """
    messages = [
        (0, [card()]), (1, [picture()]), (2, [LAYOUT, card()]), (3, [LAYOUT, text("Hi"), card()]),
        *((10 + n, [text(f"Text {n}")]) for n in range(2000 if apart else 0)),
        (0, [picture()]), (1, [card()]), (2, [card("Dan.vcf", b"Dan")]), (2, [LAYOUT, card("Eve.vcf", b"Eve")]),
    ]  # fmt: skip
    backup = make_backup(*messages)
    rows, parts = _as_stored_before(backup)
    # Versions 1.0 and 1.1 added all parts again when a backup with something new was imported
    parts += [part for part in parts if part["mms_id"] == 4] * 2
    database, ada, _ = web_app(("ada", (rows, parts)))  # noqa: F811
    of_dan, of_cleo, of_eve, shown = ("Dan.vcf", b"Dan"), ("Cleo.vcf", CARD), ("Eve.vcf", b"Eve"), (None, PICTURE)
    before = [(None, []), (None, [shown]), (None, [shown]), (None, []), (None, []), ("Hi", [])]
    after = [(None, [of_cleo]), (None, [shown]), (None, [shown]), (None, [of_cleo]), (None, [of_cleo, of_dan, of_eve])]
    after.append(("Hi", [of_cleo]))
    assert read(ada)[:6] == before
    for added in (6, 0):
        assert upload(ada, backup) == (0, added)
        assert read(ada)[:6] == after
        assert database.execute("SELECT count(*) FROM mms_parts") == [(len(parts),)]


def test_cards_that_were_sent_to_a_group(web_app):
    """The upgrade changes the address and the text of these messages, and the key contains both."""
    backup = make_backup((0, [card()]), (1, [text("Her number"), card()]), address=f"{BEN}~{ADA}")
    _, ada, _ = web_app(("ada", backup))
    group = f"{ADA}~{BEN}"
    assert read(ada, group) == [(None, []), ("Her number", [])]
    for added in (2, 0):
        assert upload(ada, backup) == (0, added)
        assert read(ada, group) == [(None, [("Cleo.vcf", CARD)]), ("Her number", [("Cleo.vcf", CARD)])]


def _sync(client):
    checked(client.post("/api/sync"))
    deadline = time.monotonic() + 60
    # It says "never" until the first sync has begun
    while (status := get_json(client, "/api/sync/status"))["status"] in ("never", "running"):
        assert time.monotonic() < deadline, "this took too long"
        time.sleep(0.05)
    assert status["status"] == "success", status
    return status["stats"]


def test_the_next_sync_with_google_drive_adds_what_is_missing(web_app, google):  # noqa: F811
    """Although the backup there hasn't changed since the last sync. For someone who misses nothing, it is skipped."""
    backup = (BACKUPS / "messages.xml").read_bytes()
    backups = ("ada", backup), ("ben", _whole(MESSAGES[-UNCHANGED:]))
    database, ada, ben = web_app(*backups, version=BEFORE)  # noqa: F811
    assert database.drive_marks() == {"ada": (False, True), "ben": (True, True)}
    google.logins.add("made-up-login")
    database.execute("UPDATE app_config SET gdrive_refresh_token = 'made-up-login'")

    google.requests.clear()
    nothing = {"sms": 0, "mms": 0, "calls": 0, "missing_attachments": 0, "missing_senders": 0}
    assert _sync(ben) == nothing
    assert not {"messages.xml", "calls.xml"} & set(google.requests)
    assert _sync(ada) == nothing | {"sms": 11, "missing_attachments": 2, "missing_senders": 1}  # the texts weren't imported above
    assert "messages.xml" in google.requests and "calls.xml" not in google.requests
    assert read(ada, BEN) == [(None, [item]) for item in IN_THE_BACKUP.items()]


@pytest.mark.parametrize(
    ("part", "again"),
    [
        (card(), True),
        (a_part("text/x-vcard", CARD, text=""), True),
        (a_part("text/calendar", EVENT, text=None), True),
        (a_part("text/plain"), True),
        (a_part("TEXT/X-VCARD", CARD), False),
        (text(""), False),
        (a_part("text/plain; charset=utf-8", text=""), False),
        (text("Hello"), False),
        (picture(), False),
    ],
    ids=["card", "empty card", "event without text", "null", "capitals", "empty", "empty with charset", "text", "picture"],
)
def test_who_imports_the_drive_backup_again(database, part, again):  # noqa: F811
    _fill(database, ("ada", make_backup((0, [part]))), ("ben", make_backup((1, [text("Hi")]))), version=BEFORE)
    database.start_app()
    assert database.drive_marks() == {"ada": (not again, True), "ben": (True, True)}


def test_only_messages_that_are_understood_change(database):  # noqa: F811
    messages, parts = _as_stored_before(_whole([([text("Hi"), card()],)] * 4))
    messages[1]["body"] = "Written in some other way\nnull"
    messages[2]["hash"] = "made in some other way"
    parts = [part for part in parts if part["mms_id"] != 4]
    _fill(database, ("ada", (messages, parts)))

    database.start_app()

    assert _stored(database) == {
        1: ("Hi", _key_of(0, "Hi")),
        2: (messages[1]["body"], messages[1]["hash"]),
        3: ("Hi", messages[2]["hash"]),
        4: ("Hi\nnull", messages[3]["hash"]),
    }


def test_the_address_is_used_as_it_is_stored(database):  # noqa: F811
    """Other upgrades change it, and the key with it."""
    messages, parts = _as_stored_before(make_backup((0, [card()]), address="made-up address"))
    messages[0] |= {"normalized_address": "4711", "hash": _key(NOON, "4711", 1, "null")}
    _fill(database, ("ada", (messages, parts)), version=BEFORE)
    database.start_app()
    assert _stored(database) == {1: (None, _key(NOON, "4711", 1, None))}


def test_many_messages(database):  # noqa: F811
    """They are changed in several steps. In each second, three messages get the same text, and only one the new key."""
    seconds = 900
    same = [[card()], [picture()], [card(), card()]]
    messages, parts = _as_stored_before(make_backup(*((second, parts) for second in range(seconds) for parts in same)))
    owners = [message | {"user_id": user} for user, message in zip(["ada", "ben"] * len(messages), messages)]
    _fill(database, ("ada", (owners, parts)), version=BEFORE)
    old_keys = {message["id"]: message["hash"] for message in messages}

    database.start_app()

    after = _stored(database)
    assert {body for body, _ in after.values()} == {None}
    users = dict(database.execute("SELECT id, user_id FROM mms"))
    assert len({(users[message_id], key) for message_id, (_, key) in after.items()}) == len(after) == 3 * seconds
    for message_id, (_, key) in after.items():
        assert key in (old_keys[message_id], _key_of((message_id - 1) // 3, None))
    new_keys = {(users[message_id], key) for message_id, (_, key) in after.items()}
    for second in range(seconds):
        owners_of_second = {users[3 * second + number] for number in (1, 2, 3)}
        assert {(user, _key_of(second, None)) for user in owners_of_second} <= new_keys


def test_messages_without_an_owner(database):  # noqa: F811
    """They come from before there were accounts, and belong to the admin once the upgrade is done."""
    messages, parts = _as_stored_before(make_backup((0, [card()]), (1, [text("Hi"), card()])))
    messages[0]["user_id"] = None
    _fill(database, ("ada", (messages, parts)), version=BEFORE)
    database.start_app()
    assert _stored(database) == {1: (None, _key_of(0, None)), 2: ("Hi", _key_of(1, "Hi"))}
    assert database.drive_marks()["ada"] == (False, True)


@pytest.mark.parametrize("last_statement", ["UPDATE mms ", "UPDATE app_config"])
def test_an_interrupted_upgrade_changes_nothing_and_can_start_again(database, last_statement):  # noqa: F811
    _fill(database, ("ada", _whole()), version=BEFORE)
    before = database.contents()

    assert database.python(UPGRADE_AND_DIE, last_statement).returncode == 9

    assert database.contents() == before
    database.start_app()
    assert [body for body, _ in _stored(database).values()] == [body for _, body, _, _ in MESSAGES]
    after = database.contents()
    database.start_app()
    assert database.contents() == after


def test_the_upgrade_can_be_undone(web_app):
    """Also for messages that were completed or imported since. Their attachments stay, and older versions show them."""
    whole, new = _whole(), _whole(first_second=500)
    same_second = make_backup((900, [card()]), (900, [picture()]))
    database, ada, _ = web_app(("ada", whole), ("ada", same_second))  # noqa: F811
    for backup in (whole, same_second, new):
        upload(ada, backup)
    attachments = [data for _, of_message in read(ada) for _, data in of_message]

    result = database.alembic("downgrade", BEFORE)

    assert result.returncode == 0, result.stderr
    expected = [
        (message["body"], message["hash"])
        for backup in (whole, same_second, new)
        for message in _as_stored_before(backup)[0]
    ]
    assert list(_stored(database).values()) == expected
    assert len(database.execute("SELECT id FROM mms_parts WHERE data IS NOT NULL")) == len(attachments)
    # Upgrading once more leads to the same as the first time, and nobody misses anything now
    database.execute(f"UPDATE app_config SET last_sms_modified = '{MARK}'")
    database.start_app()
    assert upload(ada, new) == upload(ada, whole) == upload(ada, same_second) == (0, 0)
