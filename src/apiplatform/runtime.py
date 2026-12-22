"""Builds the services from settings: one at a time, or all of them in one process."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from fastapi import FastAPI
from gatewaykit.config import load_config

from apiplatform.clients import (
    IdentityClient,
    InferenceClient,
    JobsClient,
    MeteringClient,
    connect,
)
from apiplatform.core.background import Loop
from apiplatform.core.http import Lifecycle
from apiplatform.core.telemetry import Telemetry
from apiplatform.gateway import app as gateway
from apiplatform.identity import app as identity
from apiplatform.identity.store import IdentityStore
from apiplatform.inference import app as inference
from apiplatform.inference.outbox import Outbox
from apiplatform.inference.relay import UsageRelay
from apiplatform.inference.service import ModelService
from apiplatform.jobs import app as jobs
from apiplatform.jobs.store import JobStore
from apiplatform.jobs.webhooks import WebhookSender
from apiplatform.jobs.worker import JobWorker
from apiplatform.limits import LimitStore
from apiplatform.metering import app as metering
from apiplatform.metering.store import MeteringStore
from apiplatform.settings import Settings

SERVICES = ("gateway", "identity", "inference", "jobs", "metering")
Clock = Callable[[], float]


class ConfigError(ValueError):
    """The settings do not allow the service to start."""


def _token(settings: Settings, name: str) -> str:
    value = getattr(settings, name)
    if value is None:
        raise ConfigError(f"set APIPLATFORM_{name.upper()} to a random string of 16+ characters")
    return value.get_secret_value()


@dataclass
class _Builder:
    settings: Settings
    telemetry: Telemetry
    clock: Clock
    internal_token: str
    webhook_transport: httpx.AsyncBaseTransport | None = None

    def _store(self, cls, name: str, **kwargs):
        synchronous = self.settings.sqlite_synchronous
        return cls(self.settings.db_url(name), synchronous=synchronous, **kwargs)

    def _common(self) -> dict:
        return {
            "internal_token": self.internal_token,
            "telemetry": self.telemetry,
            # Internal bodies wrap public ones and batches of events, so they may be larger.
            "max_body_bytes": 2 * self.settings.max_body_bytes,
        }

    def connect(self, target: str | FastAPI, timeout_s: float = 30.0):
        return connect(target, internal_token=self.internal_token, timeout_s=timeout_s)

    def identity(self) -> FastAPI:
        store = self._store(IdentityStore, "identity", clock=self.clock)
        return identity.create_app(store, **self._common())

    def metering(self) -> FastAPI:
        return metering.create_app(self._store(MeteringStore, "metering"), **self._common())

    def inference(self, metering_at: str | FastAPI) -> FastAPI:
        s = self.settings
        outbox = self._store(Outbox, "inference", clock=self.clock)
        models = ModelService(
            load_config(s.models_config),
            outbox,
            embedding_model=s.embedding_model,
            embedding_dim=s.embedding_dim,
            max_concurrency=s.max_concurrency,
            max_queue=s.max_queue,
            clock=self.clock,
        )
        sink = MeteringClient(self.connect(metering_at))
        relay = Loop("usage-relay", UsageRelay(outbox, sink, self.telemetry).step)
        closers = [sink.aclose, outbox.close]
        return inference.create_app(models, [relay], closers=closers, **self._common())

    def jobs(self, identity_at: str | FastAPI, inference_at: str | FastAPI) -> FastAPI:
        s = self.settings
        store = self._store(
            JobStore,
            "jobs",
            clock=self.clock,
            max_attempts=s.job_max_attempts,
            backoff_s=s.job_backoff_s,
            lease_s=s.job_lease_s,
            webhook_max_attempts=s.webhook_max_attempts,
            webhook_backoff_s=s.webhook_backoff_s,
        )
        limits = self._store(LimitStore, "limits", clock=self.clock)
        model = InferenceClient(self.connect(inference_at, timeout_s=60.0))
        worker = JobWorker(store, model, limits, self.telemetry, concurrency=s.job_concurrency)
        secrets_from = IdentityClient(self.connect(identity_at))
        sender = WebhookSender(
            store,
            secrets_from,
            self.telemetry,
            timeout_s=s.webhook_timeout_s,
            allow_private=s.allow_private_webhooks,
            clock=self.clock,
            transport=self.webhook_transport,
        )
        loops = [Loop("job-worker", worker.step), Loop("webhook-sender", sender.step)]
        closers = [model.aclose, secrets_from.aclose, sender.aclose, limits.close]
        return jobs.create_app(store, loops, closers=closers, **self._common())

    def gateway(
        self,
        identity_at: str | FastAPI,
        inference_at: str | FastAPI,
        jobs_at: str | FastAPI,
        metering_at: str | FastAPI,
        also: list[Lifecycle] | None = None,
    ) -> FastAPI:
        s = self.settings
        limits = self._store(LimitStore, "limits", clock=self.clock)
        services = gateway.Services(
            identity=IdentityClient(self.connect(identity_at)),
            inference=InferenceClient(self.connect(inference_at, timeout_s=60.0)),
            jobs=JobsClient(self.connect(jobs_at)),
            metering=MeteringClient(self.connect(metering_at)),
        )
        lifecycle = Lifecycle(
            closers=[
                services.identity.aclose,
                services.inference.aclose,
                services.jobs.aclose,
                services.metering.aclose,
                limits.close,
            ]
        )
        for other in also or []:
            lifecycle.loops += other.loops
            lifecycle.closers += other.closers
        return gateway.create_app(
            services,
            limits,
            admin_token=_token(s, "admin_token"),
            telemetry=self.telemetry,
            lifecycle=lifecycle,
            max_body_bytes=s.max_body_bytes,
            key_cache_ttl_s=s.key_cache_ttl_s,
            allow_private_webhooks=s.allow_private_webhooks,
            clock=self.clock,
        )


def build_service(name: str, settings: Settings) -> FastAPI:
    """One service that reaches the others at the URLs in `settings`."""
    builder = _Builder(settings, Telemetry(), time.time, _token(settings, "internal_token"))
    match name:
        case "identity":
            return builder.identity()
        case "metering":
            return builder.metering()
        case "inference":
            return builder.inference(settings.metering_url)
        case "jobs":
            return builder.jobs(settings.identity_url, settings.inference_url)
        case "gateway":
            return builder.gateway(
                settings.identity_url,
                settings.inference_url,
                settings.jobs_url,
                settings.metering_url,
            )
    raise ConfigError(f"unknown service {name!r}; choose from {', '.join(SERVICES)}")


@dataclass
class Platform:
    app: FastAPI
    lifecycle: Lifecycle
    telemetry: Telemetry
    identity: IdentityClient
    apps: dict[str, FastAPI]

    @property
    def loops(self) -> list[Loop]:
        return self.lifecycle.loops

    async def close(self) -> None:
        await self.identity.aclose()
        await self.lifecycle.close()


def build_platform(
    settings: Settings,
    *,
    clock: Clock = time.time,
    webhook_transport: httpx.AsyncBaseTransport | None = None,
) -> Platform:
    """Every service in one process. Only the gateway is reachable; the rest is called in memory."""
    builder = _Builder(settings, Telemetry(), clock, secrets.token_urlsafe(32), webhook_transport)
    identity_app = builder.identity()
    metering_app = builder.metering()
    inference_app = builder.inference(metering_app)
    jobs_app = builder.jobs(identity_app, inference_app)
    inner = [app.state.lifecycle for app in (jobs_app, inference_app, identity_app, metering_app)]
    app = builder.gateway(identity_app, inference_app, jobs_app, metering_app, also=inner)
    apps = {
        "gateway": app,
        "identity": identity_app,
        "inference": inference_app,
        "jobs": jobs_app,
        "metering": metering_app,
    }
    return Platform(
        app,
        app.state.lifecycle,
        builder.telemetry,
        IdentityClient(builder.connect(identity_app)),
        apps,
    )
