import asyncio
from pathlib import Path

import pytest
from gatewaykit.config import load_config
from gatewaykit.core.schemas import ChatCompletionRequest
from gatewaykit.gateway import Gateway

ROOT = Path(__file__).parent.parent


def test_base_config_answers_offline():
    gateway = Gateway(load_config(ROOT / "configs/base.yaml"))
    request = ChatCompletionRequest(
        model="demo-chat", messages=[{"role": "user", "content": "Hello there"}]
    )
    result = asyncio.run(gateway.handle(request, None))
    assert result.response.text == "Hello there"


@pytest.mark.parametrize("path", sorted((ROOT / "configs").glob("*.yaml")), ids=lambda p: p.name)
def test_every_config_keeps_the_cache_off(path):
    cache = load_config(path).cache
    assert not cache.exact and cache.semantic is None
