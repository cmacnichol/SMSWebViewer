"""Decides which files in the Google Drive folder a sync still has to import, and remembers those it is done with."""

import logging

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_maker
from app.models.config import AppConfig
from app.models.drive_file import DriveFile
from app.services.gdrive import ListedFile, list_files, use_drive

logger = logging.getLogger(__name__)


async def find_new_backups(user_id: str, folder_id: str) -> tuple[list[ListedFile], list[str]]:
    """Look in the folder for files that weren't imported yet, or that have changed since.

    Returns them in the order to import them, and the names of files that are known not to be backups.
    """
    sms, calls = await use_drive(
        user_id, lambda service: [list_files(service, folder_id, name) for name in ("sms", "calls")]
    )
    async with async_session_maker() as session:
        await _count_earlier_imports(session, user_id, folder_id, sms, calls)
        rows = await session.scalars(select(DriveFile).where(DriveFile.user_id == user_id))
        done = {(row.file_id, row.modified): row.is_backup for row in rows}
        await session.commit()

    listed = {file.id: file for file in (*calls, *sms)}.values()
    skipped = [file.name for file in listed if file.is_document or not done.get((file.id, file.modified), True)]
    new = [file for file in listed if not file.is_document and (file.id, file.modified) not in done]
    new.sort(key=_age)
    known = {file_id for file_id, _ in done}
    if not any(file.id in known for file in listed):
        # The first sync of a folder can take hours. Start with what people want to see first.
        newest = {max(some, key=_age) for name in ("sms", "calls") if (some := [f for f in new if f.kind == name])}
        new.sort(key=lambda file: file not in newest)
    logger.info(f"{len(new)} of {len(listed)} files in the Google Drive folder of user {user_id} are new.")
    return new, skipped


def _age(file: ListedFile) -> tuple[str, str]:
    return file.modified, file.name


async def _count_earlier_imports(
    session: AsyncSession, user_id: str, folder_id: str, sms: list[ListedFile], calls: list[ListedFile]
) -> None:
    """Remember the files that versions before 2.0 were done with. This happens once, see AppConfig."""
    config = await session.scalar(select(AppConfig).where(AppConfig.user_id == user_id).limit(1))
    if not config or config.earlier_sync_folder_id != folder_id:
        return
    earlier = []
    for files, last_modified, time in (
        (sms, config.last_sms_modified, config.earlier_sms_time),
        (calls, config.last_calls_modified, config.earlier_calls_time),
    ):
        if last_modified is None:
            until = time or ""
            seen = [file for file in files if not file.is_document and file.modified <= until]
            # Something else, such as a compressed copy, can be newer than the newest backup
            earlier += sorted(seen, key=lambda file: (file.name.lower().endswith(".xml"), _age(file)))[:-1]
        else:
            earlier += [file for file in files if file.modified <= last_modified]
    await _save(session, user_id, earlier)
    config.earlier_sync_folder_id = config.earlier_sms_time = config.earlier_calls_time = None
    config.last_sms_modified = config.last_calls_modified = None


async def remember(user_id: str, file: ListedFile, is_backup: bool = True) -> None:
    """Don't import this file again, unless it changes."""
    async with async_session_maker() as session:
        await _save(session, user_id, [file], is_backup)
        await session.commit()


async def _save(session: AsyncSession, user_id: str, files: list[ListedFile], is_backup: bool = True) -> None:
    if not files:
        return
    stmt = sqlite_insert(DriveFile) if session.bind.dialect.name == "sqlite" else pg_insert(DriveFile)
    stmt = stmt.on_conflict_do_update(
        index_elements=["user_id", "file_id"],
        set_={"modified": stmt.excluded.modified, "is_backup": stmt.excluded.is_backup},
    )
    rows = [
        {"user_id": user_id, "file_id": file.id, "modified": file.modified, "is_backup": is_backup} for file in files
    ]
    await session.execute(stmt, rows)
