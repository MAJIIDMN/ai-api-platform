import asyncio
import json

import httpx
import pytest

from apiplatform.core.errors import ApiError
from apiplatform.jobs.egress import BlockedAddress, check_url, pin
from apiplatform.jobs.signing import WebhookVerificationError, sign, verify
from apiplatform.receiver import Receiver
from tests.platform import PlatformUnderTest

pytestmark = pytest.mark.anyio
NOW = 1_614_265_330
SIGNING_KEY = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
BODY = b'{"test": 2432232314}'


async def test_the_signature_matches_the_standard_webhooks_example():
    """The worked example of https://www.standardwebhooks.com, not computed by this code."""
    headers = sign(SIGNING_KEY, "msg_p5jXN8AQM9LWM0D4loKWxJek", NOW, BODY)
    assert headers["webhook-signature"] == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    assert headers["webhook-timestamp"] == str(NOW)


async def test_a_valid_webhook_returns_its_payload():
    headers = sign(SIGNING_KEY, "msg_1", NOW, BODY)
    assert verify(SIGNING_KEY, headers, BODY, now=NOW + 299) == json.loads(BODY)
    shouting = {name.title(): value for name, value in headers.items()}
    assert verify(SIGNING_KEY, shouting, BODY, now=NOW)
    both = {**headers, "webhook-signature": "v1,b2xk " + headers["webhook-signature"]}
    assert verify(SIGNING_KEY, both, BODY, now=NOW), (
        "one good signature is enough during a rotation"
    )


@pytest.mark.parametrize(
    ("change", "body", "now"),
    [
        ({}, b'{"test": 1}', NOW),
        ({"webhook-id": "msg_2"}, BODY, NOW),
        ({"webhook-timestamp": str(NOW + 1)}, BODY, NOW),
        ({"webhook-timestamp": "soon"}, BODY, NOW),
        ({"webhook-signature": ""}, BODY, NOW),
        ({"webhook-signature": "v2,g0hM9SsE"}, BODY, NOW),
        ({"webhook-signature": "v1,\u00e9"}, BODY, NOW),
        ({}, BODY, NOW + 301),
        ({}, BODY, NOW - 301),
    ],
    ids=[
        "body",
        "id",
        "timestamp",
        "not-a-time",
        "empty",
        "version",
        "non-ascii",
        "too-old",
        "too-new",
    ],
)
async def test_forged_and_replayed_webhooks_are_refused(change, body, now):
    headers = {**sign(SIGNING_KEY, "msg_1", NOW, BODY), **change}
    with pytest.raises(WebhookVerificationError):
        verify(SIGNING_KEY, headers, body, now=now)


async def test_another_tenants_secret_does_not_verify():
    headers = sign("whsec_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "msg_1", NOW, BODY)
    with pytest.raises(WebhookVerificationError):
        verify(SIGNING_KEY, headers, BODY, now=NOW)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/hook",
        "ftp://example.com",
        "https://",
        "https://user:pw@example.com/",
        "not a url",
        "https://localhost/hook",
        "https://127.0.0.1/hook",
        "https://[::1]/hook",
        "https://169.254.169.254/latest/meta-data",
    ],
)
async def test_unusable_webhook_urls_are_refused_with_the_job(platform, url):
    _, acme = await platform.tenant()
    body = {"model": "demo-chat", "documents": ["x"], "webhook_url": url}
    response = await acme.post("/v1/jobs", json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (400, "invalid_webhook_url")


def resolver(*addresses):
    async def resolve(host, port):
        return list(addresses)

    return resolve


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:10.0.0.5",
        "64:ff9b::a00:5",
        "2002:a00:5::1",
        "::10.0.0.5",
        "::ffff:0:10.0.0.5",
        "fec0::1",
    ],
)
async def test_a_name_that_resolves_to_a_private_address_is_blocked(address):
    with pytest.raises(BlockedAddress):
        await pin("https://hook.example/x", resolver(address))
    with pytest.raises(BlockedAddress):
        await pin("https://hook.example/x", resolver("93.184.215.14", address))


async def test_a_public_ipv6_address_is_allowed():
    target = await pin("https://hook.example/x", resolver("2606:4700::1111"))
    assert target.url.host == "2606:4700::1111"


