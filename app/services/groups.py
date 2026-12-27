"""Finds the threads with several people, and the names of their members.

`owned` limits a query on a model to the messages or calls that the caller may read.
"""

from collections import defaultdict
from collections.abc import Callable, Collection, Iterable

from sqlalchemy import ColumnElement, Select, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from typing_extensions import TypedDict

from app.core.config import get_settings
from app.models.call import Call
from app.models.mms import MMS
from app.models.sms import SMS
from app.services.normalization import GROUP_SEPARATOR, is_group, normalize_phone

NO_NAME = ("", "(Unknown)")  # what the backup app writes for someone who isn't in the phone's contacts
MOST_ADDRESSES = 1000  # that a query looks up. With more, reading them all is quicker, and databases have a limit

Owned = Callable[[Select, type], Select]


class Member(TypedDict):
    address: str
    name: str | None  # None if it isn't known


class Group(TypedDict):
    normalized_address: str
    members: list[Member]
    message_count: int
    last_message_date: int


def in_group(normalized_address: ColumnElement[str]) -> ColumnElement[bool]:
    """is_group() for a column."""
    return normalized_address.contains(GROUP_SEPARATOR)


def group_name(members: Iterable[Member]) -> str:
    return ", ".join(member["name"] or member["address"] for member in members)


def sender_name(sender: Member | None) -> str:
    return (sender["name"] or sender["address"]) if sender else "Unknown sender"


def names_in_backup(address: str, contact_name: str | None) -> dict[str, str]:
    """The names of a group's members by normalized address, as far as the backup tells whose they are.

    It has them in one text with commas. A name can contain a comma too, so they only count if there are as many as
    members.
    """
    members, names = address.split(GROUP_SEPARATOR), (contact_name or "").split(",")
    known = {}
    if len(members) == len(names):
        country = get_settings().DEFAULT_COUNTRY_CODE
        for member, name in zip(members, map(str.strip, names)):
            if name not in NO_NAME:
                member = normalize_phone(member.strip(), country)
                known[member] = max(name, known.get(member, name))
    return known


async def find_groups(session: AsyncSession, owned: Owned, search: str | None = None) -> list[Group]:
    """All groups, or those with this text in the name or number of a member. The one with the latest message is first."""
    groups, texts = {}, defaultdict(list)
    for address, sent_to, names, count, latest in await _listed_members(session, owned, in_group):
        group = groups.setdefault(address, Group(normalized_address=address, message_count=0, last_message_date=latest))
        group["message_count"] += count
        group["last_message_date"] = max(latest, group["last_message_date"])
        texts[address].append((sent_to, names))

    found = []
    for address, members in (await _with_names(session, owned, texts)).items():
        # The backup's own texts can have a name without telling whose it is
        searchable = (address, *(member["name"] for member in members), *(text for both in texts[address] for text in both))
        if not search or any(search.casefold() in (text or "").casefold() for text in searchable):
            found.append(groups[address] | {"members": members})
    return sorted(found, key=lambda group: group["last_message_date"], reverse=True)


async def members_of(session: AsyncSession, owned: Owned, addresses: Iterable[str]) -> dict[str, list[Member]]:
    """The members of each of these threads that is a group."""
    texts = {address: [] for address in addresses if is_group(address)}
    if texts:
        chosen = in_group if len(texts) > MOST_ADDRESSES else lambda column: column.in_(texts)
        for address, sent_to, names, *_ in await _listed_members(session, owned, chosen):
            if address in texts:
                texts[address].append((sent_to, names))
    return await _with_names(session, owned, texts)


async def senders_of(
    session: AsyncSession, owned: Owned, messages: Iterable, groups: dict[str, list[Member]]
) -> dict[int, Member]:
    """Who sent each of these picture messages, by its id. Those whose sender isn't known are left out.

    `groups` has the members of the groups that the messages are in, as members_of() returns them.
    """
    sent = {message.id: (message.normalized_address, message.sender) for message in messages if message.sender}
    members = {(group, member["address"]): member for group, people in groups.items() for member in people}
    # The members of a group can change, so there are messages from people who aren't in the list
    others = {sender for group, sender in sent.values() if (group, sender) not in members}
    names = await _names_of(session, owned, others)
    return {
        message_id: members.get((group, sender)) or Member(address=sender, name=names.get(sender))
        for message_id, (group, sender) in sent.items()
    }


async def _listed_members(session: AsyncSession, owned: Owned, chosen: Callable) -> Iterable:
    """How the messages in the chosen groups list the members and their names, with their number and latest date."""
    messages = union_all(
        *(
            owned(select(model.normalized_address, model.address, model.contact_name, model.date_ms), model).where(
                chosen(model.normalized_address)
            )
            for model in (SMS, MMS)
        )
    ).subquery()
    listed = messages.c.normalized_address, messages.c.address, messages.c.contact_name
    return await session.execute(select(*listed, func.count(), func.max(messages.c.date_ms)).group_by(*listed))


async def _with_names(
    session: AsyncSession, owned: Owned, groups: dict[str, list[tuple[str, str | None]]]
) -> dict[str, list[Member]]:
    """The members of each group, those with a name first. `groups` has how its messages list them and their names.

    Someone has the same name here as in their own thread. If they have none, it comes from their calls, and otherwise
    from the group.
    """
    people = {member for address in groups for member in address.split(GROUP_SEPARATOR)}
    names = await _names_of(session, owned, people)

    result = {}
    for address, texts in groups.items():
        people, in_backup = address.split(GROUP_SEPARATOR), {}
        if not all(member in names for member in people):
            # If the messages have several names for someone, use the last one in the alphabet, as in ordinary threads
            in_backup = dict(sorted(pair for text in texts for pair in names_in_backup(*text).items()))
        members = [Member(address=member, name=names.get(member) or in_backup.get(member)) for member in people]
        members.sort(key=lambda member: (member["name"] is None, (member["name"] or "").casefold(), member["address"]))
        result[address] = members
    return result


async def _names_of(session: AsyncSession, owned: Owned, people: set[str]) -> dict[str, str]:
    """The names that these people have in their own threads, or otherwise in their calls, by address."""
    names = await _own_names(session, owned, people, SMS.normalized_address, MMS.normalized_address)
    return await _own_names(session, owned, people - names.keys(), Call.normalized_number) | names


async def _own_names(session: AsyncSession, owned: Owned, people: Collection[str], *columns) -> dict[str, str]:
    """The names that these people have in their own threads or calls, by address. It can include other people."""
    if not people:
        return {}
    all_people = len(people) > MOST_ADDRESSES
    found = union_all(
        *(
            owned(select(column.label("address"), column.class_.contact_name), column.class_).where(
                ~in_group(column) if all_people else column.in_(people), column.class_.contact_name.not_in(NO_NAME)
            )
            for column in columns
        )
    ).subquery()
    stmt = select(found.c.address, func.max(found.c.contact_name)).group_by(found.c.address)
    return dict((await session.execute(stmt)).tuples().all())
