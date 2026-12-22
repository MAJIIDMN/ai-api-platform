"""Internal HTTP API of the metering service."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, FastAPI

from apiplatform.contracts import IngestResult, UsageBatch, UsageReport
from apiplatform.core.errors import bad_request
from apiplatform.core.http import Lifecycle, create_service, require_internal
from apiplatform.core.telemetry import Telemetry
from apiplatform.metering.store import MeteringStore


def create_app(
    store: MeteringStore, *, internal_token: str, telemetry: Telemetry, max_body_bytes: int
) -> FastAPI:
    auth = require_internal(internal_token)
    app = create_service(
        "metering",
        telemetry=telemetry,
        lifecycle=Lifecycle(closers=[store.close]),
        max_body_bytes=max_body_bytes,
        metrics_auth=auth,
    )
    api = APIRouter(prefix="/internal", dependencies=[Depends(auth)])

    @api.post("/events")
    def ingest(body: UsageBatch) -> IngestResult:
        return store.ingest(body.events)

    @api.get("/usage/{tenant_id}")
    def usage(tenant_id: str, start: datetime, end: datetime) -> UsageReport:
        if start.tzinfo is None or end.tzinfo is None:
            raise bad_request("start and end need a time zone, for example 2026-12-01T00:00:00Z.")
        if end < start:
            raise bad_request("end is before start.")
        return store.report(tenant_id, start, end)

    app.include_router(api)
    return app
