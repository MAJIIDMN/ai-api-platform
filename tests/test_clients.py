import httpx
import pytest

from apiplatform.clients import IdentityClient
from apiplatform.core.errors import ApiError


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "status"),
    [(httpx.ConnectError, 503), (httpx.ReadTimeout, 504), (httpx.ReadError, 504)],
)
async def test_a_call_that_may_have_been_carried_out_is_told_apart(failure, status):
    def handler(request):
        raise failure("down", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://x")
    with pytest.raises(ApiError) as e:
        await IdentityClient(http).tenant("ten_a")
    assert e.value.status == status


@pytest.mark.anyio
async def test_an_answer_that_is_not_ours_becomes_a_plain_error():
    transport = httpx.MockTransport(lambda _: httpx.Response(502, text="<html>bad gateway</html>"))
    http = httpx.AsyncClient(transport=transport, base_url="http://x")
    with pytest.raises(ApiError) as e:
        await IdentityClient(http).tenant("ten_a")
    assert (e.value.status, e.value.message) == (502, "The identity service failed.")
