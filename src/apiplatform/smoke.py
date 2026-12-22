"""One tenant's life against a real server: sign up, call, hit a limit, run a job, read usage."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

from apiplatform.harness import Server, platform_process, serving
from apiplatform.receiver import Receiver

CHAT = {"model": "demo-chat", "messages": [{"role": "user", "content": "Say this back to me."}]}


class SmokeFailure(Exception):
    pass


def check(what: str, ok: bool, detail: Any = "") -> None:
    if not ok:
        raise SmokeFailure(f"{what}: {detail}")
    print(f"ok  {what}")


def wait_for(read: Callable[[], Any], done: Callable[[Any], bool], timeout_s: float = 20) -> Any:
    """Poll until `done`; returns the last value either way."""
    deadline = time.monotonic() + timeout_s
    while not done(value := read()) and time.monotonic() < deadline:
        time.sleep(0.1)
    return value


def walk(server: Server, receiver: Receiver, hook_url: str) -> None:
    tenant = server.tenant("smoke")
    receiver.secret = tenant["webhook_secret"]
    headers = {"Authorization": f"Bearer {tenant['key']}"}
    with httpx.Client(base_url=server.url, headers=headers, timeout=30) as api:
        check("a call without a key is refused", httpx.post(f"{server.url}/v1/jobs").is_error)

        chat = api.post("/v1/chat/completions", json=CHAT)
        check("chat answers", chat.status_code == 200, chat.text)
        vectors = api.post("/v1/embeddings", json={"model": "demo-embed", "input": "red apple"})
        check("embeddings answer", vectors.status_code == 200, vectors.text)

        small = server.tenant("small", requests_per_min=1)
        with httpx.Client(headers={"Authorization": f"Bearer {small['key']}"}) as limited:
            second = [limited.post(f"{server.url}/v1/chat/completions", json=CHAT) for _ in "12"][1]
        wait = second.headers.get("retry-after")
        check(f"over the limit is a 429 (Retry-After {wait})", second.status_code == 429 and wait)

        documents = ["The first report. " * 20, "The second report."]
        body = {"model": "demo-chat", "documents": documents, "webhook_url": hook_url}
        created = api.post("/v1/jobs", json=body)
        check("a job is accepted", created.status_code == 202, created.text)
        path = f"/v1/jobs/{created.json()['id']}"
        job = wait_for(lambda: api.get(path).json(), lambda j: j["finished_at"])
        check("the job succeeds", job["state"] == "succeeded", job)
        wait_for(lambda: receiver.accepted, bool)
        check(
            "a signed webhook announces it",
            [p["data"]["job_id"] for p in receiver.accepted.values()] == [job["id"]],
            f"accepted {receiver.accepted}, rejected {receiver.rejected}",
        )

        reported = sum(part["usage"]["total_tokens"] for part in (chat.json(), vectors.json(), job))
        usage = wait_for(
            lambda: api.get("/v1/usage").json(), lambda u: u["totals"]["requests"] == 4
        )
        metered, quota = usage["totals"]["total_tokens"], usage["quota"]["used"]
        check(
            f"metered = quota = reported ({reported} tokens)",
            metered == quota == reported,
            f"metered {metered}, quota {quota}",
        )

        [key] = api.get("/v1/keys").json()
        api.delete(f"/v1/keys/{key['id']}")
        check("a revoked key is refused", api.get("/v1/usage").status_code == 401)


def run(port: int = 18110) -> None:
    receiver = Receiver()
    with (
        serving(receiver.app, port + 1) as receiver_url,
        platform_process(port=port, allow_private_webhooks=True) as server,
    ):
        walk(server, receiver, f"{receiver_url}/hook")
    print("smoke ok")
