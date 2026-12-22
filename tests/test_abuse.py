"""What a caller without a key can make the platform keep in memory."""

import pytest

from apiplatform.core.errors import ApiError, unauthorized
from apiplatform.core.http import require_token
from apiplatform.gateway.auth import Authenticator

pytestmark = pytest.mark.anyio


def _frames(error):
    count, traceback = 0, error.__traceback__
    while traceback:
        count, traceback = count + 1, traceback.tb_next
    return count


class _RefusingIdentity:
    async def verify_key(self, key):
        raise unauthorized()


async def test_a_refused_key_does_not_pile_up_stack_frames():
    auth = Authenticator(_RefusingIdentity(), ttl_s=10, clock=lambda: 0.0)
    frames = []
    for _ in range(50):
        with pytest.raises(ApiError) as caught:
            await auth.principal("ak_0_wrong")
        frames.append(_frames(caught.value))
    assert max(frames[1:]) == frames[1]


async def test_a_wrong_token_does_not_pile_up_stack_frames():
    check = require_token("right", lambda _: "wrong", unauthorized)
    frames = []
    for _ in range(50):
        with pytest.raises(ApiError) as caught:
            check(None)
        frames.append(_frames(caught.value))
    assert max(frames) == frames[0]


async def test_made_up_methods_share_one_metric(platform):
    for i in range(20):
        await platform.http.request(f"MADEUP{i}", "/v1/models")
    metrics = await platform.http.get(
        "/metrics", headers={"Authorization": "Bearer admin-test-token-0001"}
    )
    assert "MADEUP" not in metrics.text
    assert 'method="other"' in metrics.text
