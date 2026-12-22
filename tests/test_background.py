import asyncio
import logging

import pytest

from apiplatform.core import background
from apiplatform.core.background import Loop
from apiplatform.core.errors import unavailable


@pytest.mark.anyio
async def test_a_failing_loop_waits_longer_each_time_and_recovers(monkeypatch, caplog):
    outcomes = iter([unavailable("metering is down")] * 4 + [False, ValueError("a bug"), False])
    waits = []

    async def step():
        outcome = next(outcomes, None)
        if outcome is None:
            raise asyncio.CancelledError
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(background.asyncio, "sleep", sleep)
    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        await Loop("relay", step, idle_s=1, max_wait_s=5).run()
    assert waits == [2, 4, 5, 5, 1, 2, 1]
    traced = [r for r in caplog.records if r.exc_info]
    assert len(caplog.records) == 5
    assert len(traced) == 1, "an outage needs one line, a bug its traceback"
