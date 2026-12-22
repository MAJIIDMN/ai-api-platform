"""A webhook receiver for tests, the smoke run and the bench. Also an example of how to verify."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request, Response

from apiplatform.jobs.signing import WebhookVerificationError, verify


class Receiver:
    """Answers 503 to the first `fail_first` attempts of each message, then accepts it."""

    def __init__(
        self, secret: str = "", *, fail_first: int = 0, clock: Callable[[], float] = time.time
    ):
        self.secret = secret
        self.accepted: dict[str, Any] = {}
        self.accepted_at: dict[str, float] = {}
        self.attempts = 0
        self.rejected = 0
        self._seen: Counter[str] = Counter()
        self.app = FastAPI()

        @self.app.post("/hook")
        async def hook(request: Request) -> Response:
            self.attempts += 1
            try:
                payload = verify(self.secret, request.headers, await request.body(), now=clock())
            except WebhookVerificationError:
                self.rejected += 1
                return Response(status_code=400)
            message_id = request.headers["webhook-id"]
            self._seen[message_id] += 1
            if self._seen[message_id] <= fail_first:
                return Response(status_code=503)
            # The same message can arrive twice; storing it by id keeps one copy.
            self.accepted[message_id] = payload
            self.accepted_at.setdefault(message_id, clock())
            return Response(status_code=204)
