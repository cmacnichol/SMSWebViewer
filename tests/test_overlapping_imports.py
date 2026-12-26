"""Two imports of the same person's messages at once.

The user's lock prevents that, unless the connection that holds it breaks, see test_one_import_at_a_time.py. These
tests don't use the lock. Each import first checks which messages are already stored, then saves the others. They
overlap when one saves its messages after the other has checked, so that is the order these tests arrange. The
backups have no plain texts, because on SQLite saving one makes any other import wait, before it checks.
"""

import base64
import itertools
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_maker
from app.models.mms import MMS, MMSPart
from app.services.pipeline import Progress, ingest_sms_mms_file

from tests.support import ADA, get_json


def _attachments(message):
    return [f"{message}.png", f"{message}.txt"]


@pytest.fixture
def import_messages(admin, tmp_path):
    """Import a backup of the given messages, each with attachments of its own. Returns how many were new.

    This is the step that uploads and scheduled syncs share.
    """

    async def forget(stats):
        pass

    user_id = get_json(admin, "/api/user/me")["id"]
    file_numbers = itertools.count()

    async def run(messages):
        backup = ET.Element("smses")
        for message in messages:
            mms = ET.SubElement(backup, "mms", address=ADA, msg_box="1", date=str(1710000000000 + int(message) * 1000))
            image, words = _attachments(message)
            ET.SubElement(mms, "part", ct="image/png", name=image, data=base64.b64encode(image.encode()).decode())
            ET.SubElement(mms, "part", ct="text/plain", name=words, text=message)
        path = tmp_path / f"{next(file_numbers)}.xml"
        ET.ElementTree(backup).write(path)
        with path.open("rb") as file:
            _, new_messages = await ingest_sms_mms_file(file, user_id, Progress(forget))
        return new_messages

    return run


@pytest.fixture
def before_saving(monkeypatch):
    """Call it to have something else happen just before messages are saved for the nth time."""

    def arrange(nth, action):
        execute = AsyncSession.execute
        saves = itertools.count(1)

        async def execute_after_action(session, statement, *args, **kwargs):
            if statement.is_insert and statement.table.name == "mms" and next(saves) == nth:
                await action()
            return await execute(session, statement, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "execute", execute_after_action)

    return arrange


@pytest.fixture
def stored(live_app):
    """Call it to get the names of the attachments stored for each message."""

    async def read():
        async with async_session_maker() as session:
            rows = await session.execute(select(MMS.id, MMS.body, MMSPart.name).outerjoin(MMSPart).order_by(MMSPart.name))
            messages = {}
            for message_id, body, attachment in rows:
                messages.setdefault((message_id, body), []).append(attachment)
        bodies = [body for _, body in messages]
        assert len(bodies) == len(set(bodies)), "a message is stored twice"
        return {body: attachments for (_, body), attachments in messages.items()}

    return lambda: live_app.run(read())


@pytest.mark.parametrize(
    ("first", "second", "new_in_second"),
    [("123", "123", 0), ("123", "1234", 1), ("1234", "123", 0), ("123", "234", 1)],
    ids=["identical", "second has more", "first has more", "each has more"],
)
def test_overlapping_imports_store_each_attachment_once(
    live_app, import_messages, before_saving, stored, first, second, new_in_second
):
    new = []

    async def import_first():
        new.append(await import_messages(first))

    async def import_second():
        new.append(await import_messages(second))

    before_saving(1, import_first)
    live_app.run(import_second())

    assert new == [len(first), new_in_second]
    assert stored() == {message: _attachments(message) for message in {*first, *second}}


def test_importing_the_same_backup_again_adds_no_attachments(live_app, import_messages, stored):
    assert [live_app.run(import_messages("123")) for _ in range(2)] == [3, 0]
    assert stored() == {message: _attachments(message) for message in "123"}
