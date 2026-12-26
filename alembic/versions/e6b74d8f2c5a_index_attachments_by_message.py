"""index attachments by the message they belong to

Revision ID: e6b74d8f2c5a
Revises: d5a63c7e1b4f
Create Date: 2026-12-25

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e6b74d8f2c5a'
down_revision: Union[str, Sequence[str], None] = 'd5a63c7e1b4f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Let the database find a message's attachments without reading through everyone's."""
    op.create_index('ix_mms_parts_mms_id', 'mms_parts', ['mms_id'])


def downgrade() -> None:
    op.drop_index('ix_mms_parts_mms_id', table_name='mms_parts')
