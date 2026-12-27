"""Phone number normalization (E.164) and SHA-256 hash utilities."""

import functools
import hashlib
from collections.abc import Iterable

import phonenumbers

GROUP_SEPARATOR = "~"  # the backup app writes this between the members of a group


def is_group(normalized_address: str) -> bool:
    """Whether this is the address of a thread with several people, as normalize_phone() writes it."""
    return GROUP_SEPARATOR in normalized_address


@functools.lru_cache(10_000)  # the same few numbers come up again and again, in imports and in the lists of members
def normalize_phone(raw: str, country_code: str = "US") -> str:
    """Normalize a phone number to E.164 format.

    A sender that has a name or an email address instead of a number keeps it as sent.
    Otherwise falls back to stripping non-digit characters (preserving leading +)
    when the number cannot be parsed or is invalid.

    A group has the normalized addresses of its members, sorted, so it is the same one whatever their order is and
    however their numbers are written. If only one member has an address, that is their ordinary address.
    """
    if not raw or not raw.strip():
        return raw or ""

    if GROUP_SEPARATOR in raw:
        members = {normalize_phone(member.strip(), country_code) for member in raw.split(GROUP_SEPARATOR)}
        return GROUP_SEPARATOR.join(sorted(members - {""}))

    if number := _valid_number(raw, country_code):
        return number

    # Fallback: strip non-numeric except leading +
    cleaned = raw.strip()
    digits = ("+" if cleaned.startswith("+") else "") + "".join(c for c in cleaned if c.isdigit())
    if not _has_name(cleaned) or (digits.startswith("+") and _valid_number(digits, country_code)):
        return digits  # the second case is a number with something after it, like +14155550101/TYPE=PLMN
    return cleaned


def only_sender(addresses: Iterable[str | None], country_code: str = "US") -> str | None:
    """The normalized address of the sender, or None if these addresses don't tell for certain who it is."""
    senders = {normalize_phone(address or "", country_code) for address in addresses if not _is_placeholder(address)}
    senders = {sender for sender in senders if any(map(str.isalnum, sender))}
    return senders.pop() if len(senders) == 1 and not any(map(is_group, senders)) else None


def _is_placeholder(address: str | None) -> bool:
    """Whether Android wrote this where the phone network should put the address of the sender."""
    return (address or "").strip().lower().startswith("insert-address-token")


def normalize_caller(raw: str, country_code: str = "US") -> str:
    """The same for the number of a call. A caller whose number was hidden has none.

    Very old backups have -1, -2 or -3 instead of such a number, for an unknown or private one or a payphone.
    """
    return "" if raw in ("-1", "-2", "-3") else normalize_phone(raw, country_code)


def _valid_number(text: str, country_code: str) -> str | None:
    try:
        parsed = phonenumbers.parse(text, country_code)
    except phonenumbers.NumberParseException:
        return None
    if phonenumbers.is_valid_number(parsed):
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    return None


def _has_name(address: str) -> bool:
    # The backup app writes "null" if there is no address
    return address != "null" and any(c.isalpha() or c == "@" for c in address)


def compute_hash(*fields) -> str:
    """Compute SHA-256 hash from composite fields for deduplication.

    Fields are joined with '|' separator before hashing.
    """
    composite = "|".join(str(f) for f in fields)
    return hashlib.sha256(composite.encode("utf-8")).hexdigest()
