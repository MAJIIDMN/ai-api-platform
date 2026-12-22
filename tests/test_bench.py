import asyncio

import httpx
import pytest

from apiplatform.bench import open_loop, percentile


def test_percentile_is_the_nearest_rank():
    values = list(range(1, 101))
    assert percentile(values, 0.95) == 95
    assert percentile([7.0], 0.5) == 7.0
    assert percentile([1, 2, 3, 4], 0.5) == 2


@pytest.mark.anyio
async def test_open_loop_counts_the_wait_a_slow_server_causes():
    """One slot of 20 ms at 100 rps: each request waits 10 ms longer than the one before."""
    slot = asyncio.Lock()

    async def send(i):
        async with slot:
            await asyncio.sleep(0.02)
        return httpx.Response(200, json={"usage": {"total_tokens": 3}})

    load = await open_loop(send, rps=100, seconds=0.1)
    assert (load.statuses[200], load.tokens) == (10, 30)
    assert max(load.latencies_ms) >= 100
