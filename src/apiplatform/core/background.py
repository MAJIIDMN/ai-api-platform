"""Background work as a loop of small steps, so tests can run the steps by hand."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from apiplatform.core.errors import unavailable

log = logging.getLogger("apiplatform.background")


@dataclass
class Loop:
    """Calls `step` until it reports no work, then waits `idle_s`. A failing step is retried."""

    name: str
    step: Callable[[], Awaitable[bool]]
    idle_s: float = 0.2

    async def run(self) -> None:
        while True:
            try:
                busy = await self.step()
            except Exception:
                log.exception("step failed", extra={"loop": self.name})
                busy = False
            if not busy:
                await asyncio.sleep(self.idle_s)


async def drain(loops: list[Loop]) -> None:
    """Run every loop until none has work left. For tests."""
    while any([await loop.step() for loop in loops]):
        pass


class Bulkhead:
    """At most `limit` calls at once and `queue` waiting; the rest are turned away with a 503."""

    def __init__(self, limit: int, queue: int, what: str):
        self._slots = asyncio.Semaphore(limit)
        self._queue = queue
        self._waiting = 0
        self._what = what

    async def __aenter__(self) -> None:
        if self._slots.locked() and self._waiting >= self._queue:
            raise unavailable(f"{self._what} is at capacity.", code="overloaded")
        self._waiting += 1
        try:
            await self._slots.acquire()
        finally:
            self._waiting -= 1

    async def __aexit__(self, *_: object) -> None:
        self._slots.release()
