"""Rate limits and monthly quotas in one database that every gateway process shares.

A call reserves the most it could use before it runs and settles for what it did use. The refill
arithmetic is gatewaykit's token bucket; this module stores the buckets.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from gatewaykit.limits import TokenBucket
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Double,
    Integer,
    MetaData,
    String,
    Table,
    delete,
    func,
    insert,
    select,
    update,
)

from apiplatform.contracts import Limits
from apiplatform.core.db import Database, insert_new, upsert
from apiplatform.core.errors import ApiError, bad_request

metadata = MetaData()

buckets = Table(
    "limit_buckets",
    metadata,
    Column("tenant_id", String, primary_key=True),
    Column("requests_level", Double, nullable=False),
    Column("requests_at", Double, nullable=False),
    Column("tokens_level", Double, nullable=False),
    Column("tokens_at", Double, nullable=False),
    Column("tokens_per_min", Integer, nullable=False),
)
quota_usage = Table(
    "quota_usage",
    metadata,
    Column("tenant_id", String, primary_key=True),
    Column("month", Integer, primary_key=True, autoincrement=False),
    Column("tokens", BigInteger, nullable=False),
)
reservations = Table(
    "reservations",
    metadata,
    Column("id", String, primary_key=True),
    Column("tenant_id", String, nullable=False, index=True),
    Column("month", Integer, nullable=False),
    Column("tokens", BigInteger, nullable=False),
    Column("burst", Boolean, nullable=False),
    Column("expires_at", Double, nullable=False),
)


@dataclass(frozen=True)
class QuotaState:
    used: int
    reserved: int
    resets_at: datetime


def _month(at: float) -> tuple[int, int]:
    """Start of the UTC month that holds `at`, and of the next one."""
    day = datetime.fromtimestamp(at, UTC)
    start = datetime(day.year, day.month, 1, tzinfo=UTC)
    following = datetime(day.year + day.month // 12, day.month % 12 + 1, 1, tzinfo=UTC)
    return int(start.timestamp()), int(following.timestamp())


class LimitStore:
    def __init__(
        self, url: str, *, clock: Callable[[], float] = time.time, synchronous: str = "NORMAL"
    ):
        self._db = Database(url, metadata, synchronous=synchronous)
        self._clock = clock

    def close(self) -> None:
        self._db.close()

    def admit(
        self,
        reservation_id: str,
        tenant_id: str,
        limits: Limits,
        tokens: int,
        *,
        burst: bool = True,
        ttl_s: float = 300.0,
    ) -> dict[str, str]:
        """Take one request and reserve `tokens`, or raise a 429 and take nothing.

        `burst=False` is for batch work: it counts towards the quota but not the per-minute tokens,
        because the job workers already pace it. Returns the X-RateLimit headers.
        """
        if burst and tokens > limits.tokens_per_min:
            raise bad_request(
                f"This request may use {tokens} tokens, more than the {limits.tokens_per_min} "
                "allowed per minute. Shorten the input or lower max_tokens.",
                code="request_too_large",
            )
        now = self._clock()
        month, resets_at = _month(now)
        with self._db.write() as db:
            requests, minute_tokens = self._buckets(db, tenant_id, limits, now)
            db.execute(
                delete(reservations).where(
                    reservations.c.tenant_id == tenant_id, reservations.c.expires_at <= now
                )
            )
            left = limits.monthly_tokens - self._used(db, tenant_id, month)
            left -= self._reserved(db, tenant_id, month)

            def headers() -> dict[str, str]:
                return _headers(limits, requests, minute_tokens, left, resets_at - now)

            if tokens > left:
                raise _refusal(
                    "quota_exceeded",
                    f"The monthly quota of {limits.monthly_tokens} tokens does not cover this call",
                    resets_at - now,
                    headers(),
                )
            if not requests.can_take(1):
                raise _refusal(
                    "rate_limit_exceeded",
                    f"The limit of {limits.requests_per_min} requests per minute is reached",
                    requests.seconds_until(1),
                    headers(),
                )
            if burst and not minute_tokens.can_take(tokens):
                raise _refusal(
                    "rate_limit_exceeded",
                    f"The limit of {limits.tokens_per_min} tokens per minute is reached",
                    minute_tokens.seconds_until(tokens),
                    headers(),
                )
            requests.take(1)
            if burst:
                minute_tokens.take(tokens)
            left -= tokens
            self._save(db, tenant_id, requests, minute_tokens)
            db.execute(
                insert(reservations).values(
                    id=reservation_id,
                    tenant_id=tenant_id,
                    month=month,
                    tokens=tokens,
                    burst=burst,
                    expires_at=now + ttl_s,
                )
            )
            return headers()

    def settle(self, reservation_id: str, used_tokens: int) -> None:
        """Replace a reservation by the real usage; 0 gives it all back. Safe to repeat."""
        with self._db.write() as db:
            held = db.execute(
                delete(reservations)
                .where(reservations.c.id == reservation_id)
                .returning(
                    reservations.c.tenant_id,
                    reservations.c.month,
                    reservations.c.tokens,
                    reservations.c.burst,
                )
            ).first()
            if held is None:
                return
            if used_tokens:
                statement = upsert(db, quota_usage).values(
                    tenant_id=held.tenant_id, month=held.month, tokens=used_tokens
                )
                total = quota_usage.c.tokens + statement.excluded.tokens
                db.execute(
                    statement.on_conflict_do_update(
                        index_elements=list(quota_usage.primary_key), set_={"tokens": total}
                    )
                )
            if held.burst:
                row = db.execute(self._bucket_row(held.tenant_id)).one()
                bucket = TokenBucket(
                    row.tokens_per_min, self._clock, level=row.tokens_level, at=row.tokens_at
                )
                bucket.take(used_tokens - held.tokens)
                level, at = bucket.state()
                db.execute(
                    update(buckets)
                    .where(buckets.c.tenant_id == held.tenant_id)
                    .values(tokens_level=level, tokens_at=at)
                )

    def quota(self, tenant_id: str) -> QuotaState:
        month, resets_at = _month(self._clock())
        with self._db.read() as db:
            return QuotaState(
                self._used(db, tenant_id, month),
                self._reserved(db, tenant_id, month),
                datetime.fromtimestamp(resets_at, UTC),
            )

    @staticmethod
    def _bucket_row(tenant_id: str):
        # FOR UPDATE makes Postgres queue callers per tenant; SQLite has one writer anyway.
        return select(buckets).where(buckets.c.tenant_id == tenant_id).with_for_update()

    def _buckets(
        self, db, tenant_id: str, limits: Limits, now: float
    ) -> tuple[TokenBucket, TokenBucket]:
        insert_new(
            db,
            buckets,
            tenant_id=tenant_id,
            requests_level=limits.requests_per_min,
            requests_at=now,
            tokens_level=limits.tokens_per_min,
            tokens_at=now,
            tokens_per_min=limits.tokens_per_min,
        )
        row = db.execute(self._bucket_row(tenant_id)).one()
        if row.tokens_per_min != limits.tokens_per_min:
            db.execute(
                update(buckets)
                .where(buckets.c.tenant_id == tenant_id)
                .values(tokens_per_min=limits.tokens_per_min)
            )
        return (
            TokenBucket(
                limits.requests_per_min, lambda: now, level=row.requests_level, at=row.requests_at
            ),
            TokenBucket(
                limits.tokens_per_min, lambda: now, level=row.tokens_level, at=row.tokens_at
            ),
        )

    @staticmethod
    def _save(db, tenant_id: str, requests: TokenBucket, tokens: TokenBucket) -> None:
        requests_level, requests_at = requests.state()
        tokens_level, tokens_at = tokens.state()
        db.execute(
            update(buckets)
            .where(buckets.c.tenant_id == tenant_id)
            .values(
                requests_level=requests_level,
                requests_at=requests_at,
                tokens_level=tokens_level,
                tokens_at=tokens_at,
            )
        )

    @staticmethod
    def _used(db, tenant_id: str, month: int) -> int:
        c = quota_usage.c
        query = select(c.tokens).where(c.tenant_id == tenant_id, c.month == month)
        return db.scalar(query) or 0

    @staticmethod
    def _reserved(db, tenant_id: str, month: int) -> int:
        c = reservations.c
        query = select(func.sum(c.tokens)).where(c.tenant_id == tenant_id, c.month == month)
        return int(db.scalar(query) or 0)


def _refusal(code: str, message: str, wait_s: float, headers: dict[str, str]) -> ApiError:
    retry_after = str(max(1, math.ceil(wait_s)))
    return ApiError(
        429,
        f"{message}; retry after {retry_after} s.",
        type="insufficient_quota" if code == "quota_exceeded" else "rate_limit_exceeded",
        code=code,
        headers={**headers, "Retry-After": retry_after},
    )


def _headers(
    limits: Limits, requests: TokenBucket, tokens: TokenBucket, quota_left: int, month_left: float
) -> dict[str, str]:
    """Reset is in seconds until the limit is full again."""
    values = {
        "Limit-Requests": limits.requests_per_min,
        "Remaining-Requests": max(0, math.floor(requests.level())),
        "Reset-Requests": math.ceil(requests.seconds_until(requests.capacity)),
        "Limit-Tokens": limits.tokens_per_min,
        "Remaining-Tokens": max(0, math.floor(tokens.level())),
        "Reset-Tokens": math.ceil(tokens.seconds_until(tokens.capacity)),
        "Limit-Quota": limits.monthly_tokens,
        "Remaining-Quota": max(0, quota_left),
        "Reset-Quota": math.ceil(month_left),
    }
    return {f"X-RateLimit-{name}": str(value) for name, value in values.items()}
