"""Usage events waiting to be metered. An event is durable before its caller sees the answer."""

from __future__ import annotations

import time
from collections.abc import Callable

from sqlalchemy import Column, Double, Integer, MetaData, String, Table, delete, func, select

from apiplatform.contracts import UsageEvent
from apiplatform.core.db import Database, insert_new

metadata = MetaData()
usage_outbox = Table(
    "usage_outbox",
    metadata,
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("event_id", String, nullable=False, unique=True),
    Column("payload", String, nullable=False),
    Column("created_at", Double, nullable=False),
)


class Outbox:
    def __init__(
        self, url: str, *, clock: Callable[[], float] = time.time, synchronous: str = "NORMAL"
    ):
        self._db = Database(url, metadata, synchronous=synchronous)
        self._clock = clock

    def close(self) -> None:
        self._db.close()

    def add(self, event: UsageEvent) -> None:
        with self._db.write() as db:
            insert_new(
                db,
                usage_outbox,
                event_id=event.event_id,
                payload=event.model_dump_json(),
                created_at=self._clock(),
            )

    def pending(self, limit: int) -> list[tuple[int, UsageEvent]]:
        query = select(usage_outbox).order_by(usage_outbox.c.seq).limit(limit)
        with self._db.read() as db:
            return [
                (row.seq, UsageEvent.model_validate_json(row.payload)) for row in db.execute(query)
            ]

    def count(self) -> int:
        with self._db.read() as db:
            return db.scalar(select(func.count()).select_from(usage_outbox))

    def delivered(self, sequence: list[int]) -> None:
        with self._db.write() as db:
            db.execute(delete(usage_outbox).where(usage_outbox.c.seq.in_(sequence)))
