"""Slows down whoever keeps trying passwords.

An address can fail 20 times in 5 minutes. While an account is under attack from many addresses, each of them only
gets 3 tries. Nobody can use up the tries of another address, so nobody can lock the owner out from elsewhere.

The counts are kept in memory. Each copy of the app has its own, and a restart clears them.
"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException

from app.core.proxies import parse_address

SECONDS = 5 * 60
FAILURES_PER_ADDRESS = 20
FAILURES_PER_ACCOUNT = 50  # from all addresses together. After that, the account is under attack
FAILURES_PER_ADDRESS_IN_AN_ATTACK = 3
MAX_COUNTS = 10_000


@dataclass
class Count:
    ends_at: float
    failures: int = 0


addresses: dict[str | bytes, Count] = {}
accounts: dict[str, Count] = {}


def _current_count(counts: dict, key: str | bytes) -> Count:
    """Return the count that is running for this key, or start one."""
    now = time.monotonic()
    while counts:
        oldest = next(iter(counts))  # they all last equally long, so it is also the first to end
        is_full = len(counts) >= MAX_COUNTS and key not in counts
        if counts[oldest].ends_at > now and not is_full:
            break
        del counts[oldest]
    return counts.setdefault(key, Count(now + SECONDS))


def count_failed_login(address: str, username: str) -> Callable[[], None]:
    """Count a login as failed before its password is checked, or refuse it if there were too many.

    Returns what to call if the password was right. Counting first means that many logins at the same moment
    don't get more tries. A refused login isn't counted, so it never makes the wait longer.
    """
    ip = parse_address(address)
    # An IPv6 connection has a whole /64 network of addresses to choose from
    by_address = _current_count(addresses, ip.packed[:8] if ip and ip.version == 6 else str(ip or address))
    limit = FAILURES_PER_ADDRESS
    if by_address.failures < limit:
        # Only now, or a blocked address could push out the counts of others with made-up names
        by_account = _current_count(accounts, username[:100])
        if by_account.failures >= FAILURES_PER_ACCOUNT:
            limit = FAILURES_PER_ADDRESS_IN_AN_ATTACK
    if by_address.failures >= limit:
        seconds = max(1, math.ceil(by_address.ends_at - time.monotonic()))
        minutes = math.ceil(seconds / 60)
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed logins. Try again in {minutes} minute{'s' if minutes > 1 else ''}.",
            headers={"Retry-After": str(seconds)},
        )

    by_address.failures += 1
    by_account.failures += 1

    def take_back() -> None:
        by_address.failures -= 1
        by_account.failures -= 1

    return take_back
