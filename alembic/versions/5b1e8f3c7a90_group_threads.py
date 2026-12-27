"""rebuild group threads

Revision ID: 5b1e8f3c7a90
Revises: 08d96fab4e7c
Create Date: 2026-12-27

"""
import functools
import hashlib
from collections.abc import Callable
from typing import Sequence, Union

from alembic import op
import phonenumbers
import sqlalchemy as sa

from app.core.config import get_settings


# revision identifiers, used by Alembic.
revision: str = '5b1e8f3c7a90'
down_revision: Union[str, Sequence[str], None] = '08d96fab4e7c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The address as sent, the normalized address, and what the duplicate key has after the date and that address
TABLES = {
    'sms': ('address', 'normalized_address', 'type', 'body'),
    'mms': ('address', 'normalized_address', 'msg_box', 'body'),
    'calls': ('number', 'normalized_number', 'type', 'duration'),
}
STEP = 1000  # how many groups or messages to handle at a time, which keeps the use of memory steady


def upgrade() -> None:
    """Store the members of a group, instead of one long number made of all their digits."""
    _change_groups(_as_one_number, _members)


def downgrade() -> None:
    _change_groups(_members, _as_one_number)


def _change_groups(old_rule: Callable[[str, str], str], new_rule: Callable[[str, str], str]) -> None:
    connection = op.get_bind()
    for name, columns in TABLES.items():
        table = sa.table(name, *map(sa.column, ('id', 'user_id', 'hash', 'date_ms', 'contact_name', *columns)))
        sent = table.c[columns[0]]
        # There are far fewer groups than messages, and an index has them all
        groups = connection.scalars(sa.select(sent).where(sent.contains('~')).distinct()).all()
        if groups and connection.dialect.name == 'postgresql':
            # Without current statistics, as after restoring a backup, PostgreSQL may not use the index to look for keys
            # in use, which takes half a minute for every 1,000 messages in a large database
            connection.execute(sa.text(f'ANALYZE {name}'))
        for some in _steps(groups):
            for ids in _steps(connection.scalars(sa.select(table.c.id).where(sent.in_(some))).all()):
                _change_messages(connection, table, columns, ids, old_rule, new_rule)


def _steps(items: Sequence) -> list[Sequence]:
    return [items[start : start + STEP] for start in range(0, len(items), STEP)]


def _change_messages(
    connection: sa.Connection, table: sa.TableClause, columns: tuple, ids: Sequence[int], old_rule: Callable, new_rule: Callable
) -> None:
    """Change the normalized address of these messages or calls, and the duplicate key that contains it.

    The new key is the one that importing the same backup again calculates, so that nothing is added twice. The key
    stays as it is if it wasn't made from what is stored here, or if another message has the new one already. That can
    happen if the backups had the same message with the members in another order. Both stay, and the import finds the
    one with the new key.
    """
    country = get_settings().DEFAULT_COUNTRY_CODE
    sent, normalized, *others = (table.c[column] for column in columns)
    messages = sa.select(table.c.id, table.c.user_id, table.c.hash, table.c.contact_name, sent.label('sent'))
    messages = messages.add_columns(normalized.label('stored'), table.c.date_ms, *others).where(table.c.id.in_(ids))
    changes = []
    for row in connection.execute(messages):
        old, new, in_key = old_rule(row.sent, country), new_rule(row.sent, country), row[6:]
        # Any others were imported with another DEFAULT_COUNTRY_CODE, for which the digits together make another number
        if row.stored == old:
            new_key = _key(new, *in_key) if row.hash == _key(old, *in_key) else row.hash
            change = {'message': row.id, 'user': row.user_id, 'new': new, 'old_key': row.hash, 'key': new_key}
            changes.append(change | {'name': _name(row.sent, row.contact_name, country)})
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
        .values(
            {
                normalized: sa.bindparam('new'),
                table.c.hash: sa.bindparam('key'),
                table.c.contact_name: sa.bindparam('name'),
            }
        ),
        [{name: change[name] for name in ('message', 'new', 'key', 'name')} for change in changes],
    )


def _key(normalized: str, date_ms: int, *others) -> str:
    return hashlib.sha256('|'.join(map(str, (date_ms, normalized, *others))).encode('utf-8')).hexdigest()


# The rest is how app/services/normalization.py and groups.py work in this version


@functools.lru_cache(STEP)  # a group can have thousands of messages
def _members(address: str, country: str) -> str:
    members = {_normalized(member.strip(), country) for member in address.split('~')}
    return '~'.join(sorted(members - {''}))


def _name(address: str, contact_name: str | None, country: str) -> str | None:
    """The name to store. It only changes for a message with one person, who may be listed twice, with a name each time."""
    person = _members(address, country)
    if '~' in person or ',' not in (contact_name or ''):
        return contact_name
    members, names = address.split('~'), contact_name.split(',')
    known = {
        name.strip()
        for member, name in zip(members, names)
        if len(members) == len(names)
        and name.strip() not in ('', '(Unknown)')
        and _normalized(member.strip(), country) == person
    }
    return max(known, default='(Unknown)')


def _normalized(address: str, country: str) -> str:
    digits = _digits(address)
    if number := _valid_number(address, country):
        return number
    if address == 'null' or not any(c.isalpha() or c == '@' for c in address):
        return digits
    return digits if digits.startswith('+') and _valid_number(digits, country) else address


def _valid_number(text: str, country: str) -> str | None:
    try:
        number = phonenumbers.parse(text, country)
    except phonenumbers.NumberParseException:
        return None
    if phonenumbers.is_valid_number(number):
        return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
    return None


@functools.lru_cache(STEP)
def _as_one_number(address: str, country: str) -> str:
    """What all versions before this one stored for a group. Its digits together can look like one valid number."""
    return _valid_number(address, country) or _digits(address)


def _digits(address: str) -> str:
    cleaned = address.strip()
    return ('+' if cleaned.startswith('+') else '') + ''.join(c for c in cleaned if c.isdigit())
