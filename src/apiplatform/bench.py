"""Load, isolation and accuracy measurements against real server processes on this machine.

Requests leave on a fixed schedule whether or not earlier ones have returned, and latency counts
from the scheduled moment, so a slow server cannot hide its queue by slowing the client down.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import platform as host
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from apiplatform.core.http import INTERNAL_AUTH, TENANT, USAGE_ID
from apiplatform.harness import Server, platform_process, serving
from apiplatform.receiver import Receiver
from apiplatform.smoke import wait_for

MODEL_MS = 20
QUIET_RPS, FLOOD_RPS = 10, 60
UNLIMITED = {"requests_per_min": 1_000_000, "tokens_per_min": 100_000_000}
QUOTA = {"monthly_tokens": 1_000_000_000}

Send = Callable[[int], Awaitable[httpx.Response]]


def percentile(values: list[float], q: float) -> float:
    """Nearest rank: the smallest value that at least `q` of the values do not exceed."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


@dataclass
class Load:
    latencies_ms: list[float] = field(default_factory=list)
    statuses: Counter[int] = field(default_factory=Counter)
    tokens: int = 0
    client_stall_ms: float = 0.0

    def summary(self) -> dict[str, Any]:
        total = sum(self.statuses.values())
        return {
            "requests": total,
            "ok": self.statuses[200],
            "limited": self.statuses[429],
            "other_errors": total - self.statuses[200] - self.statuses[429],
            "p50_ms": round(percentile(self.latencies_ms, 0.50), 1),
            "p95_ms": round(percentile(self.latencies_ms, 0.95), 1),
            "client_stall_ms": round(self.client_stall_ms, 1),
        }


async def open_loop(send: Send, rps: float, seconds: float) -> Load:
    load = Load()
    start = time.perf_counter()

    async def one(i: int) -> None:
        due = start + i / rps
        await asyncio.sleep(max(0.0, due - time.perf_counter()))
        try:
            response = await send(i)
            status = response.status_code
        except httpx.TransportError:
            status = 0
        load.latencies_ms.append((time.perf_counter() - due) * 1000)
        load.statuses[status] += 1
        if status == 200:
            load.tokens += response.json()["usage"]["total_tokens"]

    async def watch_client() -> None:
        """How late this process wakes up. A long stall here means the machine was busy, not us."""
        while True:
            before = time.perf_counter()
            await asyncio.sleep(0.05)
            late = (time.perf_counter() - before - 0.05) * 1000
            load.client_stall_ms = max(load.client_stall_ms, late)

    watcher = asyncio.create_task(watch_client())
    await asyncio.gather(*(one(i) for i in range(int(rps * seconds))))
    watcher.cancel()
    return load


def _client(url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=400)
    return httpx.AsyncClient(base_url=url, headers=headers, timeout=60, limits=limits)


def _question(i: int) -> dict[str, Any]:
    content = f"Question {i}: " + "how many tokens is this? " * (i % 7 + 1)
    return {
        "model": "demo-chat",
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 32,
    }


@dataclass
class Caller:
    """A tenant under load. Keeps the tokens its answers reported, to compare with metering."""

    server: Server
    tenant: dict[str, Any]
    reported: int = 0

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tenant['key']}"}

    async def chat(self, rps: float, seconds: float) -> Load:
        async with _client(self.server.url, self.headers) as api:
            await api.get("/v1/models")  # connect and warm the key cache
            load = await open_loop(
                lambda i: api.post("/v1/chat/completions", json=_question(i)), rps, seconds
            )
        self.reported += load.tokens
        return load

    def accounts(self) -> dict[str, int]:
        def read() -> dict[str, Any]:
            url = f"{self.server.url}/v1/usage"
            return httpx.get(url, headers=self.headers, timeout=30).json()

        usage = wait_for(read, lambda u: u["totals"]["total_tokens"] == self.reported)
        return {
            "reported": self.reported,
            "metered": usage["totals"]["total_tokens"],
            "quota": usage["quota"]["used"],
        }


