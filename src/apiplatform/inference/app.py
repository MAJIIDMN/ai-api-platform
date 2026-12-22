"""Internal HTTP API of the inference service."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header

from apiplatform.contracts import (
    ChatRequest,
    ChatResponse,
    EmbeddingRequest,
    EmbeddingResponse,
    ModelList,
)
from apiplatform.core.background import Loop
from apiplatform.core.http import Lifecycle, create_service, require_internal
from apiplatform.core.telemetry import Telemetry
from apiplatform.inference.service import ModelService

TenantId = Annotated[str, Header(alias="x-tenant-id")]
UsageId = Annotated[str, Header(alias="x-usage-id")]


def create_app(
    models: ModelService,
    loops: list[Loop],
    *,
    internal_token: str,
    telemetry: Telemetry,
    max_body_bytes: int,
    closers: list | None = None,
) -> FastAPI:
    auth = require_internal(internal_token)
    app = create_service(
        "inference",
        telemetry=telemetry,
        lifecycle=Lifecycle(loops, [models.aclose, *(closers or [])]),
        max_body_bytes=max_body_bytes,
        metrics_auth=auth,
    )
    api = APIRouter(prefix="/internal", dependencies=[Depends(auth)])

    @api.post("/chat")
    async def chat(body: ChatRequest, tenant_id: TenantId, usage_id: UsageId) -> ChatResponse:
        answer = await models.chat(body, tenant_id=tenant_id, usage_id=usage_id)
        telemetry.tokens.labels(tenant_id, "prompt").inc(answer.usage.prompt_tokens)
        telemetry.tokens.labels(tenant_id, "completion").inc(answer.usage.completion_tokens)
        return answer

    @api.post("/embeddings")
    async def embeddings(
        body: EmbeddingRequest, tenant_id: TenantId, usage_id: UsageId
    ) -> EmbeddingResponse:
        answer = await models.embed(body, tenant_id=tenant_id, usage_id=usage_id)
        telemetry.tokens.labels(tenant_id, "prompt").inc(answer.usage.prompt_tokens)
        return answer

    @api.get("/models")
    async def list_models() -> ModelList:
        return models.models()

    app.include_router(api)
    return app
