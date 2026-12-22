"""The durable queue: jobs, their documents, and the webhook owed when a job ends.

A claimed row is leased. If its worker dies, the lease runs out and another worker takes over; the
attempt number then tells the old worker's late answer from the current one.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Double,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    and_,
    func,
    insert,
    select,
    update,
)

from apiplatform.contracts import (
    Job,
    JobItem,
    JobSummary,
    NewJob,
    SubmitJob,
    TokenUsage,
    WebhookStatus,
)
from apiplatform.core.db import Database, insert_new
from apiplatform.core.errors import conflict, not_found

metadata = MetaData()

jobs = Table(
    "jobs",
    metadata,
    Column("id", String, primary_key=True),
    Column("tenant_id", String, nullable=False),
    Column("type", String, nullable=False),
    Column("model", String, nullable=False),
    Column("max_tokens", Integer, nullable=False),
    Column("webhook_url", String),
    Column("idempotency_key", String),
    Column("fingerprint", String, nullable=False),
    Column("state", String, nullable=False),
    Column("settled", Boolean, nullable=False),
    Column("created_at", Double, nullable=False),
    Column("finished_at", Double),
    UniqueConstraint("tenant_id", "idempotency_key"),
)
items = Table(
    "job_items",
    metadata,
    Column("job_id", ForeignKey("jobs.id"), primary_key=True),
    Column("index", Integer, primary_key=True, autoincrement=False),
    Column("document", String, nullable=False),
    Column("state", String, nullable=False, index=True),
    Column("attempts", Integer, nullable=False),
    Column("run_at", Double, nullable=False),
    Column("output", String),
    Column("error", String),
    Column("prompt_tokens", Integer, nullable=False),
    Column("completion_tokens", Integer, nullable=False),
)
webhooks = Table(
    "webhooks",
    metadata,
    Column("id", String, primary_key=True),
    Column("job_id", ForeignKey("jobs.id"), nullable=False, unique=True),
    Column("tenant_id", String, nullable=False),
    Column("url", String, nullable=False),
    Column("state", String, nullable=False, index=True),
    Column("attempts", Integer, nullable=False),
    Column("run_at", Double, nullable=False),
    Column("last_error", String),
)

_OPEN = ("queued", "running")


@dataclass(frozen=True)
class ClaimedItem:
    job_id: str
    index: int
    attempt: int
    tenant_id: str
    model: str
    document: str
    max_tokens: int


@dataclass(frozen=True)
class ClaimedWebhook:
    id: str
    attempt: int
    tenant_id: str
    url: str
    job: Job


def _when(at: float | None) -> datetime | None:
    return None if at is None else datetime.fromtimestamp(at, UTC)


class JobStore:
    def __init__(
        self,
        url: str,
        *,
        clock: Callable[[], float] = time.time,
        synchronous: str = "NORMAL",
        max_attempts: int = 4,
        backoff_s: float = 1.0,
        lease_s: float = 120.0,
        webhook_max_attempts: int = 8,
        webhook_backoff_s: float = 2.0,
    ):
        self._db = Database(url, metadata, synchronous=synchronous)
        self._clock = clock
        self._max_attempts = max_attempts
        self._backoff_s = backoff_s
        self._lease_s = lease_s
        self._webhook_max_attempts = webhook_max_attempts
        self._webhook_backoff_s = webhook_backoff_s

    def close(self) -> None:
        self._db.close()

    def submit(self, new: SubmitJob) -> Job:
        """Store the job, or return the earlier one with the same idempotency key."""
        now = self._clock()
        request = new.model_dump_json(include=set(NewJob.model_fields))
        fingerprint = hashlib.sha256(request.encode()).hexdigest()
        with self._db.write() as db:
            created = insert_new(
                db,
                jobs,
                **new.model_dump(exclude={"documents"}),
                fingerprint=fingerprint,
                state="queued",
                settled=False,
                created_at=now,
            )
            if not created:
                query = select(jobs).where(
                    jobs.c.tenant_id == new.tenant_id,
                    jobs.c.idempotency_key == new.idempotency_key,
                )
                first = db.execute(query).one()
                if first.fingerprint != fingerprint:
                    raise conflict(
                        "This Idempotency-Key was used for a different job.",
                        "idempotency_key_reused",
                    )
                return self._view(db, first)
            rows = [
                {
                    "job_id": new.id,
                    "index": i,
                    "document": document,
                    "state": "queued",
                    "attempts": 0,
                    "run_at": now,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                }
                for i, document in enumerate(new.documents)
            ]
            db.execute(insert(items), rows)
            return self._view(db, db.execute(select(jobs).where(jobs.c.id == new.id)).one())

    def get(self, tenant_id: str, job_id: str) -> Job:
        query = select(jobs).where(jobs.c.id == job_id, jobs.c.tenant_id == tenant_id)
        with self._db.read() as db:
            row = db.execute(query).first()
            if row is None:
                raise not_found("Job")
            return self._view(db, row)

    def recent(self, tenant_id: str, limit: int) -> list[JobSummary]:
        query = select(jobs).where(jobs.c.tenant_id == tenant_id)
        with self._db.read() as db:
            rows = db.execute(query.order_by(jobs.c.created_at.desc()).limit(limit)).all()
            return [JobSummary(**_summary(db, row)) for row in rows]

    def claim(self, limit: int) -> list[ClaimedItem]:
        """Lease up to `limit` documents that are due, oldest first."""
        now = self._clock()
        claimed = []
        with self._db.write() as db:
            # `run_at` of a running document is the end of its lease.
            query = (
                select(items, jobs.c.tenant_id, jobs.c.model, jobs.c.max_tokens)
                .join(jobs, jobs.c.id == items.c.job_id)
                .where(items.c.state.in_(_OPEN), items.c.run_at <= now)
                .order_by(items.c.run_at, items.c.job_id, items.c.index)
                .limit(limit)
                .with_for_update(skip_locked=True, of=items)
            )
            for row in db.execute(query).all():
                if row.attempts >= self._max_attempts:
                    self._end_item(
                        db, row.job_id, row.index, state="failed", error="The worker died."
                    )
                    continue
                db.execute(
                    self._item(row.job_id, row.index).values(
                        state="running", attempts=row.attempts + 1, run_at=now + self._lease_s
                    )
                )
                db.execute(
                    update(jobs)
                    .where(jobs.c.id == row.job_id, jobs.c.state == "queued")
                    .values(state="running")
                )
                claimed.append(
                    ClaimedItem(
                        job_id=row.job_id,
                        index=row.index,
                        attempt=row.attempts + 1,
                        tenant_id=row.tenant_id,
                        model=row.model,
                        document=row.document,
                        max_tokens=row.max_tokens,
                    )
                )
        return claimed

    def complete(
        self, item: ClaimedItem, output: str, prompt_tokens: int, completion_tokens: int
    ) -> None:
        with self._db.write() as db:
            if self._still_mine(db, item):
                self._end_item(
                    db,
                    item.job_id,
                    item.index,
                    state="done",
                    output=output,
                    error=None,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                )

    def fail(self, item: ClaimedItem, error: str, *, retry: bool) -> None:
        """Try again after a growing delay, or give up on the document."""
        with self._db.write() as db:
            if not self._still_mine(db, item):
                return
            if retry and item.attempt < self._max_attempts:
                run_at = self._clock() + self._backoff_s * 2 ** (item.attempt - 1)
                db.execute(
                    self._item(item.job_id, item.index).values(
                        state="queued", run_at=run_at, error=error
                    )
                )
            else:
                self._end_item(db, item.job_id, item.index, state="failed", error=error)

    def unsettled(self) -> list[tuple[str, int]]:
        """(job id, tokens used) of ended jobs whose quota reservation is still open."""
        used = func.sum(items.c.prompt_tokens + items.c.completion_tokens)
        query = (
            select(jobs.c.id, used)
            .join(items, items.c.job_id == jobs.c.id)
            .where(jobs.c.settled.is_(False), jobs.c.state.not_in(_OPEN))
            .group_by(jobs.c.id)
        )
        with self._db.read() as db:
            return [(job_id, int(tokens)) for job_id, tokens in db.execute(query)]

    def settled(self, job_id: str) -> None:
        with self._db.write() as db:
            db.execute(update(jobs).where(jobs.c.id == job_id).values(settled=True))

    def claim_webhooks(self, limit: int) -> list[ClaimedWebhook]:
        now = self._clock()
        with self._db.write() as db:
            query = (
                select(webhooks)
                .where(webhooks.c.state == "pending", webhooks.c.run_at <= now)
                .order_by(webhooks.c.run_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            claimed = []
            for row in db.execute(query).all():
                attempt = row.attempts + 1
                db.execute(
                    update(webhooks)
                    .where(webhooks.c.id == row.id)
                    .values(attempts=attempt, run_at=now + self._lease_s)
                )
                job = db.execute(select(jobs).where(jobs.c.id == row.job_id)).one()
                claimed.append(
                    ClaimedWebhook(row.id, attempt, row.tenant_id, row.url, self._view(db, job))
                )
            return claimed

    def webhook_result(self, webhook: ClaimedWebhook, error: str | None) -> None:
        """`error=None` means delivered. Failures wait longer each time, then stop."""
        values: dict = {"state": "delivered", "last_error": None}
        if error is not None:
            values = {"last_error": error}
            if webhook.attempt >= self._webhook_max_attempts:
                values["state"] = "failed"
            else:
                delay = self._webhook_backoff_s * 2 ** (webhook.attempt - 1)
                values["run_at"] = self._clock() + delay
        with self._db.write() as db:
            db.execute(
                update(webhooks)
                .where(webhooks.c.id == webhook.id, webhooks.c.attempts == webhook.attempt)
                .values(**values)
            )

    @staticmethod
    def _item(job_id: str, index: int):
        return update(items).where(items.c.job_id == job_id, items.c.index == index)

    @staticmethod
    def _still_mine(db, item: ClaimedItem) -> bool:
        query = select(items.c.job_id).where(
            and_(
                items.c.job_id == item.job_id,
                items.c.index == item.index,
                items.c.state == "running",
                items.c.attempts == item.attempt,
            )
        )
        return db.execute(query.with_for_update()).first() is not None

    def _end_item(self, db, job_id: str, index: int, **values) -> None:
        """End a document. The last one also ends the job and queues its webhook, all or nothing."""
        # Locking the job row makes two workers that end the last two documents take turns.
        job = db.execute(select(jobs).where(jobs.c.id == job_id).with_for_update()).one()
        db.execute(self._item(job_id, index).values(**values))
        states = set(db.scalars(select(items.c.state).where(items.c.job_id == job_id).distinct()))
        if states & set(_OPEN):
            return
        now = self._clock()
        state = "failed" if "failed" in states else "succeeded"
        db.execute(update(jobs).where(jobs.c.id == job_id).values(state=state, finished_at=now))
        if job.webhook_url:
            insert_new(
                db,
                webhooks,
                id=f"msg_{uuid.uuid4().hex}",
                job_id=job_id,
                tenant_id=job.tenant_id,
                url=job.webhook_url,
                state="pending",
                attempts=0,
                run_at=now,
            )

    @staticmethod
    def _view(db, job) -> Job:
        c = items.c
        shown = (c.index, c.state, c.attempts, c.output, c.error)
        query = select(*shown).where(c.job_id == job.id).order_by(c.index)
        sums = select(func.sum(c.prompt_tokens), func.sum(c.completion_tokens))
        prompt, completion = db.execute(sums.where(c.job_id == job.id)).one()
        return Job(
            **_summary(db, job),
            usage=TokenUsage(
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=prompt + completion,
            ),
            items=[JobItem(**row._mapping) for row in db.execute(query)],
        )


def _summary(db, job) -> dict[str, Any]:
    hook = db.execute(select(webhooks).where(webhooks.c.job_id == job.id)).first()
    names = WebhookStatus.model_fields
    return {
        "id": job.id,
        "type": job.type,
        "state": job.state,
        "model": job.model,
        "created_at": _when(job.created_at),
        "finished_at": _when(job.finished_at),
        "webhook": WebhookStatus(**{n: getattr(hook, n) for n in names}) if hook else None,
    }
