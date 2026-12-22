# 0003. Keep rate limits in a shared SQL database and reserve before the call

Status: accepted, 2026-12-22

## Context

Limits kept in the memory of a gateway double when a second gateway starts. The usual shared store is Redis, which is not available on the machine this was built on. The size of an answer is only known after the call, yet a quota has to be checked before it.

## Options

- Buckets in process memory.
- Redis with Lua scripts, untested here.
- One SQL database for buckets, quotas and reservations.

For the unknown size: check what was used so far and charge afterwards, or reserve the largest possible amount and correct it.

## Decision

A `limits` database that every gateway and the job workers open, behind one class with two main calls: `admit` reserves prompt tokens plus `max_tokens`, `settle` replaces the reservation by the real usage. Each is one transaction.

This is the only database that two services share. It plays the part Redis would play and holds nothing else.

## Consequences

- Several gateways enforce one limit. A test runs two stores on one file and gets exactly the configured number of admissions.
- Parallel calls cannot overrun a nearly empty quota together. The price is that a tenant close to its limit can be refused although the real answer would have fitted. A lower `max_tokens` helps.
- An `admit` and a `settle` cost about 2 ms together on SQLite on the build machine.
- With SQLite all gateways have to run on one host. Postgres removes that limit; the locks for it are in the code but have not been run.
- A gateway that dies in the middle of a call leaves a reservation behind. It expires after five minutes, seven days for a job.
