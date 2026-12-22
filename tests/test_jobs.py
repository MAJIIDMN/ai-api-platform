import pytest

from apiplatform.contracts import SubmitJob
from apiplatform.jobs.store import JobStore
from tests.platform import PlatformUnderTest

pytestmark = pytest.mark.anyio
DOCUMENTS = ["The first report. " * 10, "The second report is short."]


def job(documents=DOCUMENTS, **fields):
    return {"model": "demo-chat", "documents": documents, "max_tokens": 5, **fields}


def flaky_config(tmp_path, **provider):
    path = tmp_path / "flaky.yaml"
    options = ", ".join(f"{k}: {v}" for k, v in provider.items())
    path.write_text(
        "name: flaky\n"
        f"providers: {{local: {{impl: fake, mode: echo, {options}}}}}\n"
        "models: {demo-chat: {targets: [{provider: local, model: m}]}}\n"
        "resilience: {max_retries: 0, breaker: {failure_threshold: 1000}}\n"
        "cache: {exact: false}\n"
    )
    return path


async def finish(platform):
    """Work through the queue, moving the clock over every retry delay."""
    for _ in range(12):
        await platform.settle()
        platform.clock.tick(120)


async def test_a_job_summarizes_every_document_and_is_metered(platform):
    _, acme = await platform.tenant()
    accepted = await acme.post("/v1/jobs", json=job())
    assert accepted.status_code == 202
    created = accepted.json()
    assert (created["state"], len(created["items"])) == ("queued", 2)

    await platform.settle()
    done = (await acme.get(f"/v1/jobs/{created['id']}")).json()
    assert done["state"] == "succeeded" and done["finished_at"]
    outputs = [item["output"] for item in done["items"]]
    assert outputs == ["The first report. Th", "The second report is"]

    usage = (await acme.get("/v1/usage")).json()
    assert usage["totals"]["requests"] == 2
    assert usage["totals"]["total_tokens"] == done["usage"]["total_tokens"]
    assert usage["quota"]["used"] == done["usage"]["total_tokens"]
    assert usage["quota"]["reserved"] == 0


async def test_an_idempotency_key_returns_the_first_job(platform):
    _, acme = await platform.tenant()
    headers = {"Idempotency-Key": "batch-7"}
    first = await acme.post("/v1/jobs", json=job(), headers=headers)
    again = await acme.post("/v1/jobs", json=job(), headers=headers)
    assert again.json()["id"] == first.json()["id"]
    assert (first.status_code, again.status_code) == (202, 200)
    different = await acme.post("/v1/jobs", json=job(["Other"]), headers=headers)
    assert different.status_code == 409
    assert different.json()["error"]["code"] == "idempotency_key_reused"

    _, other = await platform.tenant("Other")
    theirs = await other.post("/v1/jobs", json=job(), headers=headers)
    assert theirs.json()["id"] != first.json()["id"], "keys are scoped to the tenant"

    await platform.settle()
    usage = (await acme.get("/v1/usage")).json()
    assert usage["totals"]["requests"] == 2
    assert usage["quota"]["reserved"] == 0, "the repeated calls hold nothing"


async def test_failed_documents_are_retried_and_billed_once(tmp_path, clock):
    config = flaky_config(tmp_path, failure_rate=0.5, seed=3)
    platform = PlatformUnderTest(
        tmp_path / "data", clock, models_config=config, job_max_attempts=10
    )
    _, acme = await platform.tenant()
    created = (await acme.post("/v1/jobs", json=job([f"Document {i}" for i in range(12)]))).json()
    await finish(platform)
    done = (await acme.get(f"/v1/jobs/{created['id']}")).json()
    assert done["state"] == "succeeded"
    assert max(item["attempts"] for item in done["items"]) > 1
    usage = (await acme.get("/v1/usage")).json()
    assert usage["totals"]["requests"] == 12
    assert usage["totals"]["total_tokens"] == done["usage"]["total_tokens"]
    await platform.close()


async def test_a_job_fails_after_the_last_attempt_and_costs_nothing(tmp_path, clock):
    config = flaky_config(tmp_path, always_fail="true")
    platform = PlatformUnderTest(tmp_path / "data", clock, models_config=config, job_max_attempts=3)
    _, acme = await platform.tenant()
    created = (await acme.post("/v1/jobs", json=job(["One"]))).json()
    await finish(platform)
    done = (await acme.get(f"/v1/jobs/{created['id']}")).json()
    assert done["state"] == "failed"
    assert (done["items"][0]["attempts"], done["items"][0]["output"]) == (3, None)
    assert "unavailable" in done["items"][0]["error"]
    usage = (await acme.get("/v1/usage")).json()
    assert (usage["quota"]["used"], usage["quota"]["reserved"]) == (0, 0)
    await platform.close()


async def test_an_error_that_cannot_heal_is_not_retried(platform):
    _, acme = await platform.tenant()
    created = (await acme.post("/v1/jobs", json=job(["One"], model="gpt-nope"))).json()
    await platform.settle()
    done = (await acme.get(f"/v1/jobs/{created['id']}")).json()
    assert (done["state"], done["items"][0]["attempts"]) == ("failed", 1)


async def test_a_job_that_does_not_fit_the_quota_is_refused(platform):
    _, acme = await platform.tenant(monthly_tokens=20)
    response = await acme.post("/v1/jobs", json=job())
    assert (response.status_code, response.json()["error"]["code"]) == (429, "quota_exceeded")
    assert (await acme.get("/v1/jobs")).json() == []


async def test_jobs_are_private_to_their_tenant(platform):
    _, acme = await platform.tenant()
    _, other = await platform.tenant("Other")
    created = (await acme.post("/v1/jobs", json=job())).json()
    assert (await other.get(f"/v1/jobs/{created['id']}")).status_code == 404
    assert (await other.get("/v1/jobs")).json() == []
    [listed] = (await acme.get("/v1/jobs")).json()
    assert listed["id"] == created["id"] and "items" not in listed


async def test_jobs_need_their_scope(platform):
    _, chat_only = await platform.tenant(scopes=["chat"])
    assert (await chat_only.post("/v1/jobs", json=job())).status_code == 403


@pytest.fixture
def store(tmp_path, clock):
    store = JobStore(
        f"sqlite:///{tmp_path}/jobs.db", clock=clock, max_attempts=2, backoff_s=1, lease_s=30
    )
    yield store
    store.close()


def submit(store, name="job_1", documents=("a",)):
    return store.submit(
        SubmitJob(id=name, tenant_id="ten_a", idempotency_key=None, **job(list(documents)))
    )


async def test_two_workers_never_get_the_same_document(store):
    submit(store, documents=("a", "b", "c"))
    first, second = store.claim(2), store.claim(2)
    assert [i.index for i in first] == [0, 1] and [i.index for i in second] == [2]


async def test_a_dead_workers_document_is_taken_over_and_its_late_answer_ignored(store, clock):
    submit(store)
    [stale] = store.claim(1)
    assert store.claim(1) == []
    clock.tick(31)
    [fresh] = store.claim(1)
    assert fresh.attempt == 2
    store.complete(stale, "late", 1, 1)
    assert store.get("ten_a", "job_1").state == "running"
    store.complete(fresh, "good", 1, 1)
    assert store.get("ten_a", "job_1").items[0].output == "good"


async def test_a_document_that_kills_its_workers_ends_as_failed(store, clock):
    submit(store)
    for _ in range(2):
        assert len(store.claim(1)) == 1
        clock.tick(31)
    assert store.claim(1) == []
    assert store.get("ten_a", "job_1").state == "failed"
