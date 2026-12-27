"""Runs the AI tools for an assistant that starts them itself, for example with docker exec: python -m app.mcp

The assistant sends its requests to standard input and reads the answers from standard output, so nothing else may
be written there. It passes an API token in MCP_API_TOKEN, which follows the same rules as over the network.
"""

import asyncio
import logging
import os
import sys

from fastapi import HTTPException, Request
from mcp import MCPError
from mcp_types import INVALID_REQUEST

from app.core.config import QUOTES_AND_SPACES
from app.core.mcp_server import MCP_RECHECK_SECONDS, check_mcp_token, mcp, use_access
from app.services import pipeline

logger = logging.getLogger("app.mcp")

NEW_TOKEN = """
1. Open SMS Web Viewer in your browser, click API Tokens in the menu, and generate a new token.
2. Put it in MCP_API_TOKEN. "Testing the MCP Server" in the README shows where.
3. Restart the AI assistant."""


def explain(refusal: HTTPException) -> str:
    what_to_do = NEW_TOKEN if refusal.status_code == 401 else " Then restart the AI assistant."
    return f"The API token in MCP_API_TOKEN was refused: {refusal.detail}{what_to_do}"


async def finish_syncs() -> None:
    """Wait for a sync that the assistant started. As over the network, it goes on without the assistant."""
    if pipeline._syncs:
        await asyncio.wait(pipeline._syncs)


async def main() -> None:
    token = os.environ.get("MCP_API_TOKEN", "").strip(QUOTES_AND_SPACES)
    if not token:
        raise SystemExit(f"The AI tools need an API token, but MCP_API_TOKEN is empty or not set.{NEW_TOKEN}")

    # What the check looks at in a request over the network
    headers = [(b"authorization", f"Bearer {token}".encode())]
    request = Request({"type": "http", "client": ("127.0.0.1", 0), "headers": headers})
    try:
        access = await check_mcp_token(request)
    except HTTPException as refusal:
        raise SystemExit(explain(refusal))
    use_access(access)

    async def problem() -> str | None:
        """Why the token can't be used any more, if so."""
        try:
            if await check_mcp_token(request) != access:
                return "The API token in MCP_API_TOKEN now has other rights. Restart the AI assistant to use them."
        except HTTPException as refusal:
            return explain(refusal)

    async def refuse_without_token(message, answer):
        if reason := await problem():
            raise MCPError(INVALID_REQUEST, reason)
        return await answer(message)

    async def stop_without_token():
        reason = None
        while not reason:
            await asyncio.sleep(MCP_RECHECK_SECONDS)
            try:
                reason = await problem()
            except Exception:
                logger.exception("Checking the API token failed.")
                reason = "The API token in MCP_API_TOKEN could not be checked. Restart the AI assistant to try again."
        print(reason, file=sys.stderr, flush=True)
        await finish_syncs()
        os._exit(1)  # an ordinary exit would wait for the assistant to send something

    mcp.middleware.append(refuse_without_token)
    checks = asyncio.create_task(stop_without_token())
    await mcp.run_stdio_async()
    checks.cancel()
    await finish_syncs()


if __name__ == "__main__":
    asyncio.run(main())