async def direct(server: Server, rps: float, seconds: float) -> Load:
    """The inference service on its own: what the model costs without the platform around it."""
    async with _client(server.url, {INTERNAL_AUTH: server.admin_token, TENANT: "bench"}) as api:
        await api.get("/internal/models")
        return await open_loop(
            lambda i: api.post(
                "/internal/chat", json=_question(i), headers={USAGE_ID: f"bench-{i}"}
            ),
            rps,
            seconds,
        )


async def burst(caller: Caller, calls: int) -> dict[str, Any]:
    """Everything at once. The bucket starts full and refills a little while the burst runs."""
    per_min = caller.tenant["limits"]["requests_per_min"]
    async with _client(caller.server.url, caller.headers) as api:
        await api.get("/v1/models")
        started = time.perf_counter()
        send = lambda i: api.post("/v1/chat/completions", json=_question(i))  # noqa: E731
        load = await open_loop(send, rps=100_000, seconds=calls / 100_000)
        elapsed = time.perf_counter() - started
    caller.reported += load.tokens
    return {
        **load.summary(),
        "limit_per_min": per_min,
        "seconds": round(elapsed, 2),
        "allowed_at_most": per_min + int(elapsed * per_min / 60),
    }


async def webhooks(server: Server, receiver: Receiver, url: str, jobs: int) -> dict[str, Any]:
    tenant = server.tenant("webhooks", **UNLIMITED, **QUOTA)
    receiver.secret = tenant["webhook_secret"]
    body = {"model": "demo-chat", "documents": ["A short report."], "webhook_url": url}
    async with _client(server.url, {"Authorization": f"Bearer {tenant['key']}"}) as api:
        for _ in range(jobs):
            (await api.post("/v1/jobs", json=body)).raise_for_status()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            listed = (await api.get("/v1/jobs", params={"limit": 100})).json()
            if all(j["webhook"] and j["webhook"]["state"] == "delivered" for j in listed):
                break
            await asyncio.sleep(0.25)
    ended = {j["webhook"]["id"]: j for j in listed if j["webhook"]}
    delays = [
        receiver.accepted_at[message_id] - datetime.fromisoformat(job["finished_at"]).timestamp()
        for message_id, job in ended.items()
        if message_id in receiver.accepted_at
    ]
    return {
        "jobs": jobs,
        "delivered": sum(j["webhook"]["state"] == "delivered" for j in ended.values()),
        "accepted_once": len(receiver.accepted),
        "attempts": receiver.attempts,
        "bad_signatures": receiver.rejected,
        "p95_s": round(percentile(delays, 0.95), 2) if delays else None,
    }


async def _overhead(port: int, seconds: float, peak: float) -> dict[str, Any]:
    with platform_process("inference", port) as model:
        baseline = await direct(model, peak, seconds)
    receiver = Receiver(fail_first=2)
    flaky = {"allow_private_webhooks": True, "webhook_backoff_s": 0.25}
    with (
        serving(receiver.app, port + 1) as receiver_url,
        platform_process(port=port, **flaky) as server,
    ):
        steady = Caller(server, server.tenant("steady", **UNLIMITED, **QUOTA))
        at_peak = await steady.chat(peak, seconds)
        at_double = await steady.chat(2 * peak, seconds)
        bursty = Caller(server, server.tenant("bursty", requests_per_min=120, **QUOTA))
        burst_result = await burst(bursty, 300)
        return {
            "direct": baseline.summary(),
            "gateway": at_peak.summary(),
            "gateway_double": at_double.summary(),
            "overhead_p50_ms": round(at_peak.summary()["p50_ms"] - baseline.summary()["p50_ms"], 1),
            "overhead_p95_ms": round(at_peak.summary()["p95_ms"] - baseline.summary()["p95_ms"], 1),
            "burst": burst_result,
            "accounts": {"steady": steady.accounts(), "bursty": bursty.accounts()},
            "webhooks": await webhooks(server, receiver, f"{receiver_url}/hook", jobs=20),
        }


