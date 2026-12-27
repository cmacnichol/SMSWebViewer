"""Tells browsers what the page may do, so that they refuse anything else, whatever ends up in it.

Only the app's own scripts run, nothing loads from other sites, and other sites can't show the app in a frame.
HTTPS is up to the reverse proxy, so nothing here asks browsers to insist on it.
"""

from starlette.datastructures import MutableHeaders

PAGE_POLICY = {
    "default-src": "'none'",
    "script-src": "'self'",
    "style-src": "'self' 'unsafe-inline'",  # the page has a <style> block and style attributes
    "img-src": "'self' data:",  # Bootstrap's stylesheet contains its own small pictures
    "font-src": "'self'",
    "media-src": "'self'",
    "connect-src": "'self'",
    "object-src": "'none'",
    "base-uri": "'none'",
    "form-action": "'self'",
    "frame-ancestors": "'none'",
}


def content_policy(**changes: str) -> str:
    """The policy of the page, or one with other values for some directives, such as script_src."""
    changed = {name.replace("_", "-"): value for name, value in changes.items()}
    return "; ".join(f"{name} {value}" for name, value in (PAGE_POLICY | changed).items())


HEADERS = {
    "Content-Security-Policy": content_policy(),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # Other sites never learn where someone came from. Not `no-referrer`, because browsers can then leave out the
    # Origin of a request to the app itself too, which NoLoginGuard checks.
    "Referrer-Policy": "same-origin",
}


class BrowserSecurity:
    """Adds these headers to every response, except those that it already has, such as the policy of an attachment."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                for name, value in HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)
