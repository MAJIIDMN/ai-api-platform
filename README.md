# Multi-Tenant AI API Platform

Multi-tenant AI API: hashed keys, shared rate limits and quotas, async jobs with signed webhooks, exact token metering.

[![CI](https://github.com/MAJIIDMN/ai-api-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/MAJIIDMN/ai-api-platform/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

`make smoke` starts the platform, walks one tenant through it and stops it again:

```text
ok  a call without a key is refused
ok  chat answers
ok  embeddings answer
ok  over the limit is a 429 (Retry-After 60)
ok  a job is accepted
ok  the job succeeds
ok  a signed webhook announces it
ok  metered = quota = reported (211 tokens)
ok  a revoked key is refused
smoke ok
```

[Quick start](#quick-start) · [Usage](#usage) · [API](#api) · [Results](#results) ·
[Architecture](#architecture) · [Limitations](#limitations) · [Development](#development)

Status: a portfolio project at version 0.1. It has run with a fake model on SQLite, not in
production. Built on [gatewaykit](https://github.com/MAJIIDMN/gatewaykit) v0.1.4, which makes the
model calls.

## Why

When several customers share one model, you need to know who is calling, keep one of them from using
everything, and bill what the model really reported. This project does those three jobs around any
OpenAI-compatible model:

- **Keys and tenants.** Keys are stored as scrypt hashes, carry scopes, and can be rotated or revoked.
- **Limits.** Requests and tokens per minute and a monthly quota. Each call reserves its prompt and
  `max_tokens` before it starts, so parallel calls cannot overrun a limit together.
- **Jobs.** Batches of documents run in the background, survive a restart, and end with a signed webhook.
- **Metering.** Each model call leaves one usage event, and a repeated event is counted once.

If you have one user, or need streamed answers today, use the model's own API or gatewaykit directly.

## Quick start

You need Linux (macOS is not tested), [uv](https://docs.astral.sh/uv/), `make` and Python 3.11 or later. No model
key, database server or Docker is needed.

```bash
git clone https://github.com/MAJIIDMN/ai-api-platform.git && cd ai-api-platform
make setup smoke
```

The last line is `smoke ok`. To keep a server running, make an admin token and start it:

```bash
echo "APIPLATFORM_ADMIN_TOKEN=$(openssl rand -hex 24)" > .env
make serve
```

In a second terminal, create a tenant. This prints its `id`, `key` and `webhook_secret` once:

```bash
make seed
```

## Usage

Put the key from `make seed` in a variable, in place of `YOUR_KEY`:

```bash
export KEY=YOUR_KEY
```

### Chat

```bash
curl -i http://127.0.0.1:18080/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"demo-chat","messages":[{"role":"user","content":"Say this back to me."}]}'
```

The demo model echoes the message. The headers say what is left of each limit (excerpt):

```text
HTTP/1.1 200 OK
x-ratelimit-limit-requests: 60
x-ratelimit-remaining-requests: 59
x-ratelimit-remaining-tokens: 19483
x-ratelimit-remaining-quota: 999483

{"id":"chatcmpl-dde5ae3b68e9432a","object":"chat.completion","created":1797968196,"model":"demo-chat","choices":[{"index":0,"message":{"role":"assistant","content":"Say this back to me."},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":5,"total_tokens":10}}
```

Over a limit you get a `429` with `Retry-After` in seconds.

### Summarize documents in a job

```bash
curl http://127.0.0.1:18080/v1/jobs \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: reports-1" \
  -d '{"model":"demo-chat","max_tokens":12,"documents":["Sales rose in the north and fell in the south. Details follow.","The second report is short."]}'
```

The answer has an `id` and the state `queued`. Read the result with `GET /v1/jobs/{id}`. Sending the
request again with the same `Idempotency-Key` returns the same job.

### Receive a webhook

Add `"webhook_url": "https://..."` to the job, and check each delivery with the tenant's
`webhook_secret` before you trust it:

```python
from apiplatform.jobs.signing import verify

payload = verify(webhook_secret, request.headers, body)  # raises WebhookVerificationError
```

The signatures follow [Standard Webhooks](https://www.standardwebhooks.com/), so its libraries should
work too. [receiver.py](src/apiplatform/receiver.py) is a complete receiver.

## API

| Endpoint | Scope | Purpose |
|---|---|---|
| `POST /v1/chat/completions` | `chat` | OpenAI-style chat, without streaming |
| `POST /v1/embeddings` | `embeddings` | OpenAI-style embeddings |
| `GET /v1/models` | any key | models you can name |
| `POST /v1/jobs`, `GET /v1/jobs`, `GET /v1/jobs/{id}` | `jobs` | batch jobs |
| `GET /v1/usage` | `usage:read` | tokens per hour, and the quota |
| `/v1/keys`, `POST /v1/webhook-secret/rotate` | `keys:write` | list, create, rotate and revoke keys |
| `/admin/tenants` | admin token | tenants, their limits, users and first keys |
| `GET /metrics` | admin token | Prometheus metrics per tenant |
| `GET /healthz` | none | health check |

The full contract is [docs/openapi.json](docs/openapi.json). A running server shows it at `/docs`.

## Results

Three runs of `make bench` on 2026-12-22, each about a minute. The machine is a shared VPS with 2 vCPUs
and 836 MiB of memory, and the client ran on it too. The model is fake and answers in 20 ms. Ranges
show the lowest and highest run; the raw numbers are in [reports/](reports).

| Check | Result |
|---|---|
| Added by the gateway at 20 requests/s | p50 3.4 to 3.5 ms, p95 4.8 to 6.1 ms |
| 40 requests/s through the gateway | 960 of 960 answered; p95 38 and 39 ms, and 1356 ms in one run |
| Burst of 300 calls at a limit of 120/min | 122 to 124 allowed; the limit permits at most 126 |
| Tokens reported, metered and counted in the quota | equal for every tenant, 64,172 to 67,068 per run |
| Webhooks to a receiver that fails twice first | 60 of 60 delivered, p95 1.27 s after the job |

In the run with 1356 ms, the load generator itself stood still for 1272 ms, so that number says more
about the shared machine than about the gateway.

**A noisy neighbour.** A quiet tenant sends 10 requests/s while another sends 60. The model has one slot
and a queue of 50.

| Quiet tenant | Answered, of 80 | p50 | p95 |
|---|---|---|---|
| alone | 80, 80, 80 | 27.8 to 28.0 ms | 31 to 49 ms |
| beside a flood limited to 60/min | 80, 80, 80 | 30.1 to 32.1 ms | 382 to 469 ms |
| beside a flood without a limit | 48, 47, 39 | 24.0 to 1976 ms | 1082 to 4792 ms |

With the limit, the quiet tenant loses no calls. Its p95 still rises, because the flood may spend its
60 calls at once and they fill the queue. Without a limit, about half of its calls fail with a `503`.
Fast refusals count in the latency, which is why one p50 there is low.

## Architecture

```mermaid
flowchart LR
    C[Client] --> G[gateway]
    G --> I[identity]
    G --> M[inference]
    G --> J[jobs]
    G --> U[metering]
    J --> M
    M -- usage events --> U
    J -- signed webhook --> R[Tenant's receiver]
    M --> P[gatewaykit and the model]
```

`make serve` runs all five services in one process. `apiplatform serve gateway` and its siblings run
them apart, with the same code and HTTP between them. Read the [design](docs/DESIGN.md) for the data
flow and failure modes, the [threat model](docs/THREAT_MODEL.md) for attacks and defences, and the
[decision records](docs/adr) for the reasons.

## Configuration

Settings are environment variables or lines in `.env`. These are the ones you are most likely to change:

| Variable | Default | Meaning |
|---|---|---|
| `APIPLATFORM_ADMIN_TOKEN` | none | token for `/admin` and `/metrics`, at least 16 characters |
| `APIPLATFORM_INTERNAL_TOKEN` | random in one process | shared by services that run apart |
| `APIPLATFORM_MODELS_CONFIG` | `configs/base.yaml` | models and providers |
| `APIPLATFORM_DATABASE_URL` | SQLite files in `runs/data` | one database per service, by `{name}` |
| `APIPLATFORM_MAX_CONCURRENCY` | `8` | model calls at the same time |
| `APIPLATFORM_MAX_QUEUE` | `200` | calls that wait for a slot; more get a `503` |
| `APIPLATFORM_KEY_CACHE_TTL_S` | `10` | how long a revoked key can still work |

All settings, with descriptions, are in [settings.py](src/apiplatform/settings.py). For a real model,
start from [configs/openai.example.yaml](configs/openai.example.yaml).

## Limitations

- **Never run here:** Postgres, the [compose file](docker-compose.yml), the Docker image, and a real
  model provider. The code and configuration for them exist.
- The five services have run on five HTTP ports inside one test process, not on separate machines.
- No streaming. A request with `stream` is refused, because its cost is not known up front.
- Limits cap each tenant but do not share the model fairly between tenants, as the results show.
- A repeated job request with the same `Idempotency-Key` still counts as a request.
- The demo model echoes its input, so "summaries" are the start of each document.
- The services talk REST. The gRPC contracts in [proto/](proto/README.md) compile but nothing uses them.

## Roadmap

1. A fair queue in front of the model, with priority tiers
2. Streaming, with the tokens counted when a stream breaks off
3. Redis for the limits and NATS for usage events
4. Billing, first against Stripe's test mode
5. An admin interface, then Kubernetes with canary releases

## Development

```bash
make lint test
make bench
```

`make bench` writes `runs/bench.json`. The code is in [src/apiplatform/](src/apiplatform), one folder
per service, with shared parts in `core/`. The prompts and documents in the tests and the bench were
written for this project. CI runs lint, tests and the smoke run without a model key.

## Getting help

Questions and bug reports are welcome in the
[issues](https://github.com/MAJIIDMN/ai-api-platform/issues). For a vulnerability, leave the details out
of the issue and ask for a private channel.

## License

[MIT](LICENSE)
