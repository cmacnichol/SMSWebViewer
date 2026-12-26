"""Sends one notification with Apprise. notifier.py runs this file as a separate process, because:

- a send that hangs can be stopped, which Python can't do to a thread
- what Apprise logs can contain passwords and tokens, and here it never reaches the app's log
- the guard below can watch everything the process does, without affecting the rest of the app

It reads a job from stdin and writes a list with a result for each address: null if the message was
sent, or else the reason it wasn't. The reasons are all written here. None repeats what Apprise or the
service said, because that could contain a secret.
"""

import http
import ipaddress
import json
import logging
import os
import re
import smtplib
import socket
import ssl
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, wait

import apprise

# These show or log a message on the computer the app runs on, where nobody would see it
LOCAL_SERVICES = {"dbus", "glib", "gnome", "kde", "macosx", "qt", "syslog", "windows"}
PYTHON_FOLDERS = tuple(os.path.realpath(folder) + os.sep for folder in (sys.prefix, sys.base_prefix))

LOCAL = "This service only works on the computer the app runs on, so it can't be used here."
FILE = "It uses a file on the computer the app runs on, which isn't allowed."
PRIVATE = (
    "It leads to a private or local network address, which is refused by default. The owner of this app can "
    "allow these by setting ALLOW_PRIVATE_NOTIFICATION_ADDRESSES=true for both the web app and the worker."
)

# The first one that matches is used, so the general ones come last
CONNECTION_PROBLEMS = (
    (smtplib.SMTPAuthenticationError, "The mail server refused the user name or password."),
    (smtplib.SMTPRecipientsRefused, "The mail server refused the recipient."),
    (smtplib.SMTPException, "The mail server refused the message."),
    (ssl.SSLCertVerificationError, "The service's security certificate isn't trusted."),
    (ssl.SSLError, "No secure connection could be made. The service may only offer an unencrypted one."),
    (socket.gaierror, "Its host name can't be found."),
    (TimeoutError, "The service didn't answer in time."),
    (OSError, "No connection could be made."),
)

_send = threading.local()  # what went wrong in the send this thread is doing


def is_private(host) -> bool:
    """Whether this is anything but an address on the public internet."""
    try:
        ip = ipaddress.ip_address(str(host))
    except ValueError:
        return True  # a name, which could lead anywhere
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour
        if ip in ipaddress.ip_network("64:ff9b::/96"):  # reaches IPv4 from a network that only has IPv6
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner:
            ip = inner
        elif ip not in ipaddress.ip_network("2000::/3"):  # the only public range
            return True
    return not ip.is_global or ip.is_multicast


def _refuse(reason):
    _send.refused = reason
    raise PermissionError(reason)  # Apprise handles this like any failed connection


def guard(allow_private: bool):
    """Limit what this process can do from now on. This can't be undone.

    Python calls `check` just before each action. For a connection it is given the address that is
    really used, so redirects, and names that lead somewhere else each time, are covered too.
    """

    def check(event, args):
        if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
            host = args[1][0] if isinstance(args[1], tuple) else args[1]
            if host is not None and not allow_private and is_private(host):
                _refuse(PRIVATE)
        elif event == "open" and not isinstance(args[0], int):
            if not os.path.realpath(os.fsdecode(args[0])).startswith(PYTHON_FOLDERS):
                _refuse(FILE)
        elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"):
            _refuse(LOCAL)

    sys.addaudithook(check)


class ProblemRecorder(logging.Handler):
    """Works out what went wrong when Apprise logs it, which it does while handling the error."""

    def emit(self, record):
        status = re.search(r"\berror=(\d{3})\b", record.getMessage())
        if status:
            name = http.HTTPStatus(int(status[1])).phrase if int(status[1]) in set(http.HTTPStatus) else ""
            _send.problem = f"The service answered with error {status[1]} {name}".rstrip() + "."
            return

        errors, error = [], sys.exc_info()[1]
        while error and error not in errors:
            errors.append(error)
            error = error.__cause__ or error.__context__
        for kind, problem in CONNECTION_PROBLEMS:
            if any(isinstance(error, kind) for error in errors):
                _send.problem = problem
                return


def _why_not_understood(service) -> str:
    if service is None:
        return "Apprise doesn't know this kind of address. It should look like discord://webhook_id/webhook_token."
    if not service.enabled:
        return "This service needs extra software that the app doesn't include."
    return f"It is incomplete or has a mistake in it. Compare it with {service.setup_url}"


def send(address: str, title: str, body: str) -> str | None:
    """Send to one address. Returns why that failed, or None if it was sent."""
    _send.refused = _send.problem = None
    services = apprise.NotificationManager()
    schema = address.partition("://")[0].lower()
    if schema in LOCAL_SERVICES:
        return LOCAL
    try:
        service = apprise.Apprise.instantiate(address)
        if service is None:
            return _send.refused or _why_not_understood(services[schema] if schema in services else None)
        sender = apprise.Apprise()
        sender.add(service)
        # Naming the format makes Apprise escape characters such as < where a service needs that
        if sender.notify(title=title, body=body, body_format=apprise.NotifyFormat.TEXT):
            return None
    except Exception as error:
        return _send.refused or f"Something unexpected went wrong ({type(error).__name__})."
    return _send.refused or _send.problem or "The service didn't accept the message."


def main():
    job = json.loads(sys.stdin.buffer.read())
    logging.getLogger("apprise").addHandler(ProblemRecorder())
    list(apprise.NotificationManager().plugins())  # loads them all, before the guard is on
    guard(job["allow_private"])

    pool = ThreadPoolExecutor(max_workers=32)
    sends = [pool.submit(send, address, job["title"], job["body"]) for address in job["addresses"]]
    wait(sends, timeout=job["seconds"])
    late = f"The service didn't answer within {job['seconds']} seconds."
    print(json.dumps([one.result() if one.done() else late for one in sends]), flush=True)
    os._exit(0)  # without waiting for the late ones


if __name__ == "__main__":
    main()
