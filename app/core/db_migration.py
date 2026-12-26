import logging
import uuid
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncConnection
from app.core.config import get_settings
from app.core.security import get_password_hash

logger = logging.getLogger(__name__)

BASELINE_REVISION = "a85115d10dba"


async def recorded_revision(conn: AsyncConnection) -> str | None:
    """The migration the database says it is at, or None if it doesn't say."""
    return await conn.run_sync(lambda sync_conn: MigrationContext.configure(sync_conn).get_current_revision())


def _column_names(conn: Connection, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(conn).get_columns(table)}


async def bootstrap_legacy_schema(conn: AsyncConnection):
    """Upgrades a pre-alembic legacy database to the baseline schema."""
    if conn.dialect.name == "sqlite":
        # Without this, SQLite would keep the first changes if a later one failed
        await conn.exec_driver_sql("BEGIN IMMEDIATE")

    await conn.run_sync(_create_account_tables)

    tables_to_migrate = ["sms", "mms", "calls", "app_config"]
    for table in tables_to_migrate:
        if "user_id" not in await conn.run_sync(_column_names, table):
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN user_id VARCHAR REFERENCES users(id)"))

    existing = await conn.run_sync(_column_names, "app_config")
    for col in ["last_sms_modified", "last_calls_modified", "last_sync_status", "last_sync_time", "last_sync_error", "last_sync_stats", "sync_schedule"]:
        if col not in existing:
            default = "'0 2 * * *'" if col == "sync_schedule" else "NULL"
            await conn.execute(text(f"ALTER TABLE app_config ADD COLUMN {col} VARCHAR DEFAULT {default}"))

    if conn.dialect.name == "postgresql":
        alter_statements = [
            "ALTER TABLE calls ALTER COLUMN number TYPE TEXT",
            "ALTER TABLE calls ALTER COLUMN normalized_number TYPE TEXT",
            "ALTER TABLE calls ALTER COLUMN contact_name TYPE TEXT",
            "ALTER TABLE sms ALTER COLUMN address TYPE TEXT",
            "ALTER TABLE sms ALTER COLUMN normalized_address TYPE TEXT",
            "ALTER TABLE sms ALTER COLUMN contact_name TYPE TEXT",
            "ALTER TABLE sms ALTER COLUMN service_center TYPE TEXT",
            "ALTER TABLE mms ALTER COLUMN address TYPE TEXT",
            "ALTER TABLE mms ALTER COLUMN normalized_address TYPE TEXT",
            "ALTER TABLE mms ALTER COLUMN contact_name TYPE TEXT",
            "ALTER TABLE mms ALTER COLUMN ct_t TYPE TEXT",
            "ALTER TABLE mms_parts ALTER COLUMN name TYPE TEXT",
            "ALTER TABLE mms_parts ALTER COLUMN content_type TYPE TEXT"
        ]
        for stmt in alter_statements:
            await conn.execute(text(stmt))


def _create_account_tables(conn: Connection):
    """Versions 1.0.x had no accounts, so create what the baseline migration does for them."""
    op = Operations(MigrationContext.configure(conn))
    tables = sa.inspect(conn).get_table_names()

    if "users" not in tables:
        op.create_table(
            "users",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("username", sa.String(), nullable=False),
            sa.Column("password_hash", sa.String(), nullable=True),
            sa.Column("oidc_sub", sa.String(), nullable=True),
            sa.Column("role", sa.String(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_users_oidc_sub", "users", ["oidc_sub"], unique=True)
        op.create_index("ix_users_username", "users", ["username"], unique=True)

    if "api_tokens" not in tables:
        op.create_table(
            "api_tokens",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("user_id", sa.String(), nullable=True),
            sa.Column("token_hash", sa.String(), nullable=False),
            sa.Column("is_global", sa.Boolean(), nullable=False),
            sa.Column("description", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_api_tokens_token_hash", "api_tokens", ["token_hash"], unique=True)


async def repair_missing_columns(conn: AsyncConnection):
    """Add the columns that the recorded revision says are there but aren't.

    Versions 1.2.0 to 1.3.4 marked databases from before Alembic as up to date without running the
    migrations below. On SQLite, a migration that was cut short also leaves columns that the recorded
    revision doesn't include, which would make `alembic upgrade` fail on them. That is finished here.
    """
    await conn.run_sync(_repair_missing_columns)


def _repair_missing_columns(conn: Connection):
    # The migrations those versions skipped, in order, with the columns each one adds
    skipped_migrations = [
        ("b3f29a1c8e7d", "api_tokens", [
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        ]),
        ("c4f30b2d9f8e", "app_config", [
            sa.Column("notification_urls", sa.Text(), nullable=True),
            sa.Column("notify_on_success", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("notify_on_failure", sa.Boolean(), nullable=False, server_default="1"),
        ]),
    ]
    context = MigrationContext.configure(conn)
    op = Operations(context)
    revision = context.get_current_revision()
    earlier_revisions = {BASELINE_REVISION}

    for migration, table, columns in skipped_migrations:
        existing = _column_names(conn, table)
        missing = [column for column in columns if column.name not in existing]
        # Any revision that isn't an earlier one is this migration or a later one
        recorded = revision not in earlier_revisions
        if not recorded and len(missing) == len(columns):
            return  # it hasn't run yet, so `alembic upgrade` will run it

        for column in missing:
            logger.warning(f"Adding column {table}.{column.name}, which migration {migration} should have added.")
            op.add_column(table, column)
        if not recorded:
            conn.execute(text("UPDATE alembic_version SET version_num = :migration"), {"migration": migration})
            revision = migration
        earlier_revisions.add(migration)


async def run_multi_tenant_migration(conn: AsyncConnection):
    """
    Migrates legacy data to a Default Admin user.
    """
    tables_to_migrate = ["sms", "mms", "calls", "app_config"]

    # Check if users table has an admin user
    res = await conn.execute(text("SELECT id, password_hash FROM users WHERE role = 'admin' LIMIT 1"))
    admin_row = res.fetchone()
    
    default_password = get_password_hash("admin")
    
    if not admin_row:
        logger.info("No admin user found. Generating Default Admin user...")
        admin_id = str(uuid.uuid4())
        
        await conn.execute(
            text("INSERT INTO users (id, username, password_hash, role) VALUES (:id, :username, :password_hash, :role)"),
            {"id": admin_id, "username": "admin", "password_hash": default_password, "role": "admin"}
        )
        logger.info(f"Created Default Admin user with ID {admin_id}. The README says how to log in the first time.")
    else:
        admin_id = admin_row[0]
        if not admin_row[1]:
            # Admin exists but has no password hash (legacy migration)
            await conn.execute(
                text("UPDATE users SET password_hash = :password_hash WHERE id = :id"),
                {"password_hash": default_password, "id": admin_id}
            )
            logger.info("Gave the existing Default Admin user the default password, which is in the README.")
        
    # Always try to update legacy records (any records missing a user_id)
    # This ensures that if the admin user was created but records weren't migrated, they will be now.
    for table in tables_to_migrate:
        await conn.execute(
            text(f"UPDATE {table} SET user_id = :admin_id WHERE user_id IS NULL"),
            {"admin_id": admin_id}
        )
    logger.info("Migrated all unassigned legacy records to Default Admin.")
