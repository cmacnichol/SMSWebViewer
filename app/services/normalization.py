"""Phone number normalization (E.164) and SHA-256 hash utilities."""

import hashlib

import phonenumbers


def normalize_phone(raw: str, country_code: str = "US") -> str:
    """Normalize a phone number to E.164 format.

    A sender that has a name or an email address instead of a number keeps it as sent.
    Otherwise falls back to stripping non-digit characters (preserving leading +)
    when the number cannot be parsed or is invalid.
    """
    if not raw or not raw.strip():
        return raw or ""

    if number := _valid_number(raw, country_code):
        return number

    # Fallback: strip non-numeric except leading +
    cleaned = raw.strip()
    digits = ("+" if cleaned.startswith("+") else "") + "".join(c for c in cleaned if c.isdigit())
    if not _has_name(cleaned) or (digits.startswith("+") and _valid_number(digits, country_code)):
        return digits  # the second case is a number with something after it, like +14155550101/TYPE=PLMN
    return cleaned


def _valid_number(text: str, country_code: str) -> str | None:
    try:
        parsed = phonenumbers.parse(text, country_code)
    except phonenumbers.NumberParseException:
        return None
    if phonenumbers.is_valid_number(parsed):
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    return None


def _has_name(address: str) -> bool:
    # The backup app writes "null" if there is no address, and joins the members of a group with ~ (#60)
    return address != "null" and "~" not in address and any(c.isalpha() or c == "@" for c in address)


def compute_hash(*fields) -> str:
    """Compute SHA-256 hash from composite fields for deduplication.

    Fields are joined with '|' separator before hashing.
    """
    composite = "|".join(str(f) for f in fields)
    return hashlib.sha256(composite.encode("utf-8")).hexdigest()
