"""Usage events, stored once each, and the hourly sums that reports read."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import BigInteger, Column, Double, Integer, MetaData, String, Table, select

from apiplatform.contracts import IngestResult, UsageEvent, UsageHour, UsageReport, UsageTotals
from apiplatform.core.db import Database, insert_new, upsert

metadata = MetaData()

usage_events = Table(
    "usage_events",
    metadata,
    Column("event_id", String, primary_key=True),
    Column("tenant_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("model", String, nullable=False),
    Column("prompt_tokens", Integer, nullable=False),
    Column("completion_tokens", Integer, nullable=False),
    Column("occurred_at", Double, nullable=False),
)
usage_hourly = Table(
    "usage_hourly",
    metadata,
    Column("tenant_id", String, primary_key=True),
    Column("hour", Integer, primary_key=True, autoincrement=False),
    Column("kind", String, primary_key=True),
    Column("model", String, primary_key=True),
    Column("requests", BigInteger, nullable=False),
    Column("prompt_tokens", BigInteger, nullable=False),
    Column("completion_tokens", BigInteger, nullable=False),
)
_SUMS = ("requests", "prompt_tokens", "completion_tokens")


class MeteringStore:
    def __init__(self, url: str, *, synchronous: str = "NORMAL"):
        self._db = Database(url, metadata, synchronous=synchronous)

    def close(self) -> None:
        self._db.close()

    def ingest(self, events: list[UsageEvent]) -> IngestResult:
        """Event and sum change in one transaction, so a repeated event changes neither."""
        accepted = 0
        with self._db.write() as db:
            for e in events:
                at = e.occurred_at.timestamp()
                row = {**e.model_dump(), "occurred_at": at}
                if not insert_new(db, usage_events, **row):
                    continue
                accepted += 1
                statement = upsert(db, usage_hourly).values(
                    tenant_id=e.tenant_id,
                    hour=int(at // 3600) * 3600,
                    kind=e.kind,
                    model=e.model,
                    requests=1,
                    prompt_tokens=e.prompt_tokens,
                    completion_tokens=e.completion_tokens,
                )
                sums = {name: usage_hourly.c[name] + statement.excluded[name] for name in _SUMS}
                db.execute(
                    statement.on_conflict_do_update(
                        index_elements=list(usage_hourly.primary_key), set_=sums
                    )
                )
        return IngestResult(accepted=accepted, duplicates=len(events) - accepted)

    def report(self, tenant_id: str, start: datetime, end: datetime) -> UsageReport:
        """Hours that begin in [start, end)."""
        c = usage_hourly.c
        query = (
            select(usage_hourly)
            .where(c.tenant_id == tenant_id, c.hour >= start.timestamp(), c.hour < end.timestamp())
            .order_by(c.hour, c.kind, c.model)
        )
        with self._db.read() as db:
            rows = db.execute(query).all()
        hours = [
            UsageHour(
                hour=datetime.fromtimestamp(row.hour, UTC),
                kind=row.kind,
                model=row.model,
                total_tokens=row.prompt_tokens + row.completion_tokens,
                **{name: getattr(row, name) for name in _SUMS},
            )
            for row in rows
        ]
        totals = {name: sum(getattr(h, name) for h in hours) for name in UsageTotals.model_fields}
        return UsageReport(
            tenant_id=tenant_id, start=start, end=end, totals=UsageTotals(**totals), hours=hours
        )
