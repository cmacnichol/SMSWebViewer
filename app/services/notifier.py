"""Sends notifications to the addresses that users enter in Settings."""

import asyncio
import json
import logging
import re
import subprocess
import sys
from pathlib import Path

from app.core.config import get_settings

logger = logging.getLogger(__name__)

SENDER = Path(__file__).with_name("notification_sender.py")
SEND_SECONDS = 30  # for each notification
START_SECONDS = 30  # for the sender process to load Apprise, which is slow on a small computer

_at_once = asyncio.Semaphore(4)  # each sender process uses a fair amount of memory
_in_background = set()


def split_addresses(text: str | None) -> list[str]:
    """Split a list of Apprise addresses at the spaces and commas that have another address after them.

    An address can contain commas itself, as in mailto://...?to=ada@example.com,ben@example.com.
    Apprise's own `parse_urls` splits in the same places, but silently drops text before the first address.
    """
    parts = re.split(r"[\s,]+(?=[a-z0-9]{1,12}://)", text or "", flags=re.IGNORECASE)
    return [address for part in parts if (address := part.strip(" \t\r\n,"))]


def _label(number: int, address: str) -> str:
    """Name an address by its service only, because any other part can be a secret."""
    service = re.match(r"[a-z0-9]{1,12}://", address, re.IGNORECASE)
    return f"Address {number} ({service[0]}...)" if service else f"Address {number}"


async def send_notification(title: str, body: str, notification_urls: str | None) -> list[str]:
    """Send a message to every address in the list.

    Returns what went wrong, with a line for each address that failed, or an empty list if everything
    was sent. The lines contain no secrets. This never raises an error, and always ends within a minute
    or so of starting to send.
    """
    addresses = split_addresses(notification_urls)
    if not addresses:
        return ["There is no address to send to."]
    try:
        job = {
            "title": title,
            "body": body,
            "addresses": addresses,
            "allow_private": get_settings().ALLOW_PRIVATE_NOTIFICATION_ADDRESSES,
            "seconds": SEND_SECONDS,
        }
        async with _at_once:
            sender = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-P", str(SENDER)],
                input=json.dumps(job).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,  # Apprise's own messages, which can contain secrets
                timeout=START_SECONDS + SEND_SECONDS,
                check=True,
            )
        results = json.loads(sender.stdout)
    except Exception as error:
        logger.error(f"The process that sends notifications failed: {error!r}")
        results = ["The app couldn't send it. The app's log says why."] * len(addresses)

    problems = [
        f"{_label(number, address)}: {problem}"
        for number, (address, problem) in enumerate(zip(addresses, results), start=1)
        if problem
    ]
    if problems:
        logger.warning(f"{len(problems)} of {len(addresses)} notifications could not be sent. {' '.join(problems)}")
    return problems


def notify_in_background(title: str, body: str, notification_urls: str | None) -> None:
    """Send a message without making the caller wait. Problems are only logged."""
    if split_addresses(notification_urls):
        task = asyncio.create_task(send_notification(title, body, notification_urls))
        _in_background.add(task)  # asyncio itself doesn't stop a running task from being thrown away
        task.add_done_callback(_in_background.discard)
