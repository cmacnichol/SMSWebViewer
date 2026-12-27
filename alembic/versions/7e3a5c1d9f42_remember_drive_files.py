"""remember which Drive files were imported

Revision ID: 7e3a5c1d9f42
Revises: 7d3a0b5e9c12
Create Date: 2026-12-27

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7e3a5c1d9f42'
down_revision: Union[str, Sequence[str], None] = '7d3a0b5e9c12'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = {'last_sms_modified': ('sms', 'mms'), 'last_calls_modified': ('calls',)}


def upgrade() -> None:
    """Make room for a row for each file, and note what is known about earlier syncs.

    Until now, last_sms_modified and last_calls_modified had the time of the newest file that was imported. The files
    aren't known here, so the next sync turns that into rows, see AppConfig. Other migrations have removed the time for
    those who have to read the newest file once more. For them, earlier_sync_time says which files were there.
    """
    op.add_column('app_config', sa.Column('earlier_sync_folder_id', sa.String(), nullable=True))
    op.add_column('app_config', sa.Column('earlier_sync_time', sa.String(), nullable=True))
    op.create_table(
        'drive_files',
        sa.Column('user_id', sa.String(), nullable=False),
        sa.Column('file_id', sa.String(), nullable=False),
        sa.Column('modified', sa.String(), nullable=False),
        sa.Column('is_backup', sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('user_id', 'file_id'),
    )
    op.execute("UPDATE app_config SET earlier_sync_folder_id = gdrive_sync_folder_id WHERE gdrive_sync_folder_id <> ''")
    for column, tables in TABLES.items():
        # Nothing was imported for someone who has no messages or calls. Those without an owner will belong to the admin.
        nothing = ' AND '.join(
            f'NOT EXISTS (SELECT 1 FROM {table} WHERE {table}.user_id = app_config.user_id OR {table}.user_id IS NULL)'
            for table in tables
        )
        op.execute(
            f"UPDATE app_config SET {column} = ''"
            f' WHERE earlier_sync_folder_id IS NOT NULL AND {column} IS NULL AND {nothing}'
        )
    op.execute(
        'UPDATE app_config SET earlier_sync_time = last_sync_time'
        " WHERE earlier_sync_folder_id IS NOT NULL AND last_sync_status = 'success'"
    )
    _find_time_of_last_import()


def _find_time_of_last_import() -> None:
    """Take the time of the newest message for those whose last sync failed, or who only seem to have one running.

    Syncs can have failed for weeks. Version 1.3.4 also often saves that a sync is running after it has succeeded.
    A file from before the newest message can't be newer than the last one that was imported.
    """
    bind = op.get_bind()
    configs = bind.execute(sa.text(
        'SELECT * FROM app_config WHERE earlier_sync_folder_id IS NOT NULL AND earlier_sync_time IS NULL'
        ' AND last_sync_time IS NOT NULL AND (last_sms_modified IS NULL OR last_calls_modified IS NULL)'
    ))
    for config in configs.mappings().all():
        # Dates in backups can be wrong, but the import wasn't later than the last sync
        times = [datetime.fromisoformat(config['last_sync_time']).timestamp() * 1000]
        for column, tables in TABLES.items():
            if config[column] is None:
                newest = [
                    bind.scalar(
                        sa.text(f'SELECT max(date_ms) FROM {table} WHERE user_id = :user_id OR user_id IS NULL'),
                        {'user_id': config['user_id']},
                    )
                    for table in tables
                ]
                times.append(max(time or 0 for time in newest))
        bind.execute(
            sa.text('UPDATE app_config SET earlier_sync_time = :time WHERE id = :id'),
            {'time': datetime.fromtimestamp(max(min(times), 0) / 1000, timezone.utc).isoformat(), 'id': config['id']},
        )


def downgrade() -> None:
    """Go back to one time for all files. Where it isn't known any more, the next sync reads the newest file again."""
    for column in TABLES:
        op.execute(f"UPDATE app_config SET {column} = NULL WHERE {column} = ''")
    op.drop_table('drive_files')
    op.drop_column('app_config', 'earlier_sync_time')
    op.drop_column('app_config', 'earlier_sync_folder_id')
