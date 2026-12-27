"""Threads with several people, and the names of their members. See contacts.py for the list of them.

`owned` limits a query on a model to the messages or calls that the caller may read.
"""

from collections.abc import Callable, Collection, Iterable, Mapping

from sqlalchemy import ColumnElement, Select, func, select, union, union_all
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


async def members_of(session: AsyncSession, owned: Owned, addresses: Iterable[str]) -> dict[str, list[Member]]:
    """The members of each of these threads that is a group."""
    texts = {address: [] for address in addresses if is_group(address)}
    if texts:
        chosen = in_group if len(texts) > MOST_ADDRESSES else lambda column: column.in_(texts)
        for address, sent_to, names in await _listed_members(session, owned, chosen):
            if address in texts:
                texts[address].append((sent_to, names))
    # Someone has the same name here as in their own thread. If they have none, it comes from their calls
    people = {member for address in texts for member in address.split(GROUP_SEPARATOR)}
    names = await _names_of(session, owned, people)
    return {address: list_members(address, of_group, names) for address, of_group in texts.items()}


def list_members(address: str, texts: Iterable[tuple[str, str | None]], names: Mapping[str, str]) -> list[Member]:
    """The members of a group, those with a name first. `texts` has how its messages list them and their names.

    `names` has the names that people have by themselves, by address. For anyone else it comes from the group.
    """
    people, in_backup = address.split(GROUP_SEPARATOR), {}
    if not all(member in names for member in people):
        # If the messages have several names for someone, use the last one in the alphabet, as in ordinary threads
        in_backup = dict(sorted(pair for text in texts for pair in names_in_backup(*text).items()))
    members = [Member(address=member, name=names.get(member) or in_backup.get(member)) for member in people]
    return sorted(members, key=lambda member: (member["name"] is None, (member["name"] or "").casefold(), member["address"]))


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
    """How the messages in the chosen groups list the members and their names."""
    listed = (
        owned(select(model.normalized_address, model.address, model.contact_name), model).where(
            chosen(model.normalized_address)
        )
        for model in (SMS, MMS)
    )
    return await session.execute(union(*listed))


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
