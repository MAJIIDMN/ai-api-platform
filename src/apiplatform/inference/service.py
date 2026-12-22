"""Model calls through gatewaykit. Every success leaves exactly one usage event in the outbox."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime

from gatewaykit.config import GatewayConfig
from gatewaykit.core.registry import EMBEDDERS
from gatewaykit.core.schemas import ChatCompletionRequest, estimate_tokens
from gatewaykit.gateway import Gateway

from apiplatform.contracts import (
    ChatRequest,
    ChatResponse,
    Embedding,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
    Model,
    ModelList,
    UsageEvent,
)
from apiplatform.core.background import Bulkhead
from apiplatform.core.errors import ApiError
from apiplatform.inference.outbox import Outbox


class ModelService:
    def __init__(
        self,
        config: GatewayConfig,
        outbox: Outbox,
        *,
        embedding_model: str,
        embedding_dim: int,
        max_concurrency: int,
        max_queue: int,
        clock: Callable[[], float] = time.time,
    ):
        if config.cache.exact or config.cache.semantic is not None:
            raise ValueError("turn the cache off: gatewaykit would share answers between tenants")
        if config.limits.require_key and config.limits.keys:
            raise ValueError("remove limits.keys: the platform checks keys before this service")
        config = config.model_copy(
            update={"limits": config.limits.model_copy(update={"require_key": False})}
        )
        self._gateway = Gateway(config)
        self._embedder = EMBEDDERS.create({"impl": "hashing", "dim": embedding_dim})
        self._embedding_model = embedding_model
        self._outbox = outbox
        self._clock = clock
        self._slots = Bulkhead(max_concurrency, max_queue, "The model")

    async def aclose(self) -> None:
        await self._gateway.aclose()

    def models(self) -> ModelList:
        names = [*self._gateway.model_names(), self._embedding_model]
        return ModelList(data=[Model(id=name) for name in names])

    async def chat(self, request: ChatRequest, *, tenant_id: str, usage_id: str) -> ChatResponse:
        upstream = ChatCompletionRequest(**request.model_dump(exclude_none=True))
        async with self._slots:
            result = await self._gateway.handle(upstream, None)
        answer = ChatResponse.model_validate(
            result.response.model_dump(include=set(ChatResponse.model_fields))
        )
        await self._record(
            usage_id,
            tenant_id,
            "chat",
            answer.model,
            answer.usage.prompt_tokens,
            answer.usage.completion_tokens,
        )
        return answer

    async def embed(
        self, request: EmbeddingRequest, *, tenant_id: str, usage_id: str
    ) -> EmbeddingResponse:
        if request.model != self._embedding_model:
            raise ApiError(
                404,
                f"The embedding model {request.model!r} does not exist.",
                type="invalid_request_error",
                code="model_not_found",
            )
        texts = request.texts()
        async with self._slots:
            vectors = await asyncio.to_thread(lambda: [self._embedder.embed(t) for t in texts])
        tokens = sum(estimate_tokens(text) for text in texts)
        await self._record(usage_id, tenant_id, "embeddings", request.model, tokens, 0)
        return EmbeddingResponse(
            model=request.model,
            data=[Embedding(index=i, embedding=v) for i, v in enumerate(vectors)],
            usage=EmbeddingUsage(prompt_tokens=tokens, total_tokens=tokens),
        )

    async def _record(
        self, usage_id: str, tenant_id: str, kind: str, model: str, prompt: int, completion: int
    ) -> None:
        event = UsageEvent(
            event_id=usage_id,
            tenant_id=tenant_id,
            kind=kind,
            model=model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            occurred_at=datetime.fromtimestamp(self._clock(), UTC),
        )
        await asyncio.to_thread(self._outbox.add, event)
