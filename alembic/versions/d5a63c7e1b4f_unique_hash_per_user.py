"""make message and call hashes unique per user

Revision ID: d5a63c7e1b4f
Revises: c4f30b2d9f8e
Create Date: 2026-12-25

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd5a63c7e1b4f'
down_revision: Union[str, Sequence[str], None] = 'c4f30b2d9f8e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ('sms', 'mms', 'calls')


def upgrade() -> None:
    """Let each user have their own copy of a message or call.

    Only indexes change, so no message is rewritten.
    """
    for table in TABLES:
        op.create_index(f'ix_{table}_user_id_hash', table, ['user_id', 'hash'], unique=True)
    _let_skipped_drive_backups_import_again()
    for table in TABLES:
        op.drop_index(f'ix_{table}_hash', table_name=table)


def _let_skipped_drive_backups_import_again() -> None:
    """Forget which Drive backup was imported last, for users who may be missing messages from it.

    A sync that skipped messages because another user had them still marked the backup as imported.
    Nothing records what was skipped, but it can't have happened to a user whose messages are the only
    ones here, so their next sync doesn't download the same backup again for nothing. A user with no
    messages counts as skipped too: the user who had them may have been deleted since.
    """
    connection = op.get_bind()
    for last_modified, tables in (('last_sms_modified', ('sms', 'mms')), ('last_calls_modified', ('calls',))):
        owners = set(connection.scalars(sa.text(' UNION '.join(f'SELECT user_id FROM {table}' for table in tables))))
        for config_id, user_id in connection.execute(sa.text('SELECT id, user_id FROM app_config')).all():
            if owners != {user_id}:
                connection.execute(
                    sa.text(f'UPDATE app_config SET {last_modified} = NULL WHERE id = :id'), {'id': config_id}
                )


def downgrade() -> None:
    """Go back to one copy per message or call, unless that would mean deleting someone's copy."""
    connection = op.get_bind()
    for table in TABLES:
        if connection.scalar(sa.text(f'SELECT hash FROM {table} GROUP BY hash HAVING COUNT(*) > 1 LIMIT 1')):
            raise RuntimeError(
                f'Nothing was changed. Two users have the same entry in "{table}", and the previous version '
                'can only keep one of them. Restore the backup you made before upgrading instead.'
            )
    for table in TABLES:
        op.create_index(f'ix_{table}_hash', table, ['hash'], unique=True)
    for table in TABLES:
        op.drop_index(f'ix_{table}_user_id_hash', table_name=table)