async def _neighbours(port: int, seconds: float) -> dict[str, Any]:
    """The model takes one call at a time, 50 a second at best. The flood alone asks for 60.

    Kept this small because the client shares the machine: hundreds of open requests would slow the
    client down and be counted as the platform's latency.
    """
    with platform_process(port=port, max_concurrency=1, max_queue=50) as server:
        quiet = Caller(server, server.tenant("quiet", **UNLIMITED, **QUOTA))
        limited = Caller(server, server.tenant("limited", requests_per_min=60, **QUOTA))
        free = Caller(server, server.tenant("free", **UNLIMITED, **QUOTA))
        alone = await quiet.chat(QUIET_RPS, seconds)
        rows: dict[str, Any] = {"alone": {"quiet": alone.summary()}}
        for name, noisy in (("flood_limited", limited), ("flood_unlimited", free)):
            other, flood = await asyncio.gather(
                quiet.chat(QUIET_RPS, seconds), noisy.chat(FLOOD_RPS, seconds)
            )
            rows[name] = {"quiet": other.summary(), "noisy": flood.summary()}
        rows["accounts"] = {
            "quiet": quiet.accounts(),
            "limited": limited.accounts(),
            "free": free.accounts(),
        }
        return rows


def run(out: Path, port: int = 18120, seconds: float = 8.0, peak: float = 20.0) -> dict[str, Any]:
    result = {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "machine": {
            "cpus": os.cpu_count(),
            "ram_mib": os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**20,
            "python": host.python_version(),
        },
        "model_ms": MODEL_MS,
        "seconds_per_load": seconds,
        "expected_peak_rps": peak,
        "overhead": asyncio.run(_overhead(port, seconds, peak)),
        "neighbours": asyncio.run(_neighbours(port, seconds)),
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    return result


def markdown(result: dict[str, Any]) -> str:
    over, near = result["overhead"], result["neighbours"]
    rows = [
        "| Load | Requests | OK | 429 | 503 or lost | p50 ms | p95 ms | Client stall ms |",
        "|---" * 8 + "|",
    ]
    peak = result["expected_peak_rps"]
    loads = [
        (f"Model service directly, {peak:g} rps", over["direct"]),
        (f"Through the gateway, {peak:g} rps", over["gateway"]),
        (f"Through the gateway, {2 * peak:g} rps", over["gateway_double"]),
        (f"Quiet tenant alone, {QUIET_RPS} rps", near["alone"]["quiet"]),
        ("Quiet tenant, limited flood beside it", near["flood_limited"]["quiet"]),
        ("Quiet tenant, unlimited flood beside it", near["flood_unlimited"]["quiet"]),
        (f"The limited flood, {FLOOD_RPS} rps", near["flood_limited"]["noisy"]),
        (f"The unlimited flood, {FLOOD_RPS} rps", near["flood_unlimited"]["noisy"]),
    ]
    for name, s in loads:
        names = ("requests", "ok", "limited", "other_errors", "p50_ms", "p95_ms")
        cells = [s[name] for name in (*names, "client_stall_ms")]
        rows.append(f"| {name} | " + " | ".join(map(str, cells)) + " |")
    b, w = over["burst"], over["webhooks"]
    accounts = [*over["accounts"].values(), *near["accounts"].values()]
    reported, metered, quota = (
        sum(a[k] for a in accounts) for k in ("reported", "metered", "quota")
    )
    return "\n".join(
        [
            *rows,
            "",
            f"overhead: p50 {over['overhead_p50_ms']:+} ms, p95 {over['overhead_p95_ms']:+} ms",
            f"burst: {b['ok']} of {b['requests']} allowed at {b['limit_per_min']}/min, "
            f"at most {b['allowed_at_most']} expected",
            f"tokens: reported {reported}, metered {metered}, quota {quota}",
            f"webhooks: {w['delivered']}/{w['jobs']} delivered in {w['attempts']} attempts, "
            f"p95 {w['p95_s']} s after the job",
        ]
    )
