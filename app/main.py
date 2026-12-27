"""FastAPI application entry point.

Configures lifespan (DB init), mounts API router,
MCP SSE transport, and static frontend files.
"""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router as main_router
from app.api.auth import router as gdrive_auth_router
from app.api.user_auth import router as user_auth_router
from app.api.gdrive import router as gdrive_router
from app.core.config import check_login_settings, get_settings, require_private_signing_key
from app.core.database import init_db
from app.core.mcp_server import mcp
from app.core.no_login import NoLoginGuard
from app.core.proxies import TrustedProxies, trusted_networks
from app.core.request_limits import RequestSizeLimit

logger = logging.getLogger(__name__)

# Checked here because only the web app signs and verifies logins. The worker doesn't need these settings.
check_login_settings(get_settings())
require_private_signing_key(get_settings())
trusted_networks(get_settings().TRUSTED_PROXIES)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: initialize DB on startup."""
    logger.info("Starting SMS Web Viewer...")
    
    settings = get_settings()
    if not settings.GCP_CLIENT_ID or not settings.GCP_CLIENT_SECRET:
        logger.warning("=" * 60)
        logger.warning("GCP OAuth Credentials are MISSING or MALFORMED in .env!")
        logger.warning("The application will run, but you will not be able to connect to Google Drive.")
        logger.warning("Please edit the .env file, add your Client ID and Secret, and restart the container.")
        logger.warning("=" * 60)
    else:
        logger.info("Google OAuth credentials found.")

    if settings.AUTH_MODE == "NONE":
        logger.warning("=" * 60)
        logger.warning("Login is turned off (AUTH_MODE=NONE).")
        logger.warning("Anyone who can reach this app can read and change everything in it.")
        logger.warning(f"It only answers at these addresses (TRUSTED_HOSTS): {settings.TRUSTED_HOSTS}")
        logger.warning("=" * 60)

    await init_db(web_app=True)
    yield
    logger.info("SMS Web Viewer shut down.")


app = FastAPI(
    title="SMS Web Viewer",
    description="SMS Backup & Restore viewer with Google Drive integration",
    version="2.0.0",
    lifespan=lifespan,
    openapi_url=None,  # FastAPI's own pages about the API don't ask for a login. See below for ours
)

app.add_middleware(RequestSizeLimit)
app.add_middleware(NoLoginGuard)
app.add_middleware(TrustedProxies)

# API routes
app.include_router(main_router)
app.include_router(gdrive_auth_router)
app.include_router(user_auth_router)
app.include_router(gdrive_router)

import uuid

import anyio
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from mcp.server.sse import SseServerTransport

from app.core.database import async_session_maker
from app.core.mcp_server import mcp_is_global, mcp_user_id
from app.core.security import check_api_token, get_current_user

# How long a connection that only listens can outlast its token. Messages are refused at once.
MCP_RECHECK_SECONDS = 5

# The open connections by id, each with what check_mcp_token returned when it was opened
mcp_connections = {}


async def check_mcp_token(request: Request) -> tuple:
    """Return the token's id, owner and scope, or refuse the request the way the web API does."""
    async with async_session_maker() as db:
        api_token, user = await check_api_token(request, db)
        return api_token.id, user.id, api_token.is_global


async def sse_asgi_app(scope, receive, send):
    if scope["type"] != "http": return
    if scope["method"] != "GET":
        response = JSONResponse(status_code=405, content={"detail": "Method Not Allowed"})
        return await response(scope, receive, send)

    request = Request(scope, receive, send)
    access = await check_mcp_token(request)
    # The tools run with the values set here, not with those of the request that posts a message
    _, user_id, is_global = access
    mcp_user_id.set(user_id)
    mcp_is_global.set(is_global)
    logger.info(f"MCP client connected successfully via SSE (Token belonging to User ID: {user_id})")

    connection_id = uuid.uuid4().hex
    transport = SseServerTransport(f"/mcp/messages/{connection_id}")

    async def serve():
        async with transport.connect_sse(scope, receive, send) as streams:
            await mcp._mcp_server.run(
                streams[0],
                streams[1],
                mcp._mcp_server.create_initialization_options(),
            )

    async def may_continue():
        try:
            return not await request.is_disconnected() and await check_mcp_token(request) == access
        except HTTPException:
            return False

    mcp_connections[connection_id] = access, transport
    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(serve)
            await anyio.sleep(MCP_RECHECK_SECONDS)
            while await may_continue():
                await anyio.sleep(MCP_RECHECK_SECONDS)
            tasks.cancel_scope.cancel()
    finally:
        del mcp_connections[connection_id]

    logger.info(f"MCP connection ended (Token belonging to User ID: {user_id})")
    if not await request.is_disconnected():
        await send({"type": "http.response.body", "body": b"", "more_body": False})

app.mount("/mcp/sse", sse_asgi_app)

async def messages_asgi_app(scope, receive, send):
    if scope["type"] != "http": return
    if scope["method"] != "POST":
        response = JSONResponse(status_code=405, content={"detail": "Method Not Allowed"})
        return await response(scope, receive, send)

    request = Request(scope, receive, send)
    access = await check_mcp_token(request)
    connection_id = request.url.path.rpartition("/")[2]
    opened_with, transport = mcp_connections.get(connection_id, (None, None))
    # Only the token that opened the connection may use it, and only while its owner and scope are the same
    if opened_with != access:
        raise HTTPException(status_code=404, detail="Could not find session")
    await transport.handle_post_message(scope, receive, send)

app.mount("/mcp/messages", messages_asgi_app)


class PageFiles(StaticFiles):
    """Makes browsers ask for changes on each visit. Otherwise they can show the old page for weeks after an update."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"  # keep a copy, but check that it is still current
        return response


# Static files (frontend)
static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", PageFiles(directory=static_dir), name="static")


@app.get("/")
async def root():
    """Redirect root to the frontend."""
    # Browsers may still have the page of version 1.3.4 or earlier under the address without a version
    return RedirectResponse(url=f"/static/index.html?v={app.version}")


@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(get_current_user)])
async def api_description():
    return app.openapi()


@app.get("/docs", include_in_schema=False, dependencies=[Depends(get_current_user)])
async def api_docs():
    return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - Swagger UI")


@app.get("/redoc", include_in_schema=False, dependencies=[Depends(get_current_user)])
async def api_reference():
    return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")


@app.get("/health")
async def health():
    """Health check endpoint for Docker HEALTHCHECK."""
    return {"status": "ok"}
