# Threat model: ai-api-platform
<!-- threat-model-format: 1 -->

## System

A self-hosted HTTP API that lets several tenants share a language model. The operator runs it as one
process or as five services. Only the gateway is meant to be reachable from the internet, behind a
reverse proxy that terminates TLS. The other services belong on a private network. The fake model,
`harness.py`, `smoke.py`, `bench.py`, `receiver.py` and the tests are tools and do not serve
tenants.

## Principals

- P1 Anonymous caller: anyone who can reach the gateway. Controls: whole requests. Trusted for:
  nothing.
- P2 Tenant: holds an API key. Controls: prompts, documents, webhook URLs, key names, idempotency
  keys. Trusted for: its own data, within the scopes of the key.
- P3 Webhook receiver: a server that a tenant names. Controls: DNS answers, response status, headers,
  body and timing. Trusted for: nothing.
- P4 Model provider: answers calls. Controls: text and token counts. Trusted for: the token counts,
  which become the bill.
- P5 Operator: holds the admin token, the internal token and the hosts. Trusted for: everything.

## Assets

- A1 API keys: whoever has one spends a tenant's quota and reads its jobs.
- A2 Tenant data: documents, summaries and usage.
- A3 Correct accounts: usage that is too low costs the operator, too high costs the tenant.
- A4 Webhook secrets: whoever has one can forge "job finished" messages to that tenant.
- A5 The internal network: other systems the platform's hosts can reach.
- A6 Availability for the other tenants while one misbehaves.

## Wanted

- W1 One tenant reads or changes another tenant's keys, jobs, users or usage. Where: S1, S3.
- W2 A caller gets model output that is not metered, or bills another tenant. Where: S1, S2.
- W3 A key gives itself more scopes or outlives its revocation beyond the cache time. Where: S1.
- W4 A webhook URL makes the platform connect to a private address. Where: S4.
- W5 A forged or replayed webhook passes `verify`. Where: S4.
- W6 One tenant, or an anonymous caller, makes the API unusable for others with few requests.
  Where: S1.
- W7 A key, token or webhook secret appears in logs, errors or metrics. Where: all.

## Not wanted

- N1 Attacks that need the admin token, the internal token or access to a host. Reason: P5 is trusted.
- N2 Finding out whether a key prefix exists by timing. Reason: the prefix is public by design and
  the secret behind it has 256 random bits. Source: [ADR 0004](adr/0004-scrypt-and-a-short-key-cache.md).
- N3 A revoked key that works for up to 10 seconds on another gateway. Reason: accepted for speed.
  Source: ADR 0004.
- N4 Flooding with raw traffic. Reason: belongs in the reverse proxy or the network in front.
- N5 Prompt injection that changes a summary. Reason: the model has no tools and sees only the
  tenant's own document, so a tenant can only mislead itself.
- N6 `APIPLATFORM_ALLOW_PRIVATE_WEBHOOKS=true`. Reason: documented as a switch for local demos.

## Validation

- V1 A finding names the request, the principal that sends it and the asset that is lost.
- V2 Reproduce it against `PlatformUnderTest` in [tests/platform.py](../tests/platform.py) or with
  `apiplatform serve all` and the fake model.

## Surfaces

### S1 Public API

- paths: `src/apiplatform/gateway/**`, `src/apiplatform/limits.py`, `src/apiplatform/core/http.py`
- reached by: P1, P2
- input: headers, path and query parameters, JSON bodies

