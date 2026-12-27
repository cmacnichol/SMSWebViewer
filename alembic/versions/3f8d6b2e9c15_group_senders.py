"""store who sent each message in a group

Revision ID: 3f8d6b2e9c15
Revises: 6c2f9a4d8b01
Create Date: 2026-12-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3f8d6b2e9c15'
down_revision: Union[str, Sequence[str], None] = '6c2f9a4d8b01'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Make room for the sender. Earlier versions didn't store it, so only importing a backup again can fill it in."""
    op.add_column('mms', sa.Column('sender', sa.Text(), nullable=True))
    _let_drive_backups_import_again()


def downgrade() -> None:
    op.drop_column('mms', 'sender')


def _let_drive_backups_import_again() -> None:
    """Forget which Drive backup was imported last, for users who have received messages in a group.

    Their next sync then downloads the same backup again. Messages without an owner will belong to the admin.
    """
    connection = op.get_bind()
    received = "SELECT DISTINCT user_id FROM mms WHERE msg_box = 1 AND normalized_address LIKE '%~%'"
    users = set(connection.scalars(sa.text(received)))
    forget = sa.text('UPDATE app_config SET last_sms_modified = NULL WHERE id = :id')
    for config_id, user_id in connection.execute(sa.text('SELECT id, user_id FROM app_config')).all():
        if user_id in users or None in users:
            connection.execute(forget, {'id': config_id})
