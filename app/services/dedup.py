"""Bulk upsert logic with ON CONFLICT DO NOTHING for deduplication."""

from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.sms import SMS
from app.models.mms import MMS, MMSPart
from app.models.call import Call


async def bulk_upsert(session: AsyncSession, model: Any, records: list[dict]) -> dict[str, int]:
    """Insert records with ON CONFLICT (user_id, hash) DO NOTHING, in the given order.

    Returns the id of each row inserted here, by hash. Rows that were already there, or that another
    import inserted first, are left out.
    """
    if not records:
        return {}

    table = model.__table__
    stmt = sqlite_insert(table) if session.bind.dialect.name == "sqlite" else pg_insert(table)
    stmt = stmt.on_conflict_do_nothing(index_elements=["user_id", "hash"]).returning(table.c.hash, table.c.id)
    # The records are given separately, because building a statement that contains them takes several times longer,
    # and nothing else is answered meanwhile
    result = await session.execute(stmt, records)
    return {row.hash: row.id for row in result}


async def bulk_insert_sms(session: AsyncSession, records: list[dict]) -> int:
    """Insert SMS records with deduplication."""
    return len(await bulk_upsert(session, SMS, records))


async def bulk_insert_mms(
    session: AsyncSession,
    records: list[dict],
    user_id: str,
    parts_map: list[tuple[str, list[dict]]] | None = None,
) -> int:
    """Insert MMS records with deduplication, then insert associated parts.

    The caller must save both in one transaction. The parts of a message that is already there are not added,
    see add_missing_parts.
    """
    if not records:
        return 0

    # 1. Fetch existing hashes, to skip most of the work when a backup was imported before
    existing_hashes = set()
    all_hashes = [r["hash"] for r in records]
    for i in range(0, len(all_hashes), 500):
        batch_hashes = all_hashes[i : i + 500]
        result = await session.execute(
            select(MMS.hash).where(MMS.user_id == user_id, MMS.hash.in_(batch_hashes))
        )
        existing_hashes.update(result.scalars().all())

    # 2. Filter records to only those that are new
    new_records = [r for r in records if r["hash"] not in existing_hashes]
    if not new_records:
        return 0

    # 3. Insert new MMS records
    hash_to_id = await bulk_upsert(session, MMS, new_records)
    count = len(hash_to_id)

    # 4. Insert parts only for the records inserted here. Another import may have inserted some of new_records
    # since step 1, and their parts too. Two can overlap if the first one has lost its lock, see sync_lock.py.
    if parts_map and count > 0:
        # Prepare parts for bulk insert
        parts_to_insert = []
        for mms_hash, parts in parts_map:
            if mms_hash not in hash_to_id or not parts:
                continue
            mms_id = hash_to_id[mms_hash]
            for part in parts:
                parts_to_insert.append({"mms_id": mms_id, **part})

        if parts_to_insert:
            await session.execute(insert(MMSPart.__table__), parts_to_insert)

    return count


async def add_missing_parts(session: AsyncSession, user_id: str, parts_map: list[tuple[str, list[dict]]]) -> None:
    """Add the parts that messages which are already there don't have yet."""
    hashes = list({mms_hash for mms_hash, _ in parts_map})
    ids, stored = {}, set()
    for i in range(0, len(hashes), 500):
        of_these = (MMS.user_id == user_id, MMS.hash.in_(hashes[i : i + 500]))
        ids.update((await session.execute(select(MMS.hash, MMS.id).where(*of_these))).tuples().all())
        parts = select(MMSPart.mms_id, MMSPart.content_type, MMSPart.text, MMSPart.data).join(MMSPart.mms)
        stored.update((await session.execute(parts.where(*of_these))).tuples().all())

    missing = [
        {"mms_id": ids[mms_hash], **part}
        for mms_hash, parts in parts_map
        for part in parts
        if (ids[mms_hash], part["content_type"], part["text"], part["data"]) not in stored
    ]
    if missing:
        await session.execute(insert(MMSPart.__table__), missing)


async def bulk_insert_calls(session: AsyncSession, records: list[dict]) -> int:
    """Insert Call records with deduplication."""
    return len(await bulk_upsert(session, Call, records))
