import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    """A clock the test moves by hand. Starts on 2026-12-15 12:00:00 UTC."""

    def __init__(self, now: float = 1_797_336_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()
