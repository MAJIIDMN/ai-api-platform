"""API key checks with a short cache, because each check costs the identity service a scrypt hash."""

from __future__ import annotations

import asyncio
import hashlib
from collections import OrderedDict
from collections.abc import Callable

from apiplatform.clients import IdentityClient
from apiplatform.contracts import Principal
from apiplatform.core.errors import ApiError, unauthorized

_MAX_KEYS = 10_000


class Authenticator:
    """Remembers accepted and refused keys for `ttl_s`, under their SHA-256, never the key itself."""

    def __init__(self, identity: IdentityClient, *, ttl_s: float, clock: Callable[[], float]):
        self._identity = identity
        self._ttl_s = ttl_s
        self._clock = clock
        self._known: OrderedDict[str, tuple[float, Principal | ApiError]] = OrderedDict()
        self._running: dict[str, asyncio.Task[Principal]] = {}

    async def principal(self, key: str | None) -> Principal:
        if not key or len(key) > 200:
            raise unauthorized("Send a valid API key as `Authorization: Bearer <key>`.")
        digest = hashlib.sha256(key.encode()).hexdigest()
        expires, known = self._known.get(digest, (0.0, None))
        if known is None or expires <= self._clock():
            known = await self._verify(digest, key)
        if isinstance(known, ApiError):
            raise known
        return known

    def forget(self, key_id: str) -> None:
        """Drop a key that was just revoked or rotated through this gateway."""
        for digest, (_, known) in list(self._known.items()):
            if isinstance(known, Principal) and known.key_id == key_id:
                del self._known[digest]

    async def _verify(self, digest: str, key: str) -> Principal | ApiError:
        """Calls that arrive while a key is being checked wait for that one check."""
        task = self._running.get(digest)
        if task is None:
            task = asyncio.create_task(self._identity.verify_key(key))
            self._running[digest] = task
            task.add_done_callback(lambda _: self._running.pop(digest, None))
        result: Principal | ApiError
        try:
            result = await asyncio.shield(task)
        except ApiError as e:
            if e.status not in (401, 403):
                raise  # the identity service is in trouble; that says nothing about the key
            result = e
        self._known[digest] = (self._clock() + self._ttl_s, result)
        self._known.move_to_end(digest)
        while len(self._known) > _MAX_KEYS:
            self._known.popitem(last=False)
        return result
