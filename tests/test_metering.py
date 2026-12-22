from datetime import UTC, datetime, timedelta

import pytest

from apiplatform.clients import MeteringClient, connect
from apiplatform.contracts import UsageBatch, UsageEvent
from apiplatform.core.errors import ApiError
from apiplatform.core.telemetry import Telemetry
from apiplatform.inference.outbox import Outbox
from apiplatform.inference.relay import UsageRelay
from apiplatform.metering.app import create_app
from apiplatform.metering.store import MeteringStore

TOKEN = "internal-test-token"
NOON = datetime(2026, 12, 15, 12, tzinfo=UTC)
DAY = (NOON - timedelta(hours=12), NOON + timedelta(hours=12))


def event(event_id, tenant="ten_a", at=NOON, prompt=10, completion=5, **fields):
    defaults = {"kind": "chat", "model": "demo-chat"}
    return UsageEvent(
        event_id=event_id,
        tenant_id=tenant,
        prompt_tokens=prompt,
        completion_tokens=completion,
        occurred_at=at,
        **{**defaults, **fields},
    )


@pytest.fixture
def store(tmp_path):
    store = MeteringStore(f"sqlite:///{tmp_path}/metering.db")
    yield store
    store.close()


def test_events_become_hourly_rows_per_kind_and_model(store):
    store.ingest(
        [
            event("a"),
            event("b", at=NOON + timedelta(minutes=59)),
            event("c", at=NOON + timedelta(minutes=60)),
            event("d", kind="embeddings", model="demo-embed", completion=0),
        ]
    )
    report = store.report("ten_a", *DAY)
    rows = [(h.hour.hour, h.kind, h.requests, h.total_tokens) for h in report.hours]
    assert rows == [(12, "chat", 2, 30), (12, "embeddings", 1, 10), (13, "chat", 1, 15)]
    assert (report.totals.requests, report.totals.total_tokens) == (4, 55)


def test_a_repeated_event_counts_once(store):
    assert store.ingest([event("a"), event("b")]).accepted == 2
    again = store.ingest([event("b"), event("c"), event("c")])
    assert (again.accepted, again.duplicates) == (1, 2)
    assert store.report("ten_a", *DAY).totals.requests == 3


def test_a_report_covers_one_tenant_and_the_hours_asked_for(store):
    store.ingest([event("a"), event("b", tenant="ten_b"), event("c", at=NOON + timedelta(days=1))])
    report = store.report("ten_a", *DAY)
    assert report.totals.requests == 1
    assert store.report("ten_a", NOON, NOON).totals.requests == 0, "the end is exclusive"


class Lossy:
    """A metering client whose answers can get lost after the server has done the work."""

    def __init__(self, client):
        self._client = client
        self.lose = False

    async def ingest(self, batch):
        result = await self._client.ingest(batch)
        if self.lose:
            raise ConnectionError("the answer got lost")
        return result


@pytest.fixture
def client(store):
    app = create_app(store, internal_token=TOKEN, telemetry=Telemetry(), max_body_bytes=1_000_000)
    return MeteringClient(connect(app, internal_token=TOKEN))


@pytest.mark.anyio
async def test_the_relay_delivers_each_event_once_even_when_an_answer_is_lost(
    store, client, tmp_path
):
    outbox = Outbox(f"sqlite:///{tmp_path}/inference.db")
    metering = Lossy(client)
    relay = UsageRelay(outbox, metering, Telemetry(), batch=2)
    for name in "abc":
        outbox.add(event(name))

    metering.lose = True
    with pytest.raises(ConnectionError):
        await relay.step()
    assert outbox.count() == 3, "nothing is dropped before metering confirms it"

    metering.lose = False
    while await relay.step():
        pass
    assert outbox.count() == 0
    assert store.report("ten_a", *DAY).totals.requests == 3
    outbox.close()


@pytest.mark.anyio
async def test_the_client_reads_a_report_over_http(client):
    await client.ingest(UsageBatch(events=[event("a")]))
    report = await client.report("ten_a", *DAY)
    assert report.totals.total_tokens == 15
    with pytest.raises(ApiError) as e:
        await client.report("ten_a", NOON, NOON - timedelta(hours=1))
    assert e.value.status == 400