| Threat | Defence | Test |
|---|---|---|
| Guessing or stealing keys from the database | 256-bit secrets, only a scrypt hash is stored | `test_the_database_never_holds_the_key` |
| Reaching another tenant's objects by id | the tenant comes from the key, and every query filters by it; foreign ids are a 404 | `test_tenants_cannot_reach_each_others_keys`, `test_jobs_are_private_to_their_tenant` |
| Sending `X-Tenant-Id`, `X-Usage-Id` or `X-Request-Id` | the gateway ignores them and sets its own | `test_callers_cannot_choose_their_tenant_or_usage_id` |
| Making or rotating a key to gain scopes | a key can only pass on scopes it has | `test_a_key_cannot_make_a_key_with_more_scopes`, `test_a_key_cannot_rotate_its_way_to_more_scopes` |
| Smuggling path or query parts into internal URLs | ids must match the exact form the platform issues | `test_tenants_cannot_reach_each_others_keys` |
| Spending more than the limit with parallel calls | the most a call could use is reserved in one transaction | `test_the_monthly_quota_ends_in_a_429_and_is_never_overrun`, `test_two_gateways_share_one_limit` |
| Spending more than was reserved with `n` or similar fields | unknown fields are refused | `test_fields_that_would_escape_the_reservation_are_refused` |
| Exhausting memory with a large body | 1 MB limit, counted while reading, so chunked bodies are covered | `test_large_bodies_are_refused_with_or_without_a_length` |
| Burning CPU with wrong keys | unknown prefixes cost no hash; two hashes at a time, 100 waiting | `test_wrong_keys_are_refused` for the result; the CPU cost is not measured |
| Growing memory with repeated wrong keys or made-up HTTP methods | refusals keep no traceback, and unknown methods share one metric label | `test_a_refused_key_does_not_pile_up_stack_frames`, `test_a_wrong_token_does_not_pile_up_stack_frames`, `test_made_up_methods_share_one_metric` |
| Reading `/metrics`, which names tenants | needs the admin token | `test_admin_and_metrics_need_the_admin_token` |

### S2 Inference and metering

- paths: `src/apiplatform/inference/**`, `src/apiplatform/metering/**`
- reached by: P2 through the gateway, P4

| Threat | Defence | Test |
|---|---|---|
| Answers of one tenant served to another from a cache | the service does not start with gatewaykit's cache on | `test_a_shared_response_cache_is_refused_at_start` |
| Usage lost when metering or its answer fails | an outbox row is written before the answer and removed only after metering confirms | `test_the_relay_delivers_each_event_once_even_when_an_answer_is_lost` |
| Usage counted twice | event ids are unique, and the sums change in the same transaction | `test_a_repeated_event_counts_once` |
| Filling the model's queue | bounded queue, then 503 | `test_calls_beyond_the_queue_are_turned_away` |

### S3 Internal APIs

- paths: `src/apiplatform/*/app.py`, `src/apiplatform/clients.py`
- reached by: P5, and whoever gets onto the private network

| Threat | Defence | Test |
|---|---|---|
| Calling a service directly and claiming to be any tenant | every internal route needs the shared token, compared in constant time | `test_the_http_api_needs_the_internal_token` |
| Reaching them in all-in-one mode | they are not bound to a port, and the token is random at each start | by construction |

The token travels in clear text between hosts unless the network encrypts it.

### S4 Webhooks

- paths: `src/apiplatform/jobs/egress.py`, `src/apiplatform/jobs/signing.py`, `src/apiplatform/jobs/webhooks.py`
- reached by: P2, P3

| Threat | Defence | Test |
|---|---|---|
| Forged message | HMAC-SHA256 over id, time and body with a secret per tenant | `test_forged_and_replayed_webhooks_are_refused` |
| Replayed message | five minute window; within it the receiver compares `webhook-id` | same, and `receiver.py` as the example |
| URL that leads into the private network | https only, all resolved addresses must be public, IPv6 forms that hide an IPv4 address are refused | `test_a_name_that_resolves_to_a_private_address_is_blocked` |
| DNS answer that changes after the check | the connection goes to the address that was checked | `test_the_connection_goes_to_the_address_that_was_checked` |
| Redirect to a private address | redirects are not followed | `test_a_receiver_that_redirects_or_hangs_is_a_failed_attempt` |
| Receiver that never finishes | one deadline for the whole exchange, and the response body is not read | same |
| Learning about the network from error texts | the tenant sees a status code or one of four fixed sentences | by construction |

## Global invariants

- G1 The tenant of a request comes from its API key and nothing else. Enforced:
  `src/apiplatform/gateway/app.py` `Edge.needs`.
- G2 Every successful model call leaves one usage event before its answer leaves the service.
  Enforced: `src/apiplatform/inference/service.py` `ModelService._record`.
- G3 Logs carry ids, never keys, prompts or documents. Enforced: `src/apiplatform/core/http.py`
  `_Edge`, which logs route templates instead of URLs and no bodies.

## Known gaps

- Webhook secrets and job documents are stored in plain text. Use disk encryption, or add a key
  service.
- Jobs and usage events are kept for ever. There is no deletion for a tenant that leaves.
- There is no limit on failed logins per address. Do that in the reverse proxy.
- A tenant with a high limit can slow the others down, because there is no fair queue.
- There is no audit log of admin calls beyond the access log.
- The internal token cannot be rotated without restarting all services together.
