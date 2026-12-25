"""Lightweight shell app served while the backend is still starting.

Imports only FastAPI + stdlib-light modules so ``backend/main.py`` can start
listening (static frontend splash + ``GET /api/domain/startup``) before the
heavy import chain (ONNX Runtime, SciPy, all REST routers) loads. The full
API is registered onto this same app afterwards by
``vcserver_rest_api.register_full_api``; until ``startup_status`` reports
ready, other ``/api/`` routes answer 503 ``startup_in_progress`` instead of
racing half-initialized managers.
"""

from __future__ import annotations

import json
import mimetypes

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from vcclient import startup_status
from vcclient.server.server_const import get_frontend_path

STARTUP_PATH = "/api/domain/startup"


class NoCacheMiddleware:
    """ASGI middleware setting Cache-Control: no-store on all HTTP responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_no_cache(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_no_cache)


class StartupGateMiddleware:
    """503 for API routes until startup completes (no-op once ready)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        gated = (
            scope["type"] in ("http", "websocket")
            and (path == "/api" or path.startswith("/api/"))
            and path != STARTUP_PATH
            and not startup_status.is_ready()
        )
        if not gated:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1013})  # try again later
            return
        snap = startup_status.snapshot()
        body = json.dumps(
            {
                "code": "startup_in_progress",
                "message": f"Backend is still starting: {snap['label']}",
                "details": {"stage": snap["stage"], "label": snap["label"], "progress": snap["progress"]},
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 503,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"retry-after", b"1"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def create_shell_api() -> FastAPI:
    """App with startup endpoint + static frontend; no heavy routers yet."""
    app = FastAPI(title="VCClient REST API", docs_url=None, redoc_url=None)
    app.add_middleware(StartupGateMiddleware)
    app.add_middleware(NoCacheMiddleware)

    @app.get(STARTUP_PATH, include_in_schema=False)
    def get_startup() -> dict:
        return startup_status.snapshot()

    # Windows registry can map .js to text/plain, which browsers reject for
    # module scripts (blank page). Pin the frontend asset MIME types.
    for ext, mime in {
        ".js": "text/javascript",
        ".mjs": "text/javascript",
        ".css": "text/css",
        ".wasm": "application/wasm",
        ".json": "application/json",
        ".svg": "image/svg+xml",
        ".html": "text/html",
    }.items():
        mimetypes.add_type(mime, ext, strict=True)
    app.mount("/", StaticFiles(directory=str(get_frontend_path()), html=True, check_dir=False), name="frontend")
    app.state.full_api_registered = False
    return app


def move_frontend_mount_last(app: FastAPI) -> None:
    """Keep the catch-all static mount behind routes registered after it."""
    routes = app.router.routes
    mounts = [route for route in routes if getattr(route, "name", None) == "frontend"]
    for mount in mounts:
        routes.remove(mount)
        routes.append(mount)
