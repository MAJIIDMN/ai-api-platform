import asyncio
import json

import pytest

from apiplatform.core.telemetry import JsonFormatter
from tests.platform import ADMIN, PlatformUnderTest, chat

pytestmark = pytest.mark.anyio
CHAT = "/v1/chat/completions"


async def test_a_tenant_flow_from_sign_up_to_usage(platform):
    tenant, acme = await platform.tenant(monthly_tokens=10_000)
    answer = await acme.post(CHAT, json=chat("abcdefgh", max_tokens=50))
    assert answer.status_code == 200
    assert answer.json()["choices"][0]["message"]["content"] == "abcdefgh"
    assert answer.json()["usage"] == {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}
    vectors = await acme.post("/v1/embeddings", json={"model": "demo-embed", "input": ["abcd"]})
    assert vectors.json()["usage"]["total_tokens"] == 1

    await platform.settle()
    usage = (await acme.get("/v1/usage")).json()
    assert usage["tenant_id"] == tenant["id"]
    assert usage["totals"]["total_tokens"] == 5
    assert (usage["quota"]["used"], usage["quota"]["reserved"]) == (5, 0)
    assert usage["quota"]["resets_at"].startswith("2027-01-01")


async def test_requests_without_a_working_key_are_refused(platform):
    for client in (platform.client(), platform.client("nope"), platform.client(ADMIN)):
        response = await client.post(CHAT, json=chat())
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_api_key"


async def test_a_key_only_opens_what_its_scopes_name(platform):
    _, reader = await platform.tenant(scopes=["usage:read"])
    assert (await reader.get("/v1/usage")).status_code == 200
    calls = [
        ("POST", CHAT, chat()),
        ("POST", "/v1/embeddings", {"model": "demo-embed", "input": "x"}),
        ("GET", "/v1/keys", None),
        ("POST", "/v1/webhook-secret/rotate", {}),
    ]
    for method, path, body in calls:
        response = await reader.request(method, path, json=body)
        assert response.status_code == 403, path
        assert response.json()["error"]["code"] == "missing_scope"


async def test_a_burst_over_the_limit_gets_honest_429s(platform):
    _, acme = await platform.tenant(requests_per_min=5)
    responses = await asyncio.gather(*(acme.post(CHAT, json=chat()) for _ in range(12)))
    assert sorted(r.status_code for r in responses) == [200] * 5 + [429] * 7
    refused = next(r for r in responses if r.status_code == 429)
    assert refused.headers["retry-after"] == "12"
    assert refused.headers["x-ratelimit-limit-requests"] == "5"
    assert refused.headers["x-ratelimit-remaining-requests"] == "0"
    platform.clock.tick(12)
    assert (await acme.post(CHAT, json=chat())).status_code == 200


async def test_the_monthly_quota_ends_in_a_429_and_is_never_overrun(platform):
    tenant, acme = await platform.tenant(monthly_tokens=30)
    statuses = []
    for _ in range(8):
        statuses.append((await acme.post(CHAT, json=chat("abcdefgh", max_tokens=8))).status_code)
    assert statuses[:6] == [200] * 6 and statuses[-1] == 429
    await platform.settle()
    usage = (await acme.get("/v1/usage")).json()
    assert usage["quota"]["used"] == usage["totals"]["total_tokens"] <= 30


async def test_a_failed_model_call_gives_the_reservation_back(tmp_path, clock):
    broken = tmp_path / "broken.yaml"
    broken.write_text(
        "name: broken\n"
        "providers: {local: {impl: fake, always_fail: true}}\n"
        "models: {demo-chat: {targets: [{provider: local, model: m}]}}\n"
        "resilience: {max_retries: 0}\n"
        "cache: {exact: false}\n"
    )
    platform = PlatformUnderTest(tmp_path / "data", clock, models_config=broken)
    _, acme = await platform.tenant()
    assert (await acme.post(CHAT, json=chat())).status_code == 503
    await platform.settle()
    usage = (await acme.get("/v1/usage")).json()
    assert usage["totals"]["requests"] == 0
    assert (usage["quota"]["used"], usage["quota"]["reserved"]) == (0, 0)
    await platform.close()


