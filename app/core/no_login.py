"""Decides which requests are answered while login is turned off (AUTH_MODE=NONE).

Whatever reaches the app can then read and change everything, and any website can make the browser of someone
who opens it send requests to this app. So the app refuses requests that come from other websites. It also only
answers at the addresses in TRUSTED_HOSTS, because a website can give its own name the address of this app, and
then its requests seem to come from the app itself.

This is no protection against other people, who can send any headers they like. They must not be able to reach
the app at all.
"""

import re

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse

from app.core.config import get_settings

ADDRESS = re.compile(r"(\[[0-9a-f:.]+\]|[^\s:/@\[\]]+)(:\d*)?")  # a name, an IPv4 address or an [IPv6 address]
DEFAULT_PORTS = {"http": ":80", "https": ":443"}

OTHER_WEBSITE = """SMS Web Viewer refused this request, because it seems to come from another website.

Login is turned off (AUTH_MODE=NONE), so other websites could otherwise read and change your messages.

If you clicked something in the app itself, and use a proxy in front of it: the proxy must pass on the Host
header as the browser sent it, including the port, and its name must be in the app's TRUSTED_HOSTS setting.
"""


def _untrusted_host(name: str) -> str:
    return f"""SMS Web Viewer doesn't answer at this address{f": {name}" if name else "."}

Login is turned off (AUTH_MODE=NONE), so the app only answers at the addresses in its TRUSTED_HOSTS setting.

If this is your app, open it at one of those, add this address to TRUSTED_HOSTS, or turn login on with
AUTH_MODE=BASIC. The README explains when to do what.
"""


def _host_name(address: str) -> str:
    """The name in an address such as localhost:8000, or nothing if it isn't one."""
    found = ADDRESS.fullmatch(address.strip().lower())
    return found[1] if found else ""


class NoLoginGuard:
    """Refuses requests that a website could have sent, before they reach the rest of the app."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        # The health check says nothing about anyone, and must work whatever TRUSTED_HOSTS is
        if scope["type"] == "http" and scope["path"] != "/health" and get_settings().AUTH_MODE == "NONE":
            refusal = _refusal(scope["method"], Headers(scope=scope))
            if refusal:
                return await PlainTextResponse(refusal, status_code=403)(scope, receive, send)
        await self.app(scope, receive, send)


def _refusal(method: str, headers: Headers) -> str | None:
    trusted = {_host_name(address) for address in get_settings().TRUSTED_HOSTS.split(",")} - {""}
    # A proxy can add X-Forwarded-Host, but so can anyone else, so it is never used
    hosts = headers.getlist("host")
    host = hosts[0].strip().lower() if len(hosts) == 1 else ""
    if _host_name(host) not in trusted:
        return _untrusted_host(_host_name(host))

    # Opening the app through a link, or coming back to it from Google. The website can't see what is loaded.
    is_page_load = headers.get("sec-fetch-mode") == "navigate" and headers.get("sec-fetch-dest") == "document"
    if method == "GET" and is_page_load:
        return None

    # What the browser says about the website that sent this. Many programs that aren't browsers say nothing, and
    # neither do browsers if the app is on another computer and is opened without HTTPS.
    sent_from = headers.get("sec-fetch-site")
    if sent_from not in (None, "same-origin", "none"):
        return OTHER_WEBSITE
    origin = headers.get("origin")
    if origin is not None:
        scheme, _, address = origin.lower().partition("://")
        is_this_app = sent_from is not None or address == host.removesuffix(DEFAULT_PORTS.get(scheme, ""))
        if _host_name(address) not in trusted or not is_this_app:
            return OTHER_WEBSITE
    return None
