"""give named senders their own threads

Revision ID: 08d96fab4e7c
Revises: f7c85e9a3d6b
Create Date: 2026-12-27

"""
import hashlib
from collections.abc import Callable
from typing import Sequence, Union

from alembic import op
import phonenumbers
import sqlalchemy as sa

from app.core.config import get_settings


# revision identifiers, used by Alembic.
revision: str = '08d96fab4e7c'
down_revision: Union[str, Sequence[str], None] = 'f7c85e9a3d6b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The address as sent, the normalized address, and what the duplicate key has after the date and that address
TABLES = {
    'sms': ('address', 'normalized_address', 'type', 'body'),
    'mms': ('address', 'normalized_address', 'msg_box', 'body'),
    'calls': ('number', 'normalized_number', 'type', 'duration'),
}
STEP = 1000  # how many senders or messages to handle at a time, which keeps the use of memory steady


def upgrade() -> None:
    """Store the name or email address of a sender that has one, instead of only the digits in it."""
    _change_named_senders(_digits, str.strip)


def downgrade() -> None:
    _change_named_senders(str.strip, _digits)


def _change_named_senders(old_rule: Callable[[str], str], new_rule: Callable[[str], str]) -> None:
    connection = op.get_bind()
    country = get_settings().DEFAULT_COUNTRY_CODE
    for name, columns in TABLES.items():
        table = sa.table(name, *map(sa.column, ('id', 'user_id', 'hash', 'date_ms', *columns)))
        sent = table.c[columns[0]]
        if connection.dialect.name == 'postgresql':
            # Without current statistics, as after restoring a backup, PostgreSQL may not use the index to look for keys
            # in use, which takes half a minute for every 1,000 messages in a large database
            connection.execute(sa.text(f'ANALYZE {name}'))
        # There are far fewer addresses than messages, and an index has them all
        addresses = connection.scalars(sa.select(sent).distinct()).all()
        for senders in _steps([address for address in addresses if _is_named_sender(address, country)]):
            for ids in _steps(connection.scalars(sa.select(table.c.id).where(sent.in_(senders))).all()):
                _change_messages(connection, table, columns, ids, old_rule, new_rule)


def _steps(items: Sequence) -> list[Sequence]:
    return [items[start : start + STEP] for start in range(0, len(items), STEP)]


def _change_messages(
    connection: sa.Connection, table: sa.TableClause, columns: tuple, ids: Sequence[int], old_rule: Callable, new_rule: Callable
) -> None:
    """Change the normalized address of these messages or calls, and the duplicate key that contains it.

    The new key is the one that importing the same backup again calculates, so that nothing is added twice. The key
    stays as it is if it wasn't made from what is stored here, or if another message has the new one already. That
    can only happen if a name contains the separator, and then the import finds that other message.
    """
    sent, normalized, *others = (table.c[column] for column in columns)
    messages = sa.select(table.c.id, table.c.user_id, table.c.hash, sent.label('sent'), normalized.label('stored'))
    messages = messages.add_columns(table.c.date_ms, *others).where(table.c.id.in_(ids))
    changes = []
    for row in connection.execute(messages):
        old, new, in_key = old_rule(row.sent), new_rule(row.sent), row[5:]
        # Any others were imported with another DEFAULT_COUNTRY_CODE, for which the address is a valid number
        if row.stored == old:
            new_key = _key(new, *in_key) if row.hash == _key(old, *in_key) else row.hash
            changes.append({'message': row.id, 'user': row.user_id, 'new': new, 'old_key': row.hash, 'key': new_key})
    if not changes:
        return

    taken = set()
    for user in {change['user'] for change in changes}:
        in_use = table.c.user_id == user, table.c.hash.in_([change['key'] for change in changes])
        taken.update((user, key) for key in connection.scalars(sa.select(table.c.hash).where(*in_use)))
    for change in changes:
        if (change['user'], change['key']) in taken:
            change['key'] = change['old_key']
        taken.add((change['user'], change['key']))
    connection.execute(
        sa.update(table)
        .where(table.c.id == sa.bindparam('message'))
        .values({normalized: sa.bindparam('new'), table.c.hash: sa.bindparam('key')}),
        [{name: change[name] for name in ('message', 'new', 'key')} for change in changes],
    )


def _key(normalized: str, date_ms: int, *others) -> str:
    return hashlib.sha256('|'.join(map(str, (date_ms, normalized, *others))).encode('utf-8')).hexdigest()


# The rest is how app/services/normalization.py works in this version


def _is_named_sender(address: str, country: str) -> bool:
    cleaned, digits = address.strip(), _digits(address)
    # "null" means that there is no address, and ~ joins the members of a group
    if cleaned == 'null' or '~' in cleaned or not any(c.isalpha() or c == '@' for c in cleaned):
        return False
    return not _is_valid_number(address, country) and not (digits.startswith('+') and _is_valid_number(digits, country))


def _is_valid_number(text: str, country: str) -> bool:
    try:
        return phonenumbers.is_valid_number(phonenumbers.parse(text, country))
    except phonenumbers.NumberParseException:
        return False


def _digits(address: str) -> str:
    """What all versions before this one stored for an address that isn't a valid number."""
    cleaned = address.strip()
    return ('+' if cleaned.startswith('+') else '') + ''.join(c for c in cleaned if c.isdigit())