async def test_callers_cannot_choose_their_tenant_or_usage_id(platform):
    victim, _ = await platform.tenant("Victim")
    tenant, acme = await platform.tenant()
    forged = {"x-tenant-id": victim["id"], "x-usage-id": "same", "x-request-id": "same"}
    for _ in range(2):
        response = await acme.post(CHAT, json=chat("abcd"), headers=forged)
        assert response.headers["x-request-id"] != "same"
    await platform.settle()
    usage = (await acme.get("/v1/usage")).json()
    assert (usage["tenant_id"], usage["totals"]["requests"]) == (tenant["id"], 2)


@pytest.mark.parametrize(
    "extra", [{"n": 5}, {"max_completion_tokens": 9_000}, {"stream": True}, {"max_tokens": 0}]
)
async def test_fields_that_would_escape_the_reservation_are_refused(platform, extra):
    _, acme = await platform.tenant()
    response = await acme.post(CHAT, json=chat(**extra))
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


async def test_large_bodies_are_refused_with_or_without_a_length(platform):
    _, acme = await platform.tenant()
    body = json.dumps(chat("x" * 1_100_000)).encode()

    async def chunks():
        for i in range(0, len(body), 65_536):
            yield body[i : i + 65_536]

    headers = {"content-type": "application/json"}
    for content in (body, chunks()):
        response = await acme.post(CHAT, content=content, headers=headers)
        assert response.status_code == 413
        assert "error" in response.json()


async def test_a_tenant_manages_its_own_keys(platform):
    _, acme = await platform.tenant()
    made = (await acme.post("/v1/keys", json={"name": "ci", "scopes": ["chat"]})).json()
    ci = platform.client(made["key"])
    assert (await ci.post(CHAT, json=chat())).status_code == 200
    rotated = (await acme.post(f"/v1/keys/{made['id']}/rotate", json={})).json()
    assert (await platform.client(rotated["key"]).post(CHAT, json=chat())).status_code == 200
    names = [(k["name"], "key" in k) for k in (await acme.get("/v1/keys")).json()]
    assert names == [("test", False), ("ci", False), ("ci", False)]


async def test_revoking_a_key_takes_effect_at_once_on_this_gateway(platform):
    _, acme = await platform.tenant()
    made = (await acme.post("/v1/keys", json={"name": "ci"})).json()
    ci = platform.client(made["key"])
    assert (await ci.post(CHAT, json=chat())).status_code == 200
    assert (await acme.delete(f"/v1/keys/{made['id']}")).status_code == 200
    assert (await ci.post(CHAT, json=chat())).status_code == 401


async def test_other_gateways_notice_a_revoked_key_after_the_cache_ttl(platform):
    tenant, acme = await platform.tenant()
    [key] = (await acme.get("/v1/keys")).json()
    await platform.platform.identity.revoke_key(tenant["id"], key["id"])
    assert (await acme.get("/v1/usage")).status_code == 200
    platform.clock.tick(platform.settings.key_cache_ttl_s + 1)
    assert (await acme.get("/v1/usage")).status_code == 401


async def test_a_key_cannot_make_a_key_with_more_scopes(platform):
    _, limited = await platform.tenant(scopes=["keys:write", "chat"])
    response = await limited.post("/v1/keys", json={"name": "x", "scopes": ["jobs"]})
    assert response.status_code == 403
    assert (await limited.post("/v1/keys", json={"name": "x"})).status_code == 403
    allowed = await limited.post("/v1/keys", json={"name": "x", "scopes": ["chat"]})
    assert allowed.status_code == 201


async def test_a_key_cannot_rotate_its_way_to_more_scopes(platform):
    tenant, limited = await platform.tenant(scopes=["keys:write"])
    path = f"/admin/tenants/{tenant['id']}/keys"
    strong = await platform.admin("POST", path, 201, name="all")
    response = await limited.post(f"/v1/keys/{strong['id']}/rotate", json={})
    assert response.status_code == 403
    assert (await platform.client(strong["key"]).get("/v1/usage")).status_code == 200


