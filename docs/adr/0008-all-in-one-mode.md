# 0008. Run all services in one process by calling them through ASGI

Status: accepted, 2026-12-22

## Context

Five Python processes are a lot for a laptop demo, for CI and for the 836 MiB machine this was built on. Five services are also a lot to reason about before there is load that asks for them.

## Options

- Only separate processes.
- Direct function calls in one process, a second code path beside HTTP.
- The same apps and the same clients, with httpx's ASGI transport in place of TCP.

## Decision

The third. `apiplatform serve all` builds the five apps and gives each client an app instead of a URL. Only the gateway is bound to a port. The internal token is generated at start.

## Consequences

- Both modes run the same routes, validation, errors and authentication. The same tenant walk is tested in one process and over five ports.
- Each service still has its own database, so splitting later moves no data.
- One Python process uses about one CPU core. The bench results describe this mode.