async def test_the_connection_goes_to_the_address_that_was_checked():
    target = await pin("https://hook.example:8443/x?y=1", resolver("93.184.215.14"))
    assert str(target.url) == "https://93.184.215.14:8443/x?y=1"
    assert target.headers == {"host": "hook.example:8443"}
    assert target.extensions == {"sni_hostname": "hook.example"}


async def test_check_url_allows_http_only_for_local_demos():
    check_url("http://127.0.0.1:18200/hook", allow_private=True)
    with pytest.raises(ApiError):
        check_url("http://127.0.0.1:18200/hook", allow_private=False)


HOOK = "http://receiver.test/hook"


@pytest.fixture
async def connected(tmp_path, clock):
    """A platform that delivers to a receiver in memory; `fail_first` makes the receiver flaky."""
    made = []

    def make(fail_first=0, **settings):
        receiver = Receiver(fail_first=fail_first, clock=clock)
        platform = PlatformUnderTest(
            tmp_path / str(len(made)),
            clock,
            webhook_transport=httpx.ASGITransport(receiver.app),
            allow_private_webhooks=True,
            **settings,
        )
        made.append(platform)
        return platform, receiver

    yield make
    for platform in made:
        await platform.close()


async def run_job(platform, client, **fields):
    body = {"model": "demo-chat", "documents": ["One", "Two"], "webhook_url": HOOK, **fields}
    created = (await client.post("/v1/jobs", json=body)).json()
    for _ in range(12):
        await platform.settle()
        platform.clock.tick(600)
    return (await client.get(f"/v1/jobs/{created['id']}")).json()


async def test_the_end_of_a_job_is_announced_with_a_signed_webhook(connected):
    platform, receiver = connected()
    tenant, acme = await platform.tenant()
    receiver.secret = tenant["webhook_secret"]
    done = await run_job(platform, acme)
    [payload] = receiver.accepted.values()
    assert payload["type"] == "job.succeeded"
    assert payload["data"] == {
        "job_id": done["id"],
        "state": "succeeded",
        "documents": 2,
        "failed": 0,
        "usage": done["usage"],
    }
    assert (done["webhook"]["state"], done["webhook"]["attempts"]) == ("delivered", 1)


async def test_a_flaky_receiver_gets_the_webhook_once_under_the_same_id(connected):
    platform, receiver = connected(fail_first=3)
    tenant, acme = await platform.tenant()
    receiver.secret = tenant["webhook_secret"]
    done = await run_job(platform, acme)
    assert len(receiver.accepted) == 1 and receiver.attempts == 4
    assert (done["webhook"]["state"], done["webhook"]["attempts"]) == ("delivered", 4)
    assert list(receiver.accepted) == [done["webhook"]["id"]]


async def test_delivery_stops_after_the_last_attempt(connected):
    platform, receiver = connected(fail_first=99, webhook_max_attempts=3)
    tenant, acme = await platform.tenant()
    receiver.secret = tenant["webhook_secret"]
    done = await run_job(platform, acme)
    assert done["state"] == "succeeded"
    assert (done["webhook"]["state"], done["webhook"]["attempts"]) == ("failed", 3)
    assert done["webhook"]["last_error"] == "The receiver answered 503."
    assert receiver.attempts == 3


async def test_a_rotated_secret_signs_the_next_webhook(connected):
    platform, receiver = connected()
    _, acme = await platform.tenant()
    receiver.secret = (await acme.post("/v1/webhook-secret/rotate")).json()["webhook_secret"]
    assert (await run_job(platform, acme))["webhook"]["state"] == "delivered"


async def test_a_receiver_that_redirects_or_hangs_is_a_failed_attempt(tmp_path, clock):
    async def handler(request):
        if request.url.path == "/hang":
            await asyncio.sleep(30)
        return httpx.Response(302, headers={"location": "http://169.254.169.254/"})

    platform = PlatformUnderTest(
        tmp_path,
        clock,
        webhook_transport=httpx.MockTransport(handler),
        allow_private_webhooks=True,
        webhook_max_attempts=1,
        webhook_timeout_s=0.05,
    )
    _, acme = await platform.tenant()
    moved = await run_job(platform, acme)
    assert moved["webhook"]["last_error"] == "The receiver answered 302."
    hung = await run_job(platform, acme, webhook_url="http://receiver.test/hang")
    assert hung["webhook"]["last_error"] == "The receiver did not answer in time."
    await platform.close()
