import asyncio

import pytest
from gatewaykit.config import GatewayConfig

from apiplatform.clients import InferenceClient, connect
from apiplatform.contracts import ChatRequest, EmbeddingRequest
from apiplatform.core.errors import ApiError
from apiplatform.core.telemetry import Telemetry
from apiplatform.inference.app import create_app
from apiplatform.inference.outbox import Outbox
from apiplatform.inference.service import ModelService

TOKEN = "internal-test-token"
pytestmark = pytest.mark.anyio


def config(**provider):
    return GatewayConfig.model_validate(
        {
            "name": "test",
            "providers": {"local": {"impl": "fake", "mode": "echo", **provider}},
            "models": {"demo-chat": {"targets": [{"provider": "local", "model": "demo-chat"}]}},
            "resilience": {"max_retries": 0},
            "cache": {"exact": False},
        }
    )


@pytest.fixture
def outbox(tmp_path, clock):
    outbox = Outbox(f"sqlite:///{tmp_path}/inference.db", clock=clock)
    yield outbox
    outbox.close()


@pytest.fixture
def client(outbox):
    def make(gateway=None, max_concurrency=8, max_queue=100):
        models = ModelService(
            gateway or config(),
            outbox,
            embedding_model="demo-embed",
            embedding_dim=64,
            max_concurrency=max_concurrency,
            max_queue=max_queue,
        )
        app = create_app(
            models, [], internal_token=TOKEN, telemetry=Telemetry(), max_body_bytes=100_000
        )
        return InferenceClient(connect(app, internal_token=TOKEN))

    return make


def ask(text="Hello there, model", **fields):
    messages = [{"role": "user", "content": text}]
    return ChatRequest(model="demo-chat", messages=messages, **fields)


async def test_chat_answers_and_records_what_the_model_reported(client, outbox):
    answer = await client().chat(
        ask("abcdefgh" * 4, max_tokens=3), tenant_id="ten_a", usage_id="u1"
    )
    assert answer.choices[0].message.content == "abcdefghabcd"
    assert answer.choices[0].finish_reason == "length"
    assert (answer.usage.prompt_tokens, answer.usage.completion_tokens) == (8, 3)
    [(_, event)] = outbox.pending(10)
    assert (event.event_id, event.tenant_id, event.kind) == ("u1", "ten_a", "chat")
    assert (event.prompt_tokens, event.completion_tokens) == (8, 3)


async def test_embeddings_answer_and_record_usage(client, outbox):
    request = EmbeddingRequest(model="demo-embed", input=["red apple", "red apple", "blue whale"])
    answer = await client().embed(request, tenant_id="ten_a", usage_id="u1")
    same, again, other = (item.embedding for item in answer.data)
    assert len(same) == 64 and same == again != other
    [(_, event)] = outbox.pending(10)
    assert (event.kind, event.prompt_tokens) == ("embeddings", answer.usage.total_tokens)


async def test_a_failed_call_costs_nothing(client, outbox):
    with pytest.raises(ApiError) as e:
        await client(config(always_fail=True)).chat(ask(), tenant_id="ten_a", usage_id="u1")
    assert e.value.status == 503
    assert outbox.pending(10) == []


async def test_unknown_models_are_a_404(client):
    unknown = ask().model_copy(update={"model": "gpt-nope"})
    with pytest.raises(ApiError) as e:
        await client().chat(unknown, tenant_id="ten_a", usage_id="u1")
    assert (e.value.status, e.value.code) == (404, "model_not_found")
    with pytest.raises(ApiError) as e:
        request = EmbeddingRequest(model="demo-chat", input="x")
        await client().embed(request, tenant_id="ten_a", usage_id="u2")
    assert e.value.status == 404


async def test_repeating_a_usage_id_records_it_once(client, outbox):
    inference = client()
    for _ in range(2):
        await inference.chat(ask(), tenant_id="ten_a", usage_id="job_1:0")
    assert len(outbox.pending(10)) == 1


async def test_calls_beyond_the_queue_are_turned_away(client):
    inference = client(config(latency_ms=50), max_concurrency=1, max_queue=1)
    calls = [inference.chat(ask(), tenant_id="ten_a", usage_id=f"u{i}") for i in range(4)]
    results = await asyncio.gather(*calls, return_exceptions=True)
    refused = [r for r in results if isinstance(r, ApiError)]
    assert len(refused) == 2
    assert {(e.status, e.code) for e in refused} == {(503, "overloaded")}
    assert refused[0].headers["retry-after"] == "1"


async def test_models_lists_chat_and_embedding_models(client):
    assert [m.id for m in (await client().models()).data] == ["demo-chat", "demo-embed"]


@pytest.mark.parametrize(
    "unsafe", [{"cache": {"exact": True}}, {"cache": {"exact": False, "semantic": {}}}]
)
async def test_a_shared_response_cache_is_refused_at_start(client, unsafe):
    shared = GatewayConfig.model_validate({**config().model_dump(), **unsafe})
    with pytest.raises(ValueError, match="between tenants"):
        client(shared)
