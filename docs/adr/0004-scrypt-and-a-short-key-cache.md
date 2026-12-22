# 0004. Hash API keys with scrypt and cache checks for ten seconds

Status: accepted, 2026-12-22

## Context

Keys must not be readable in the database. They carry 256 random bits, so a fast hash would also resist guessing. A slow hash still helps if keys ever become shorter or are chosen by people, and costs tens of milliseconds and 16 MiB per check.

## Options

- SHA-256 of the key: cheap on every request.
- argon2 through argon2-cffi: one more compiled dependency.
- scrypt from the standard library, with a cache in the gateway.

## Decision

scrypt (n = 2^14, r = 8, p = 1), with the parameters stored in the hash. The key has a public prefix, `ak_<prefix>_<secret>`, that finds the row. An unknown prefix is refused before any hashing. The gateway remembers a result for `APIPLATFORM_KEY_CACHE_TTL_S`, 10 seconds by default, under the SHA-256 of the key.

## Consequences

- A steady tenant pays for one hash every ten seconds. Calls that arrive together share one check.
- A key revoked through one gateway keeps working on the others for up to ten seconds.
- Someone who knows a prefix can force hashes by sending wrong secrets. The identity service runs two at a time and refuses a long queue, so this slows new keys down but not cached ones.
