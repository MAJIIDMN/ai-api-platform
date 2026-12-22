# 0009. Accept only request fields whose cost can be bounded

Status: accepted, 2026-12-22

## Context

The chat endpoint follows the OpenAI format. Limits rest on a reservation of prompt plus `max_tokens` ([0003](0003-limits-in-a-shared-database.md)). Fields such as `n` or `max_completion_tokens` can make a real provider produce more than that.

## Options

- Forward unknown fields, as OpenAI-compatible proxies usually do.
- Ignore them silently.
- Refuse them with a 400 that names the field.

## Decision

Refuse. The accepted fields are `model`, `messages` with text content, `max_tokens` (default 512), `temperature` and `stream: false`.

Streaming is refused for the same reason: usage would have to be settled in the middle of a stream and when a client leaves.

## Consequences

- A client learns at once that a field has no effect here.
- OpenAI SDKs should work for plain chat calls, which has not been tried. Tools, images and streaming do not.
- The prompt part is an estimate of four characters per token. If the provider's tokenizer counts more, a call can exceed its reservation by the difference, and it is settled at the provider's number.
