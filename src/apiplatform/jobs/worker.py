"""Works through the queue: one model call per document, then settles the job's reservation."""

from __future__ import annotations

import asyncio

from apiplatform.clients import InferenceClient
from apiplatform.core.errors import ApiError
from apiplatform.core.telemetry import Telemetry
from apiplatform.jobs.store import ClaimedItem, JobStore
from apiplatform.jobs.summarize import summary_request
from apiplatform.limits import LimitStore


class JobWorker:
    def __init__(
        self,
        store: JobStore,
        inference: InferenceClient,
        limits: LimitStore,
        telemetry: Telemetry,
        *,
        concurrency: int,
    ):
        self._store = store
        self._inference = inference
        self._limits = limits
        self._telemetry = telemetry
        self._concurrency = concurrency

    async def step(self) -> bool:
        claimed = await asyncio.to_thread(self._store.claim, self._concurrency)
        await asyncio.gather(*(self._work(item) for item in claimed))
        return await asyncio.to_thread(self._settle) or bool(claimed)

    async def _work(self, item: ClaimedItem) -> None:
        request = summary_request(item.model, item.document, item.max_tokens)
        try:
            answer = await self._inference.chat(
                request,
                tenant_id=item.tenant_id,
                # Not the attempt number: a document that is retried must be billed once.
                usage_id=f"{item.job_id}:{item.index}",
            )
        except ApiError as e:
            retry = e.status >= 500 or e.status == 429
            self._telemetry.job_items.labels(item.tenant_id, "retry" if retry else "failed").inc()
            await asyncio.to_thread(self._store.fail, item, e.message, retry=retry)
            return
        self._telemetry.job_items.labels(item.tenant_id, "done").inc()
        await asyncio.to_thread(
            self._store.complete,
            item,
            answer.choices[0].message.content,
            answer.usage.prompt_tokens,
            answer.usage.completion_tokens,
        )

    def _settle(self) -> bool:
        """Runs after every step, so a crash between the two databases is made good later."""
        ended = self._store.unsettled()
        for job_id, used in ended:
            self._limits.settle(job_id, used)
            self._store.settled(job_id)
        return bool(ended)
