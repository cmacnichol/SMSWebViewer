"""Finds out where a request comes from if it arrives through a reverse proxy.

The app sees the proxy's address, and usually no HTTPS. The proxy says in two headers what the browser's address is
and whether it used HTTPS, but anyone can send those headers. They are only believed if they come from an address in
TRUSTED_PROXIES.

This is the only place that reads them, so entrypoint.sh turns off uvicorn's own way of doing that.
"""

import functools
import logging
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network

from starlette.datastructures import Headers

from app.core.config import QUOTES_AND_SPACES, get_settings

logger = logging.getLogger(__name__)


@functools.cache
def trusted_networks(setting: str) -> tuple[IPv4Network | IPv6Network, ...]:
    """Read TRUSTED_PROXIES. The web app also does this when it starts, so that a mistake stops it."""
    entries = [entry.strip() for entry in setting.strip(QUOTES_AND_SPACES).split(",")]
    networks = []
    for entry in filter(None, entries):
        try:
            networks.append(ip_network(entry))
        except ValueError as error:
            raise SystemExit(
                f"The app did not start, because TRUSTED_PROXIES is wrong: {error}.\n"
                "It must be the addresses or networks of your reverse proxies, separated by commas, such as "
                "172.18.0.2 or 172.18.0.0/16. Names don't work. Leave it out if you have no reverse proxy."
            ) from None
    return tuple(networks)


def parse_address(text: str) -> IPv4Address | IPv6Address | None:
    try:
        address = ip_address(text.strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address  # the same computer can appear as ::ffff:192.0.2.1


def _is_trusted(address: IPv4Address | IPv6Address | None) -> bool:
    return address is not None and any(address in network for network in trusted_networks(get_settings().TRUSTED_PROXIES))


class TrustedProxies:
    """Gives the rest of the app, and the log, the address and the scheme that the browser used."""

    def __init__(self, app):
        self.app = app
        self.gave_hint = False

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            if "x-forwarded-for" in headers or "x-forwarded-proto" in headers:
                self._use(scope, headers)
        await self.app(scope, receive, send)

    def _use(self, scope, headers: Headers) -> None:
        address = parse_address(scope["client"][0])
        if not _is_trusted(address):
            if not self.gave_hint:
                self.gave_hint = True
                logger.warning(
                    f"Ignored the X-Forwarded headers in a request from {scope['client'][0]}, because that address "
                    "isn't in TRUSTED_PROXIES. If it belongs to your own reverse proxy, add it, or the app can't tell "
                    "visitors apart or see that they use HTTPS. The README explains how, under Reverse Proxy. "
                    "This is only logged once."
                )
            return

        if headers.get("x-forwarded-proto") in ("http", "https"):
            scope["scheme"] = headers["x-forwarded-proto"]
        # Each proxy adds the address it was called from at the end, so go back to the first one that isn't a proxy.
        # Whatever comes before that was sent by the visitor.
        for reported in reversed(",".join(headers.getlist("x-forwarded-for")).split(",")):
            previous = parse_address(reported)
            if previous is None or not _is_trusted(address):
                break
            address = previous
        scope["client"] = (str(address), 0)  # uvicorn's log also uses this
