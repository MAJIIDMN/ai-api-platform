# 0005. Write usage where the tokens are known, deliver at least once, count once

Status: accepted, 2026-12-22

## Context

Every successful call has to be billed exactly once. A call can fail after the model has answered, a delivery to metering can be repeated, and a job document can be retried after a crash.

## Options

- The gateway sends an event after it has answered. A crash in between loses it, and jobs do not pass the gateway.
- A broker such as Kafka or NATS, which was not available.
- The inference service writes an event to an outbox table in its own database before it answers. A loop carries it to metering.

## Decision

The outbox. Metering stores each event id and updates the hourly sums in the same transaction, so a repeated event changes nothing.

The caller names the event. For a chat call the gateway makes a new id. For a job document the id is `<job id>:<index>` without the attempt number, so a retry is billed once. Clients cannot choose the id, because a reused id would hide usage.

## Consequences

- If metering is down, events wait in the outbox and calls go on. `apiplatform_outbox_pending` shows how many.
- Usage reports trail live traffic by up to about a second. The quota does not, since it is settled by the gateway.
- When the gateway gives up waiting for the model (60 seconds), the call is metered if the model still finishes, but the quota is not charged. Metering is the record to bill from.
