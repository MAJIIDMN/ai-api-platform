"""Delivers the webhooks that ended jobs owe, at least once each."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable

import httpx

from apiplatform.clients import IdentityClient
from apiplatform.contracts import Job
from apiplatform.core.errors import ApiError
from apiplatform.core.telemetry import Telemetry
from apiplatform.jobs.egress import BlockedAddress, Target, pin
from apiplatform.jobs.signing import sign
from apiplatform.jobs.store import ClaimedWebhook, JobStore

log = logging.getLogger("apiplatform.webhooks")


def payload(job: Job) -> bytes:
    """No document text: receivers fetch the results with their API key."""
    body = {
        "type": f"job.{job.state}",
        "timestamp": job.finished_at.isoformat(),
        "data": {
            "job_id": job.id,
            "state": job.state,
            "documents": len(job.items),
            "failed": sum(item.state == "failed" for item in job.items),
            "usage": job.usage.model_dump(),
        },
    }
    return json.dumps(body).encode()


class WebhookSender:
    def __init__(
        self,
        store: JobStore,
        identity: IdentityClient,
        telemetry: Telemetry,
        *,
        timeout_s: float,
        allow_private: bool,
        clock: Callable[[], float],
        transport: httpx.AsyncBaseTransport | None = None,
        batch: int = 8,
    ):
        self._store = store
        self._identity = identity
        self._telemetry = telemetry
        self._timeout_s = timeout_s
        self._allow_private = allow_private
        self._clock = clock
        self._batch = batch
        # trust_env=False: a proxy from the environment would connect on its own terms.
        self._http = httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False, timeout=timeout_s
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def step(self) -> bool:
        claimed = await asyncio.to_thread(self._store.claim_webhooks, self._batch)
        await asyncio.gather(*(self._deliver(webhook) for webhook in claimed))
        return bool(claimed)

    async def _deliver(self, webhook: ClaimedWebhook) -> None:
        error = await self._attempt(webhook)
        outcome = "delivered" if error is None else "failed"
        self._telemetry.webhooks.labels(webhook.tenant_id, outcome).inc()
        log.info(
            "webhook",
            extra={
                "webhook_id": webhook.id,
                "tenant": webhook.tenant_id,
                "attempt": webhook.attempt,
                "error": error,
            },
        )
        await asyncio.to_thread(self._store.webhook_result, webhook, error)

    async def _attempt(self, webhook: ClaimedWebhook) -> str | None:
        """One delivery. Returns what went wrong in words the tenant may see."""
        try:
            secret = (await self._identity.webhook_secret(webhook.tenant_id)).webhook_secret
        except ApiError:
            return "The signing secret could not be read."
        body = payload(webhook.job)
        try:
            # The whole exchange has one deadline, so a receiver cannot trickle bytes for ever.
            async with asyncio.timeout(self._timeout_s):
                target = (
                    Target(httpx.URL(webhook.url))
                    if self._allow_private
                    else await pin(webhook.url)
                )
                headers = {
                    **target.headers,
                    **sign(secret, webhook.id, int(self._clock()), body),
                    "content-type": "application/json",
                    "user-agent": "ai-api-platform-webhooks",
                }
                async with self._http.stream(
                    "POST",
                    target.url,
                    content=body,
                    headers=headers,
                    extensions=target.extensions,
                ) as response:
                    if response.is_success:
                        return None
                    return f"The receiver answered {response.status_code}."
        except (TimeoutError, httpx.TimeoutException):
            return "The receiver did not answer in time."
        except BlockedAddress:
            return "The URL does not lead to a public address."
        except (httpx.HTTPError, OSError):
            return "The receiver could not be reached."
