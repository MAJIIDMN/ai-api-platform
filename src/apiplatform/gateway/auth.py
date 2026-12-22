"""API key checks with a short cache, because each check costs the identity service a scrypt hash."""

from __future__ import annotations

import asyncio
import hashlib
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, TypeVar

from apiplatform.clients import IdentityClient
from apiplatform.contracts import Principal
from apiplatform.core.errors import ApiError, unauthorized

_MAX_KEYS = 10_000
T = TypeVar("T")


class _Memory(Generic[T]):
    """A bounded cache whose entries expire. When full, the oldest entry goes first."""

    def __init__(self, ttl_s: float, clock: Callable[[], float]):
        self._ttl_s = ttl_s
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, T]] = OrderedDict()

    def get(self, digest: str) -> T | None:
        expires, value = self._entries.get(digest, (0.0, None))
        return value if expires > self._clock() else None

    def put(self, digest: str, value: T) -> None:
        self._entries[digest] = (self._clock() + self._ttl_s, value)
        self._entries.move_to_end(digest)
        if len(self._entries) > _MAX_KEYS:
            self._entries.popitem(last=False)

    def drop(self, matches: Callable[[T], bool]) -> None:
        for digest in [d for d, (_, value) in self._entries.items() if matches(value)]:
            del self._entries[digest]


def _copy(e: ApiError) -> ApiError:
    """The same refusal without its traceback, which would keep the request in memory."""
    return ApiError(e.status, e.message, type=e.type, code=e.code, headers=e.headers)


class Authenticator:
    """Remembers accepted and refused keys for `ttl_s`, under their SHA-256, never the key itself.

    The two are kept apart, so a stream of made-up keys cannot push out the ones that work.
    """

    def __init__(self, identity: IdentityClient, *, ttl_s: float, clock: Callable[[], float]):
        self._identity = identity
        self._accepted: _Memory[Principal] = _Memory(ttl_s, clock)
        self._refused: _Memory[ApiError] = _Memory(ttl_s, clock)
        self._running: dict[str, asyncio.Task[Principal]] = {}

    async def principal(self, key: str | None) -> Principal:
        if not key or len(key) > 200:
            raise unauthorized("Send a valid API key as `Authorization: Bearer <key>`.")
        digest = hashlib.sha256(key.encode()).hexdigest()
        if refusal := self._refused.get(digest):
            raise _copy(refusal)
        return self._accepted.get(digest) or await self._verify(digest, key)

    def forget(self, key_id: str) -> None:
        """Drop a key that was just revoked or rotated through this gateway."""
        self._accepted.drop(lambda principal: principal.key_id == key_id)

    async def _verify(self, digest: str, key: str) -> Principal:
        """Calls that arrive while a key is being checked wait for that one check."""
        task = self._running.get(digest)
        if task is None:
            task = asyncio.create_task(self._identity.verify_key(key))
            self._running[digest] = task
            task.add_done_callback(lambda _: self._running.pop(digest, None))
        try:
            principal = await asyncio.shield(task)
        except ApiError as e:
            if e.status in (401, 403):  # anything else says nothing about the key
                self._refused.put(digest, _copy(e))
            raise
        self._accepted.put(digest, principal)
        return principal
