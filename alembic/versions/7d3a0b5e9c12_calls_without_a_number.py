"""keep calls from hidden numbers together

Revision ID: 7d3a0b5e9c12
Revises: 3f8d6b2e9c15
Create Date: 2026-12-27

"""
import hashlib
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7d3a0b5e9c12'
down_revision: Union[str, Sequence[str], None] = '3f8d6b2e9c15'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# What very old backups have instead of a hidden number, and what all versions before this one stored for it
HIDDEN = {'-1': '1', '-2': '2', '-3': '3'}
STEP = 1000  # how many calls to handle at a time, which keeps the use of memory steady

calls = sa.table(
    'calls', *map(sa.column, ('id', 'user_id', 'hash', 'date_ms', 'number', 'normalized_number', 'type', 'duration'))
)


def upgrade() -> None:
    """Store calls from hidden numbers without a number, like the messages that have none."""
    _change_calls(HIDDEN, dict.fromkeys(HIDDEN, ''))


def downgrade() -> None:
    _change_calls(dict.fromkeys(HIDDEN, ''), HIDDEN)


def _change_calls(old: dict[str, str], new: dict[str, str]) -> None:
    connection = op.get_bind()
    ids = connection.scalars(sa.select(calls.c.id).where(calls.c.number.in_(HIDDEN)).order_by(calls.c.id)).all()
    if ids and connection.dialect.name == 'postgresql':
        # Without current statistics, as after restoring a backup, PostgreSQL may not use the index to look for keys in
        # use, which takes half a minute for every 1,000 calls in a large database
        connection.execute(sa.text('ANALYZE calls'))
    for start in range(0, len(ids), STEP):
        _change_some(connection, ids[start : start + STEP], old, new)


def _change_some(connection: sa.Connection, ids: Sequence[int], old: dict[str, str], new: dict[str, str]) -> None:
    """Change the normalized number of these calls, and the duplicate key that contains it.

    The new key is the one that importing the same backup again calculates, so that nothing is added twice. The key
    stays as it is if it wasn't made from what is stored here, or if another call has the new one already, such as one
    from an unknown and one from a private number at the same time. Then the import finds that other call.
    """
    changes = []
    for row in connection.execute(sa.select(calls).where(calls.c.id.in_(ids)).order_by(calls.c.id)):
        if row.normalized_number == old[row.number]:
            key = _key(row, new[row.number]) if row.hash == _key(row, old[row.number]) else row.hash
            changes.append({'call': row.id, 'user': row.user_id, 'new': new[row.number], 'old_key': row.hash, 'key': key})
    if not changes:
        return

    taken = set()
    for user in {change['user'] for change in changes}:
        in_use = calls.c.user_id == user, calls.c.hash.in_([change['key'] for change in changes])
        taken.update((user, key) for key in connection.scalars(sa.select(calls.c.hash).where(*in_use)))
    for change in changes:
        if (change['user'], change['key']) in taken:
            change['key'] = change['old_key']
        taken.add((change['user'], change['key']))
    connection.execute(
        sa.update(calls)
        .where(calls.c.id == sa.bindparam('call'))
        .values(normalized_number=sa.bindparam('new'), hash=sa.bindparam('key')),
        [{name: change[name] for name in ('call', 'new', 'key')} for change in changes],
    )


def _key(call: sa.Row, normalized: str) -> str:
    fields = call.date_ms, normalized, call.type, call.duration
    return hashlib.sha256('|'.join(map(str, fields)).encode('utf-8')).hexdigest()
