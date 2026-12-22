# Design

How the platform is built, why, and where it breaks. For setup and results see the
[README](../README.md); for attackers see the [threat model](THREAT_MODEL.md).

## Problem

A model behind an API is not yet a product. Before several customers can use it, something has to
know who is calling, stop one caller from using everything, run work that takes longer than a
request, and produce a bill that matches what the model reported. These parts depend on each other:
a limit has to hold while calls run in parallel, and a retry must not be billed twice.

## Goals

- A tenant can use only its own data, within its own limits.
- Limits hold across several gateway processes, and a refused caller learns when to try again.
- Metered tokens equal the tokens the model reported, through retries, crashes and lost answers.
- Batch jobs survive a restart, and their end is announced in a way the receiver can verify.
- Everything runs offline, in one small process, with the same code that runs as separate services.

## Non-goals

- Choosing between models, caching answers or comparing providers. That is
  [gatewaykit](https://github.com/MAJIIDMN/gatewaykit) and the projects on it.
- Billing, invoices and an admin interface. Metering ends at tokens per tenant and hour.
- Streaming answers. See [ADR 0009](adr/0009-refuse-what-cannot-be-bounded.md).

## Architecture

```mermaid
flowchart LR
    C[Client with API key] --> G[gateway<br/>auth, scopes, limits, routing]
    G --> I[identity<br/>tenants, users, keys]
    G --> M[inference<br/>chat, embeddings]
    G --> J[jobs<br/>queue, status]
    G --> U[metering<br/>hourly usage]
    J --> M
    J -- signed webhook --> R[Tenant's receiver]
    J --> I
    M -- usage events --> U
    M --> K[gatewaykit<br/>retry, breaker, fallback]
    K --> P[Model provider]
    G -.-> L[(limits)]
    J -.-> L
```

| Service | Owns | Background work |
|---|---|---|
| gateway | nothing of its own; keeps checked keys in memory for 10 s | none |
| identity | tenants, users, key hashes, webhook secrets | none |
| inference | the usage outbox | relay: outbox to metering |
| jobs | jobs, documents, webhooks owed | worker, webhook sender |
| metering | usage events, hourly sums | none |

Each service has its own database. The `limits` database is the exception: gateways and job workers
share it, as they would share Redis ([ADR 0003](adr/0003-limits-in-a-shared-database.md)).

The services run in two arrangements from the same code. `apiplatform serve all` puts them in one
process and calls them in memory. `apiplatform serve <name>` runs one of them, which finds the others
by URL ([ADR 0008](adr/0008-all-in-one-mode.md)).

## Data flow

### A chat call

```mermaid
sequenceDiagram
    participant C as Client
    participant G as gateway
    participant L as limits
    participant M as inference
    participant U as metering
    C->>G: POST /v1/chat/completions
    G->>G: key known? else ask identity
    G->>L: admit: 1 request, prompt + max_tokens
    alt over a limit
        L-->>G: refused, wait n seconds
        G-->>C: 429, Retry-After, X-RateLimit-*
    end
    G->>M: chat, tenant id, new usage id
    M->>M: call the model, write the usage event
    M-->>G: answer with token counts
    G->>L: settle: tokens really used
    G-->>C: answer
    M-)U: event, repeated until confirmed
```

If the model call fails, the gateway settles for zero tokens and no event is written. The request
still counts towards requests per minute.

### A job

1. The gateway checks the webhook URL and reserves the most the whole job could use against the
   monthly quota. A job counts as one request and is not held to tokens per minute, because the
   workers pace it.
2. The jobs service stores the job and its documents. With an `Idempotency-Key` that was used
   before, it returns the first job, and the gateway releases the new reservation.
3. Workers claim documents under a lease and make one chat call for each. The usage id is
   `<job id>:<index>`, so a retried document is billed once.
4. The transaction that ends the last document also ends the job and stores the webhook it owes.
5. The worker settles the job's reservation, and the sender delivers the webhook until the receiver
   answers with a 2xx status or the attempts run out.

## Interfaces

Swappable parts, each behind a small interface:

| Part | Interface | Today | Other choices |
|---|---|---|---|
| Model | a gatewaykit provider, named in [configs/](../configs) | a fake that echoes | `openai_compat`, `anthropic`, your own plugin |
| Database | `Database.read()` and `.write()` in [db.py](../src/apiplatform/core/db.py) | SQLite in WAL mode | Postgres by URL, not run yet |
| Limits | `LimitStore.admit()`, `.settle()`, `.quota()` in [limits.py](../src/apiplatform/limits.py) | SQL | Redis with the same three methods |
| Transport | the client classes in [clients.py](../src/apiplatform/clients.py) | HTTP, or ASGI in one process | gRPC from [proto/](../proto/README.md) |
| Event delivery | `EventSink.ingest()` in [relay.py](../src/apiplatform/inference/relay.py) | HTTP to metering | a producer for Kafka or NATS |
| Background work | `Loop(name, step)` in [background.py](../src/apiplatform/core/background.py) | asyncio tasks | any scheduler that calls `step` |

A `step` does one round of work and says whether there was any. Tests call the steps by hand with a
fake clock, so nothing in the suite waits for a retry delay.

## Decisions

| ADR | Decision |
|---|---|
| [0001](adr/0001-build-on-gatewaykit.md) | Call models through gatewaykit as a library, with its cache off |
| [0002](adr/0002-rest-between-services-first.md) | REST between services first, gRPC contracts written down |
| [0003](adr/0003-limits-in-a-shared-database.md) | Limits in a shared SQL database, reserved before the call |
| [0004](adr/0004-scrypt-and-a-short-key-cache.md) | scrypt for keys, checks cached for ten seconds |
| [0005](adr/0005-usage-outbox-in-the-inference-service.md) | Usage outbox beside the model call, deduplicated in metering |
| [0006](adr/0006-job-queue-in-the-database.md) | Job queue in the database, with leases |
| [0007](adr/0007-standard-webhooks-and-pinned-addresses.md) | Standard Webhooks, sent only to checked addresses |
| [0008](adr/0008-all-in-one-mode.md) | All services in one process through ASGI |
| [0009](adr/0009-refuse-what-cannot-be-bounded.md) | Refuse request fields whose cost cannot be bounded |

## Failure modes

| What fails | What happens | What it costs |
|---|---|---|
| The model | gatewaykit retries, then the caller gets a 503 | no tokens; one request of the minute's limit |
| Too many model calls at once | 200 wait for a slot, further ones get a 503 `overloaded` | same |
| identity | cached keys work for up to 10 s, then calls get a 503 | new keys fail at once |
| metering | calls go on, events wait in the outbox | `/v1/usage` fails until it is back |
| jobs service | chat and embeddings are not affected | jobs cannot be created or read |
| A job worker dies | its documents are claimed again after the lease (120 s) | delay; the answers are billed once |
| A document kills its workers | it fails after 4 attempts | the job ends as `failed`, other documents keep their output |
| A gateway dies during a call | the reservation expires after 5 minutes | the tokens are metered but not counted in the quota |
| The gateway stops waiting (60 s) | the caller gets a 504; the model may still finish | metered, not counted in the quota |
| A receiver is down | 8 attempts with delays that double from 2 s, about 4 minutes in all | the webhook ends as `failed`; the job can still be read |
| Power cut with SQLite | `synchronous=NORMAL` can lose the last commits | set `APIPLATFORM_SQLITE_SYNCHRONOUS=FULL` to avoid it |

In the two rows where the quota misses tokens, metering has them. Bill from metering.

## Observability

- **Logs:** one JSON line per request with service, route, tenant, status, duration and request id.
  The gateway makes the id, returns it as `X-Request-Id` and passes it on, so one id finds the lines
  of every service that took part.
- **Metrics:** `/metrics` in Prometheus format, labelled per tenant: requests, latency, tokens,
  refusals by reason, job documents, webhook attempts and the outbox size. It names tenants, so it
  needs the admin token at the gateway and the internal token elsewhere.
- **Traces:** OpenTelemetry with the `otel` extra and `APIPLATFORM_OTEL=true`.

## Testing

- Most tests go through the public API of a complete platform in one process, with a fake clock.
  They fail when behaviour changes, not when code moves.
- The tenant walk of `make smoke` also runs against five HTTP servers on five ports.
- Outside references where there is one: the published Standard Webhooks example, and `protoc` for
  the contracts.
- Concurrency: 120 calls from eight threads through two limit stores on one file admit exactly the
  50 that are allowed.
- Lost answers: the relay test drops metering's reply after the work is done and still counts once.
- `make bench` measures what tests cannot: overhead, a flood beside a quiet tenant, a flaky receiver.

Not tested: Postgres, the compose file, a real model provider, and separate processes on separate
machines.

## At larger scale

In the order the limits would be reached:

1. **CPU of the gateway.** One process handles requests on about one core. Run several gateways;
   limits are already shared.
2. **SQLite.** Move to Postgres to run gateways on several hosts, then move the limits to Redis when
   a transaction per call becomes the slowest part.
3. **Fairness.** Limits cap each tenant but do not rank them. Tenants with a high limit can still
   fill the model's queue, as the unlimited flood in the README shows. A queue per tenant in front of
   the model slots, and in the job worker, comes before more hardware.
4. **Metering.** The event table grows with every call. Partition it by month and drop partitions
   after billing, or put a log such as Kafka between outbox and metering.
5. **Secrets.** One shared internal token does not say which service is calling. Use mutual TLS or
   workload identities, and a key service for the webhook secrets.
