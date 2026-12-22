# 0006. A job queue in the database, with leases

Status: accepted, 2026-12-22

## Context

Jobs have to survive a restart, run each document at least once, and say what happened to each. No broker was available, and the load is documents per second, not thousands.

## Options

- `asyncio` tasks: lost on restart.
- Celery or Arq, which need Redis.
- Rows in the jobs database, claimed with a lease.

## Decision

Rows with leases. A worker claims a few documents, which marks them running until a time. If the worker dies, the time passes and another one claims them. The attempt number tells a late answer of the first worker from the current one.

The end of the last document, the end of the job and the webhook it owes are one transaction.

## Consequences

- Job status is a plain query, and an idempotency key is a unique constraint.
- A document can run twice, for example when a worker is slower than its lease. It is stored once and billed once ([0005](0005-usage-outbox-in-the-inference-service.md)).
- Idle workers poll five times a second.
- Documents are served oldest first, so a tenant with a hundred documents makes the next tenant wait. Fair queueing is on the roadmap.
