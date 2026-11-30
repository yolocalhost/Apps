"""FastAPI application hosting the MCP endpoint and the memory UI."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.utilities.lifespan import combine_lifespans
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .config import Settings, get_settings
from .db import Database
from .llm import find_same
from .mcp_server import build_mcp
from .service import Conflict, MemoryError, MemoryService, NotFound, ValidationError
from .web.auth import SessionAuth
from .web.routes import (
    AuthRequired,
    CsrfInvalid,
    WebContext,
    attach_csrf_cookie,
    build_router,
    new_csrf_token,
    templates,
)

logger = logging.getLogger("aimemory")

STATIC_DIR = Path(__file__).with_name("web") / "static"
PURGE_INTERVAL_SECONDS = 3600


class BodySizeLimitMiddleware:
    """Reject request bodies larger than the configured limit."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                length = int(raw_length)
            except ValueError:
                length = 0
            if length > self.max_bytes:
                await self._too_large(send)
                return

        received = 0

        async def limited_receive() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _BodyTooLarge:
            await self._too_large(send)

    async def _too_large(self, send: Send) -> None:
        body = b'{"detail":"request body too large"}'
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class _BodyTooLarge(Exception):
    pass


def housekeeping(service: MemoryService, settings: Settings) -> None:
    """Delete expired memories, forget old saved versions, and back up when one is due."""
    removed = service.purge_expired()
    if removed:
        logger.info("purged %d expired memories", removed)
    pruned = service.prune_history(settings.history_days)
    if pruned:
        logger.info("forgot %d saved versions older than %d days", pruned, settings.history_days)
    backup = service.backup_if_due(
        settings.backup_path, settings.backup_keep, settings.backup_interval_hours
    )
    if backup:
        logger.info("backed up the database to %s", backup)


async def housekeeping_forever(service: MemoryService, settings: Settings) -> None:
    """Run housekeeping at startup and then every hour."""
    while True:
        try:
            await asyncio.to_thread(housekeeping, service, settings)
        except Exception:
            logger.exception("housekeeping failed")
        await asyncio.sleep(PURGE_INTERVAL_SECONDS)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(), format="%(levelname)s %(name)s: %(message)s"
    )

    database = Database(settings.db_path)
    database.migrate()
    same_as = batch_same_as = None
    if settings.llm_enabled and settings.llm_write_check:
        same_as = partial(find_same, settings)
        batch_same_as = partial(find_same, settings, timeout=settings.llm_timeout)
    service = MemoryService(
        database,
        same_as=same_as,
        batch_same_as=batch_same_as,
        parallel=settings.llm_parallel,
        backup_dir=settings.backup_path if settings.backup_keep else None,
    )

    secret = settings.resolve_session_secret()
    auth = SessionAuth(settings, secret)

    verifier = StaticTokenVerifier(
        tokens={settings.token: {"client_id": "local-agent", "scopes": []}}
    )
    mcp: FastMCP = build_mcp(service, auth=verifier)
    mcp_app = mcp.http_app(
        path="/mcp",
        host_origin_protection=True,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):  # noqa: ANN202
        purger = asyncio.create_task(housekeeping_forever(service, settings))
        try:
            async with combine_lifespans(mcp_app.lifespan)(app_instance):
                yield
        finally:
            purger.cancel()

    app = FastAPI(
        title="aimemory",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.db = database
    app.state.service = service
    app.state.auth = auth
    app.state.mcp = mcp
    app.state.web = WebContext(settings, auth, service)

    @app.middleware("http")
    async def csrf_and_cookie(request: Request, call_next):  # noqa: ANN001, ANN202
        request.state.csrf_token = new_csrf_token(request)
        response = await call_next(request)
        if not request.url.path.startswith("/mcp"):
            attach_csrf_cookie(request, response)
        return response

    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, object]:
        with database.connect() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "version": __version__, "memories": service.stats()["total"]}

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    router = build_router(WebContext(settings, auth, service))

    @app.exception_handler(AuthRequired)
    async def auth_required(request: Request, exc: AuthRequired) -> Response:
        from urllib.parse import quote

        return RedirectResponse(
            f"/login?next={quote(exc.target, safe='')}", status_code=status.HTTP_303_SEE_OTHER
        )

    @app.exception_handler(CsrfInvalid)
    async def csrf_invalid(request: Request, exc: CsrfInvalid) -> Response:
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "request": request,
                "user": auth.current_user(request),
                "auth_enabled": auth.enabled,
                "csrf_token": request.state.csrf_token,
                "flash": None,
                "kinds": (),
                "code": 400,
                "title": "That form expired",
                "message": "Reload the page and try again.",
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    @app.exception_handler(NotFound)
    async def not_found(request: Request, exc: NotFound) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": str(exc)}, status_code=404)
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "request": request,
                "user": auth.current_user(request),
                "auth_enabled": auth.enabled,
                "csrf_token": getattr(request.state, "csrf_token", ""),
                "flash": None,
                "kinds": (),
                "code": 404,
                "title": "Memory not found",
                "message": "It may have been deleted. Everything else is still on the list.",
            },
            status_code=404,
        )

    @app.exception_handler(Conflict)
    async def conflict(request: Request, exc: Conflict) -> Response:
        return JSONResponse(
            {"detail": str(exc), "code": exc.code}, status_code=status.HTTP_409_CONFLICT
        )

    @app.exception_handler(ValidationError)
    async def validation_error(request: Request, exc: ValidationError) -> Response:
        return JSONResponse(
            {"detail": str(exc), "code": exc.code},
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    app.include_router(router)

    # MCP is mounted last so the UI routes above win.
    app.mount("/", mcp_app)

    return app


def main() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        create_app(settings),
        host=settings.bind_host,
        port=settings.port,
        log_level=settings.log_level,
    )


__all__ = ["create_app", "main", "MemoryService", "MemoryError", "HTMLResponse"]
