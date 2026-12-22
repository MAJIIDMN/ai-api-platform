# 0001. Call models through gatewaykit, pinned by tag

Status: accepted, 2026-12-22

## Context

Calling a model needs retries, a circuit breaker, fallback, provider adapters and an offline fake. [gatewaykit](https://github.com/MAJIIDMN/gatewaykit) has them, with tests. It also has API keys, limits and a usage log, but those come from a config file and live in one process.

## Options

- Use gatewaykit's own server as the gateway and write its key list from the identity data.
- Copy the parts that are needed.
- Use it as a library inside the inference service and keep tenants, keys, limits and metering here.

## Decision

The third. The inference service calls `Gateway.handle` with no key. The platform also uses the kit's token bucket arithmetic, error object, token estimate and hashing embedder.

Two small gaps were generic and were fixed in the kit as v0.1.4: the fake provider now honours `max_tokens`, and a token bucket can be stored and resumed.

## Consequences

- To gatewaykit every call comes from one anonymous caller. Its response cache would therefore share answers between tenants, so the service refuses to start when a config turns the cache on.
- A real provider is a config change: [configs/openai.example.yaml](../../configs/openai.example.yaml).
