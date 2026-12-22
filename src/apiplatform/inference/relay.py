"""Moves usage events from the outbox to metering, at least once each."""

from __future__ import annotations

import asyncio
from typing import Protocol

from apiplatform.contracts import IngestResult, UsageBatch
from apiplatform.core.telemetry import Telemetry
from apiplatform.inference.outbox import Outbox


class EventSink(Protocol):
    async def ingest(self, batch: UsageBatch) -> IngestResult: ...


class UsageRelay:
    def __init__(self, outbox: Outbox, metering: EventSink, telemetry: Telemetry, batch: int = 200):
        self._outbox = outbox
        self._metering = metering
        self._telemetry = telemetry
        self._batch = batch

    async def step(self) -> bool:
        pending = await asyncio.to_thread(self._outbox.pending, self._batch)
        self._telemetry.outbox.set(await asyncio.to_thread(self._outbox.count) if pending else 0)
        if not pending:
            return False
        await self._metering.ingest(UsageBatch(events=[event for _, event in pending]))
        await asyncio.to_thread(self._outbox.delivered, [seq for seq, _ in pending])
        return True