async def test_tenants_cannot_reach_each_others_keys(platform):
    _, acme = await platform.tenant()
    _, other = await platform.tenant("Other")
    [key] = (await acme.get("/v1/keys")).json()
    assert (await other.delete(f"/v1/keys/{key['id']}")).status_code == 404
    assert (await other.post(f"/v1/keys/{key['id']}/rotate", json={})).status_code == 404
    assert (await other.delete("/v1/keys/key_x%3Fa=b")).status_code == 400
    assert (await acme.get("/v1/usage")).status_code == 200


async def test_admin_and_metrics_need_the_admin_token(platform):
    _, acme = await platform.tenant()
    for client in (platform.http, acme):
        assert (await client.post("/admin/tenants", json={"name": "x"})).status_code == 401
        assert (await client.get("/metrics")).status_code == 401


async def test_the_admin_manages_tenants_and_users(platform):
    tenant, acme = await platform.tenant()
    path = f"/admin/tenants/{tenant['id']}"
    await platform.admin("POST", f"{path}/users", 201, email="ada@acme.test", role="owner")
    assert [u["email"] for u in await platform.admin("GET", f"{path}/users")] == ["ada@acme.test"]
    await platform.admin("PATCH", path, status="suspended")
    platform.clock.tick(60)
    response = await acme.post(CHAT, json=chat())
    assert (response.status_code, response.json()["error"]["code"]) == (403, "tenant_suspended")
    assert (await platform.admin("GET", path))["status"] == "suspended"


async def test_metrics_are_labelled_per_tenant(platform):
    tenant, acme = await platform.tenant(requests_per_min=1)
    for _ in range(2):
        await acme.post(CHAT, json=chat("abcdefgh"))
    headers = {"Authorization": f"Bearer {ADMIN}"}
    text = (await platform.http.get("/metrics", headers=headers)).text
    name = tenant["id"]
    assert f'apiplatform_tokens_total{{kind="prompt",tenant="{name}"}} 2.0' in text
    assert f'apiplatform_limited_total{{reason="rate_limit_exceeded",tenant="{name}"}} 1.0' in text
    assert 'route="/v1/chat/completions",service="gateway",status="429"' in text


async def test_models_are_listed_for_any_key(platform):
    _, acme = await platform.tenant(scopes=["usage:read"])
    ids = [m["id"] for m in (await acme.get("/v1/models")).json()["data"]]
    assert ids == ["demo-chat", "demo-embed"]


async def test_a_burst_of_new_calls_verifies_the_key_once(platform):
    _, acme = await platform.tenant()
    await asyncio.gather(*(acme.get("/v1/models") for _ in range(20)))
    metrics = platform.platform.telemetry.render().decode()
    [line] = [x for x in metrics.splitlines() if "requests_total" in x and "keys/verify" in x]
    assert line.endswith(" 1.0")


async def test_one_request_id_links_the_logs_of_every_service(platform, caplog):
    tenant, acme = await platform.tenant()
    with caplog.at_level("INFO", logger="apiplatform.access"):
        response = await acme.post(CHAT, json=chat())
    lines = {r.route: r for r in caplog.records}
    edge, inner = lines[CHAT], lines["/internal/chat"]
    assert edge.request_id == inner.request_id == response.headers["x-request-id"]
    assert edge.tenant == inner.tenant == tenant["id"]
    logged = json.loads(JsonFormatter().format(edge))
    assert (logged["service"], logged["status"]) == ("gateway", 200)


async def test_a_crash_is_a_500_without_details(platform, monkeypatch):
    _, acme = await platform.tenant()

    async def boom(*_):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("apiplatform.clients.MeteringClient.report", boom)
    response = await acme.get("/v1/usage")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "secret" not in response.text


async def test_made_up_keys_do_not_push_working_keys_out_of_the_cache(platform, monkeypatch):
    monkeypatch.setattr("apiplatform.gateway.auth._MAX_KEYS", 3)
    _, acme = await platform.tenant()
    await acme.get("/v1/models")
    for i in range(6):
        assert (await platform.client(f"ak_{i}_x").get("/v1/models")).status_code == 401

    async def unreachable(*_):
        raise AssertionError("the key was looked up again")

    monkeypatch.setattr("apiplatform.clients.IdentityClient.verify_key", unreachable)
    assert (await acme.get("/v1/models")).status_code == 200
