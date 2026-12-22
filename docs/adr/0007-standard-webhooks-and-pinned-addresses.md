# 0007. Sign webhooks the Standard Webhooks way and connect only to checked addresses

Status: accepted, 2026-12-22

## Context

A receiver must be able to tell our webhook from a forged or replayed one. The URL comes from a tenant, so without checks the platform would send requests to any address a tenant names, including those of its own network.

## Options

- An own header with an HMAC over the body.
- The [Standard Webhooks](https://www.standardwebhooks.com) format: HMAC-SHA256 over message id, timestamp and body.

For the address: check the host name when the job is created, or check the resolved address at each delivery.

## Decision

Standard Webhooks, with a five minute window. [signing.py](../../src/apiplatform/jobs/signing.py) has `sign` and `verify` and imports only the standard library, so receivers can copy it. A test checks the published example.

At each delivery the host is resolved once. If any address is not public the delivery fails; otherwise the connection goes to the checked address, with the original name for TLS. Redirects are not followed.

## Consequences

- Receivers can use existing Standard Webhooks libraries.
- A DNS name that changes its answer between check and connection gains nothing.
- The secret has to be readable to sign with it, so it is stored in plain text, unlike API keys.
- Rotation replaces the secret at once. A webhook signed just before may fail at the receiver and is signed again on the next attempt.
- Local receivers need `APIPLATFORM_ALLOW_PRIVATE_WEBHOOKS=true`, which switches the address checks off.
