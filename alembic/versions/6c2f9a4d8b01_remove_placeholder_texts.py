"""remove the text "null" from messages with contact cards and calendar items

Revision ID: 6c2f9a4d8b01
Revises: 5b1e8f3c7a90
Create Date: 2026-12-27

"""
import hashlib
from collections import defaultdict
from collections.abc import Callable
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6c2f9a4d8b01'
down_revision: Union[str, Sequence[str], None] = '5b1e8f3c7a90'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STEP = 1000  # how many messages to handle at a time, which keeps the use of memory steady

mms = sa.table('mms', *map(sa.column, ('id', 'user_id', 'hash', 'date_ms', 'normalized_address', 'msg_box', 'body')))
mms_parts = sa.table('mms_parts', *map(sa.column, ('id', 'mms_id', 'seq', 'content_type', 'text', 'data')))


def upgrade() -> None:
    """Take the placeholder "null" out of the text of messages.

    The backup app writes it where a part of a message has no text, such as a contact card or a calendar item.
    Earlier versions didn't store what those contain, so only importing a backup again can add that.
    """
    _let_drive_backups_import_again(_change_texts(_text_with_placeholders, _text))


def downgrade() -> None:
    """Put the placeholders back. The parts still have them, also those that were imported since."""
    _change_texts(_text, _text_with_placeholders)


def _let_drive_backups_import_again(users: set[str | None]) -> None:
    """Forget which Drive backup was imported last, for users who have something to fill in.

    Their next sync then downloads the same backup again. Messages without an owner will belong to the admin.
    """
    connection = op.get_bind()
    forget = sa.text('UPDATE app_config SET last_sms_modified = NULL WHERE id = :id')
    for config_id, user_id in connection.execute(sa.text('SELECT id, user_id FROM app_config')).all():
        if user_id in users or None in users:
            connection.execute(forget, {'id': config_id})


def _change_texts(old_rule: Callable[[list], str | None], new_rule: Callable[[list], str | None]) -> set[str | None]:
    """Change the text of all messages that have a part without text. Returns the users who have one without data too."""
    connection = op.get_bind()
    no_text = sa.or_(mms_parts.c.text.is_(None), mms_parts.c.text.in_(['', 'null']))
    without_text = sa.select(mms_parts.c.mms_id).where(mms_parts.c.content_type.like('text/%'), no_text).distinct()
    ids = connection.scalars(without_text).all()
    if ids and connection.dialect.name == 'postgresql':
        # Without current statistics, as after restoring a backup, PostgreSQL may not use the indexes below, which takes
        # half a minute for every 1,000 messages in a large database
        connection.execute(sa.text('ANALYZE mms'))
        connection.execute(sa.text('ANALYZE mms_parts'))
    users = set()
    for start in range(0, len(ids), STEP):
        users |= _change_messages(connection, ids[start : start + STEP], old_rule, new_rule)
    return users


def _change_messages(
    connection: sa.Connection, ids: Sequence[int], old_rule: Callable, new_rule: Callable
) -> set[str | None]:
    """Change the text of these messages, and the duplicate key that contains it.

    The new key is the one that importing the same backup again calculates, so that nothing is added twice. The key
    stays as it is if it wasn't made from what is stored here, or if another message has the new one already, such as
    one of the same second that has only a picture. The import looks for the old key too.
    """
    parts, users, changes = defaultdict(list), set(), []
    columns = mms_parts.c.mms_id, mms_parts.c.seq, mms_parts.c.content_type, mms_parts.c.text
    has_data = mms_parts.c.data.is_not(None).label('has_data')
    of_these = sa.select(*columns, has_data).where(mms_parts.c.mms_id.in_(ids)).order_by(mms_parts.c.id)
    for part in connection.execute(of_these):
        parts[part.mms_id].append(part)

    for row in connection.execute(sa.select(mms).where(mms.c.id.in_(ids))):
        if any(_lacks_content(part) for part in parts[row.id]):
            users.add(row.user_id)
        of_message = _first_message(parts[row.id])
        old, new = old_rule(of_message), new_rule(of_message)
        if row.body == old != new:
            key = _key(row, new) if row.hash == _key(row, old) else row.hash
            changes.append({'message': row.id, 'user': row.user_id, 'new': new, 'old_key': row.hash, 'key': key})
    if not changes:
        return users

    taken = set()
    for user in {change['user'] for change in changes}:
        in_use = mms.c.user_id == user, mms.c.hash.in_([change['key'] for change in changes])
        taken.update((user, key) for key in connection.scalars(sa.select(mms.c.hash).where(*in_use)))
    for change in changes:
        if (change['user'], change['key']) in taken:
            change['key'] = change['old_key']
        taken.add((change['user'], change['key']))
    connection.execute(
        sa.update(mms)
        .where(mms.c.id == sa.bindparam('message'))
        .values(body=sa.bindparam('new'), hash=sa.bindparam('key')),
        [{name: change[name] for name in ('message', 'new', 'key')} for change in changes],
    )
    return users


def _lacks_content(part: sa.Row) -> bool:
    """Whether the backup may have content for this part that isn't stored. A plain text can really be empty."""
    if not part.content_type.startswith('text/') or part.has_data or part.text not in (None, '', 'null'):
        return False
    return part.text == 'null' or part.content_type.split(';')[0].strip() != 'text/plain'


def _first_message(parts: list) -> list:
    """The parts of one message. Several with the same key are stored as one, with the parts of each after another.

    They are numbered in each message, so the next one begins where the numbers don't rise.
    """
    for position in range(1, len(parts)):
        if parts[position].seq <= parts[position - 1].seq:
            return parts[:position]
    return parts


def _key(message: sa.Row, body: str | None) -> str:
    fields = message.date_ms, message.normalized_address, message.msg_box, body
    return hashlib.sha256('|'.join(map(str, fields)).encode('utf-8')).hexdigest()


# How the import makes the text of a message, before this version and in it. Only types in small letters count


def _text_with_placeholders(parts: list) -> str | None:
    texts = [part.text or '' for part in parts if part.content_type.startswith('text/')]
    return '\n'.join(texts) if texts else None


def _text(parts: list) -> str | None:
    texts = [part.text for part in parts if part.content_type.startswith('text/')]
    texts = [text for text in texts if text not in (None, '', 'null')]
    return '\n'.join(texts) if texts else None
