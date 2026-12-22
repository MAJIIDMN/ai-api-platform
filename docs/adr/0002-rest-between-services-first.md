# 0002. REST between services first, gRPC contracts written down

Status: accepted, 2026-12-22

## Context

The project guideline asks for gRPC between services. The services are Python, the messages are small, and the same request passes through FastAPI at the edge anyway.

## Options

- gRPC from the start, with generated code and a second server per service.
- JSON over HTTP with typed clients, and the Protobuf contracts written next to it.

## Decision

JSON over HTTP. Each service has a client class in [clients.py](../../src/apiplatform/clients.py) that takes and returns the Pydantic models of [contracts.py](../../src/apiplatform/contracts.py). The same contracts exist in [proto/](../../proto/README.md), and a test compares the fields.

## Consequences

- One server stack, one error format, and calls that can be read with curl.
- The transport is hidden behind the clients, which makes the all-in-one mode possible ([0008](0008-all-in-one-mode.md)) and leaves gRPC as a change in one module plus the servers.
- No generated stubs, streaming or deadlines that travel with a call. Each client sets its own timeout.
