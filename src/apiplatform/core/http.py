"""The FastAPI shell every service shares: request ids, body limit, error format, metrics, auth."""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from apiplatform import __version__
from apiplatform.core.background import Loop
from apiplatform.core.errors import ApiError
from apiplatform.core.telemetry import CONTENT_TYPE, Telemetry

REQUEST_ID = "x-request-id"
INTERNAL_AUTH = "x-internal-token"
TENANT = "x-tenant-id"
USAGE_ID = "x-usage-id"
NOT_INTERNAL = "not_internal"

# The request being served, so that calls it makes to other services carry the same id.
current_request_id: ContextVar[str | None] = ContextVar("current_request_id", default=None)

log = logging.getLogger("apiplatform.http")


@dataclass
class Lifecycle:
    """What runs beside an app while it serves, and what to close afterwards."""

    loops: list[Loop] = field(default_factory=list)
    closers: list[Callable[[], Awaitable[None] | None]] = field(default_factory=list)

    @asynccontextmanager
    async def __call__(self, _: FastAPI) -> AsyncIterator[None]:
        tasks = [asyncio.create_task(loop.run(), name=loop.name) for loop in self.loops]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.close()

    async def close(self) -> None:
        for closer in self.closers:
            result = closer()
            if result is not None:
                await result


def bearer(request: Request) -> str | None:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() or None if scheme.lower() == "bearer" else None


def require_token(
    token: str, read: Callable[[Request], str | None], refusal: Callable[[], ApiError]
):
    """A dependency that compares a shared secret in constant time.

    `refusal` makes a new error each time: one that is raised again keeps every earlier traceback.
    """

    def check(request: Request) -> None:
        given = read(request) or ""
        if not hmac.compare_digest(given.encode(), token.encode()):
            raise refusal()

    return check


def require_internal(token: str):
    def refusal() -> ApiError:
        return ApiError(
            401, "Missing or wrong internal token.", type="authentication_error", code=NOT_INTERNAL
        )

    return require_token(token, lambda r: r.headers.get(INTERNAL_AUTH), refusal)


class _Edge:
    """Outermost middleware. `trust_ids` is for services that only the platform itself calls."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        service: str,
        telemetry: Telemetry,
        max_body_bytes: int,
        trust_ids: bool,
    ):
        self.app = app
        self.service = service
        self.telemetry = telemetry
        self.max_body_bytes = max_body_bytes
        self.trust_ids = trust_ids

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        headers = Headers(scope=scope)
        state = scope.setdefault("state", {})
        given = headers.get(REQUEST_ID) if self.trust_ids else None
        request_id = state["request_id"] = given or f"req_{uuid.uuid4().hex}"
        if self.trust_ids:
            state["tenant"] = headers.get(TENANT, "")
        status = 500
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self.max_body_bytes:
                raise HTTPException(413, f"Request body is over {self.max_body_bytes} bytes.")
            return message

        async def tagged_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID] = request_id
            await send(message)

        outer = current_request_id.set(request_id)
        try:
            await self.app(scope, limited_receive, tagged_send)
        finally:
            current_request_id.reset(outer)
            route = scope.get("route")
            self.telemetry.request_done(
                service=self.service,
                route=getattr(route, "path", "(unmatched)"),
                method=scope["method"],
                status=status,
                tenant=state.get("tenant", ""),
                request_id=request_id,
                started=started,
            )


def _describe(error: dict[str, Any]) -> str:
    where = ".".join(str(part) for part in error.get("loc", ())[1:])
    return f"{where}: {error.get('msg')}" if where else str(error.get("msg"))


def create_service(
    service: str,
    *,
    telemetry: Telemetry,
    lifecycle: Lifecycle,
    max_body_bytes: int,
    metrics_auth: Callable[[Request], None],
    trust_ids: bool = True,
    **fastapi: Any,
) -> FastAPI:
    app = FastAPI(
        title=f"ai-api-platform {service}", version=__version__, lifespan=lifecycle, **fastapi
    )
    app.state.lifecycle = lifecycle
    app.add_middleware(
        _Edge,
        service=service,
        telemetry=telemetry,
        max_body_bytes=max_body_bytes,
        trust_ids=trust_ids,
    )

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.status, headers=exc.headers)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException) -> JSONResponse:
        error = ApiError(exc.status_code, str(exc.detail), type="invalid_request_error")
        return JSONResponse(error.body(), status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = "; ".join(_describe(e) for e in exc.errors()[:3])
        error = ApiError(
            400, f"Invalid request: {details}", type="invalid_request_error", code="invalid_request"
        )
        return JSONResponse(error.body(), status_code=400)

    @app.exception_handler(Exception)
    async def _crash(request: Request, exc: Exception) -> JSONResponse:
        log.error(
            "unhandled error",
            exc_info=exc,
            extra={"service": service, "request_id": request.state.request_id},
        )
        error = ApiError(500, "Internal error.", type="server_error", code="internal_error")
        return JSONResponse(error.body(), status_code=500)

    @app.get("/healthz", tags=["operations"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": service}

    @app.get("/metrics", tags=["operations"], dependencies=[Depends(metrics_auth)])
    async def metrics() -> Response:
        """Prometheus text. It names tenants, so it needs a token."""
        return Response(telemetry.render(), media_type=CONTENT_TYPE)

    return app
