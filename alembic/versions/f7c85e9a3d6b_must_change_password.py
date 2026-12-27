"""mark accounts that must change their password

Revision ID: f7c85e9a3d6b
Revises: e6b74d8f2c5a
Create Date: 2026-12-26

"""
from typing import Sequence, Union

from alembic import op
import bcrypt
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f7c85e9a3d6b'
down_revision: Union[str, Sequence[str], None] = 'e6b74d8f2c5a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the mark, and set it for accounts that still have the default password of versions before 2.0."""
    op.add_column('users', sa.Column('must_change_password', sa.Boolean(), nullable=False, server_default='0'))
    connection = op.get_bind()
    for user_id, password_hash in connection.execute(sa.text('SELECT id, password_hash FROM users')).all():
        if _is_default_password(password_hash):
            connection.execute(
                sa.text('UPDATE users SET must_change_password = :yes WHERE id = :id'), {'yes': True, 'id': user_id}
            )


def _is_default_password(password_hash: str | None) -> bool:
    try:
        return bool(password_hash) and bcrypt.checkpw(b'admin', password_hash.encode())
    except ValueError:  # not a hash that anyone could log in with
        return False


def downgrade() -> None:
    op.drop_column('users', 'must_change_password')
