"""protect google drive connections

Revision ID: 2d7c91e4a6b8
Revises: 08d96fab4e7c
Create Date: 2026-12-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2d7c91e4a6b8'
down_revision: Union[str, Sequence[str], None] = '08d96fab4e7c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Make room for new connections. encrypt_google_logins() encrypts the existing ones, because that takes a key."""
    op.add_column('app_config', sa.Column('gdrive_connection_id', sa.String(), nullable=True))
    op.create_table(
        'drive_attempts',
        sa.Column('state', sa.String(), nullable=False),
        sa.Column('browser', sa.String(), nullable=False),
        sa.Column('user_id', sa.String(), nullable=False),
        sa.Column('login_session_id', sa.String(), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('state'),
    )


def downgrade() -> None:
    op.drop_table('drive_attempts')
    op.drop_column('app_config', 'gdrive_connection_id')
