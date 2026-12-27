"""Bulk upsert logic with ON CONFLICT DO NOTHING for deduplication."""

from collections import defaultdict
from typing import Any

from sqlalchemy import bindparam, insert, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.sms import SMS
from app.models.mms import MMS, MMSPart
from app.models.call import Call
from app.services.xml_parser import NO_VALUE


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
    see add_missing_details.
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


async def add_missing_details(
    session: AsyncSession, user_id: str, messages: list[tuple[list[str], str | None, list[dict]]]
) -> tuple[set[int], int]:
    """Add the sender and the parts that messages which are already there don't have yet.

    Returns the ids of the messages that got a sender, and the number of parts.

    Each message comes with the hashes it can have, of which the first one that is in use counts, its sender if that is
    known, and its parts. A sender that is there stays. A part that is there without its data is completed, so that the
    message doesn't get a second one.
    """
    hashes = list({mms_hash for of_message, *_ in messages for mms_hash in of_message})
    kinds = {part["content_type"] for *_, parts in messages for part in parts}  # the others can be large, such as videos
    found, stored = {}, defaultdict(list)
    columns = MMSPart.id, MMSPart.mms_id, MMSPart.seq, MMSPart.content_type, MMSPart.text, MMSPart.data
    for i in range(0, len(hashes), 500):
        of_these = (MMS.user_id == user_id, MMS.hash.in_(hashes[i : i + 500]))
        for message in await session.execute(select(MMS.hash, MMS.id, MMS.sender).where(*of_these)):
            found[message.hash] = message
        if kinds:
            parts = select(*columns).join(MMSPart.mms).where(*of_these, MMSPart.content_type.in_(kinds))
            for part in await session.execute(parts.order_by(MMSPart.id)):
                stored[part.mms_id, part.content_type, _content(part.text, part.data)].append(part)

    senders, missing, completed = {}, [], []
    for of_message, sender, parts in messages:
        message = next(found[mms_hash] for mms_hash in of_message if mms_hash in found)
        if sender and not message.sender:
            senders.setdefault(message.id, sender)
        for part in parts:
            kind, content = part["content_type"], _content(part["text"], part["data"])
            if content is None or stored[message.id, kind, content]:
                continue
            empty = stored[message.id, kind, None]
            if part["data"] and empty:
                place = min(empty, key=lambda stored_part: stored_part.seq != part["seq"])  # its own, if that is there
                empty.remove(place)
                stored[message.id, kind, content].append(place)
                completed.append({"part_id": place.id, **part})
            else:
                missing.append({"mms_id": message.id, **part})
    if senders:
        table = MMS.__table__
        unknown = table.c.id == bindparam("message_id"), table.c.sender.is_(None)  # another import may have added it
        values = [{"message_id": message_id, "sender": sender} for message_id, sender in senders.items()]
        await session.execute(update(table).where(*unknown), values)
    if completed:
        table = MMSPart.__table__
        await session.execute(update(table).where(table.c.id == bindparam("part_id")), completed)
    if missing:
        await session.execute(insert(MMSPart.__table__), missing)
    return set(senders), len(completed) + len(missing)


async def forget_senders(session: AsyncSession, user_id: str, messages: list[list[str]]) -> set[int]:
    """Remove the sender of stored messages that can be from more than one person. Returns their ids.

    Each message comes with the hashes it can have, of which the first one that is in use counts.
    """
    hashes = list({mms_hash for of_message in messages for mms_hash in of_message})
    found = {}
    for i in range(0, len(hashes), 500):
        of_these = select(MMS.hash, MMS.id).where(MMS.user_id == user_id, MMS.hash.in_(hashes[i : i + 500]))
        found.update((message.hash, message.id) for message in await session.execute(of_these))
    ids = {next(found[mms_hash] for mms_hash in of_message if mms_hash in found) for of_message in messages}
    table = MMS.__table__
    statement = update(table).where(table.c.id == bindparam("message_id")).values(sender=None)
    await session.execute(statement, [{"message_id": message_id} for message_id in ids])
    return ids


def _content(text: str | None, data: bytes | None) -> str | bytes | None:
    return data or (None if text in NO_VALUE else text)


async def bulk_insert_calls(session: AsyncSession, records: list[dict]) -> int:
    """Insert Call records with deduplication."""
    return len(await bulk_upsert(session, Call, records))
