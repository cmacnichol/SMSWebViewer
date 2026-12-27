"""Finds the contacts: everyone with texts, picture messages or calls, and the groups.

`owned` limits a query on a model to the messages or calls that the caller may read.
"""

from collections import defaultdict

from sqlalchemy import Select, func, literal, select, union, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from typing_extensions import TypedDict

from app.models.call import Call
from app.models.mms import MMS
from app.models.sms import SMS
from app.services.groups import NO_NAME, Member, Owned, group_name, list_members
from app.services.normalization import is_group

# Each kind of record with the number it is stored under and the number as it is in the backup
NUMBERS = (
    (SMS, SMS.normalized_address, SMS.address),
    (MMS, MMS.normalized_address, MMS.address),
    (Call, Call.normalized_number, Call.number),
)


class Contact(TypedDict):
    normalized_address: str
    display_name: str | None  # if no name is known, it is what the backup has instead, such as "(Unknown)"
    message_count: int
    last_message_date: int | None  # None if there are only calls
    call_count: int
    last_call_date: int | None  # None if there are only messages
    is_group: bool
    members: list[Member]  # only of a group


async def find_contacts(
    session: AsyncSession, owned: Owned, search: str | None = None, named: bool | None = None
) -> list[Contact]:
    """All contacts and groups, or those with this text in the name or number, also of a member.

    `named` limits them to those whose name is known, or isn't. A group counts as named if that of any member is known.

    The one with the latest message is first. Someone with only calls is where a message at the time of their last call
    would be. For everyone else the calls don't count, so the list has the order of the conversations.
    """
    contacts, in_messages, in_calls, texts = {}, {}, {}, defaultdict(list)
    for is_call, address, in_backup, name, count, latest in await session.execute(_counted(owned)):
        contact = contacts.setdefault(address, _empty(address))
        kind = "call" if is_call else "message"
        contact[f"{kind}_count"] += count
        contact[f"last_{kind}_date"] = max(latest, contact[f"last_{kind}_date"] or latest)
        contact["display_name"] = contact["display_name"] if name is None else name
        if name and name not in NO_NAME:
            (in_calls if is_call else in_messages)[address] = name
        texts[address].append((in_backup, name))

    names = in_calls | in_messages
    found = []
    for address, contact in contacts.items():
        if contact["is_group"]:
            contact["members"] = list_members(address, texts[address], names)
            contact["display_name"] = group_name(contact["members"])
            known = [member["name"] for member in contact["members"] if member["name"]]
        else:
            contact["display_name"] = names.get(address, contact["display_name"])
            known = [names[address]] if address in names else []
        if named is not None and named != bool(known):
            continue
        # The backup's own texts can have a name without telling whose it is
        searchable = (address, *known, *(text for both in texts[address] for text in both if text))
        if not search or any(search.casefold() in text.casefold() for text in searchable):
            found.append(contact)
    return sorted(found, key=last_active, reverse=True)


async def count_contacts(session: AsyncSession, owned: Owned) -> int:
    """How many contacts and groups there are in all."""
    addresses = (owned(select(address).distinct(), model) for model, address, _ in NUMBERS)
    return await session.scalar(select(func.count()).select_from(union(*addresses).subquery()))


def _counted(owned: Owned) -> Select:
    """The number of messages and calls, and the latest date, for each way that the backup has someone's number and name.

    They are sorted by name. If someone has several, the last one counts, as in the lists of members.
    """
    counted = union_all(
        *(
            owned(
                select(
                    literal(model is Call).label("is_call"),
                    address.label("address"),
                    in_backup.label("in_backup"),
                    model.contact_name.label("name"),
                    func.count().label("count"),
                    func.max(model.date_ms).label("latest"),
                ),
                model,
            ).group_by(address, in_backup, model.contact_name)
            for model, address, in_backup in NUMBERS
        )
    ).subquery()
    return select(counted).order_by(counted.c.name)


def _empty(address: str) -> Contact:
    return Contact(
        normalized_address=address,
        display_name=None,
        message_count=0,
        last_message_date=None,
        call_count=0,
        last_call_date=None,
        is_group=is_group(address),
        members=[],
    )


def last_active(contact: Contact) -> int:
    """The date that the contacts are sorted by."""
    return contact["last_call_date"] if contact["last_message_date"] is None else contact["last_message_date"]
