"""Internal HTTP API of the jobs service."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header

from apiplatform.contracts import Job, JobSummary, SubmitJob
from apiplatform.core.background import Loop
from apiplatform.core.http import Lifecycle, create_service, require_internal
from apiplatform.core.telemetry import Telemetry
from apiplatform.jobs.store import JobStore

TenantId = Annotated[str, Header(alias="x-tenant-id")]


def create_app(
    store: JobStore,
    loops: list[Loop],
    *,
    internal_token: str,
    telemetry: Telemetry,
    max_body_bytes: int,
    closers: list | None = None,
) -> FastAPI:
    auth = require_internal(internal_token)
    app = create_service(
        "jobs",
        telemetry=telemetry,
        lifecycle=Lifecycle(loops, [*(closers or []), store.close]),
        max_body_bytes=max_body_bytes,
        metrics_auth=auth,
    )
    api = APIRouter(prefix="/internal", dependencies=[Depends(auth)])

    @api.post("/jobs")
    def submit(body: SubmitJob) -> Job:
        """Answers with an earlier job's id when the idempotency key was used before."""
        return store.submit(body)

    @api.get("/jobs")
    def recent(tenant_id: TenantId, limit: int = 20) -> list[JobSummary]:
        return store.recent(tenant_id, limit)

    @api.get("/jobs/{job_id}")
    def get(job_id: str, tenant_id: TenantId) -> Job:
        return store.get(tenant_id, job_id)

    app.include_router(api)
    return app
