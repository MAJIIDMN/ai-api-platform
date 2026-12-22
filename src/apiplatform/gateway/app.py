"""The public HTTP API. Every route checks a key, its scope and the tenant's limits first."""

# No `from __future__ import annotations` here: FastAPI could not resolve the local `edge` in them.
import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, Path, Query, Request, Response
from fastapi.security import HTTPBearer
from gatewaykit.core.schemas import estimate_tokens

from apiplatform.clients import IdentityClient, InferenceClient, JobsClient, MeteringClient
from apiplatform.contracts import (
    ApiKey,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    CreatedKey,
    CreatedTenant,
    EmbeddingRequest,
    EmbeddingResponse,
    ErrorResponse,
    Job,
    JobSummary,
    ModelList,
    NewJob,
    NewKey,
    NewTenant,
    NewUser,
    Principal,
    QuotaStatus,
    RotateKey,
    Scope,
    SubmitJob,
    Tenant,
    TenantUpdate,
    TenantUsage,
    User,
    WebhookSecret,
)
from apiplatform.core.errors import ApiError, not_found, unauthorized
from apiplatform.core.http import Lifecycle, bearer, create_service, require_token
from apiplatform.core.telemetry import Telemetry
from apiplatform.gateway.auth import Authenticator
from apiplatform.jobs.egress import check_url
from apiplatform.jobs.summarize import summary_request
from apiplatform.limits import LimitStore

# Ids go into internal URLs, so nothing but the shape we issue is let through.
KeyId = Annotated[str, Path(pattern=r"^key_[0-9a-f]{32}$")]
JobId = Annotated[str, Path(pattern=r"^job_[0-9a-f]{32}$")]
TenantId = Annotated[str, Path(pattern=r"^ten_[0-9a-f]{32}$")]


JOB_RESERVATION_S = 7 * 86_400.0

# Only for the OpenAPI document; `Authenticator` and `require_token` do the checking.
_API_KEY = HTTPBearer(scheme_name="ApiKey", description="A tenant's API key.", auto_error=False)
_ADMIN = HTTPBearer(scheme_name="AdminToken", description="The operator.", auto_error=False)
_LIMIT_HEADERS = {
    "Retry-After": {
        "description": "Seconds until the call can succeed.",
        "schema": {"type": "integer"},
    }
} | {
    f"X-RateLimit-{part}-{what}": {"schema": {"type": "integer"}}
    for what in ("Requests", "Tokens", "Quota")
    for part in ("Limit", "Remaining", "Reset")
}
_ERRORS = {"4XX": {"model": ErrorResponse, "description": "The request was refused."}}
_LIMITED = {
    429: {
        "model": ErrorResponse,
        "description": "A rate limit or the monthly quota is reached.",
        "headers": _LIMIT_HEADERS,
    }
}


def _router(tag: str, prefix: str = "/v1", scheme: HTTPBearer = _API_KEY, **kwargs) -> APIRouter:
    dependencies = [Depends(scheme), *kwargs.pop("dependencies", [])]
    return APIRouter(
        prefix=prefix, tags=[tag], responses=_ERRORS, dependencies=dependencies, **kwargs
    )


@dataclass
class Grant:
    """Permission for one call: its usage id, and what it turned out to use."""

    usage_id: str
    headers: dict[str, str]
    used_tokens: int = 0


@dataclass
class Edge:
    """What the routes need: who is calling, and whether they may go on."""

    auth: Authenticator
    limits: LimitStore
    telemetry: Telemetry

    def needs(self, scope: Scope | None = None) -> Callable:
        async def principal(request: Request) -> Principal:
            caller = await self.auth.principal(bearer(request))
            request.state.tenant = caller.tenant_id
            if scope is not None:
                require_scopes(caller, [scope])
            return caller

        return principal

    @asynccontextmanager
    async def admitted(self, caller: Principal, tokens: int) -> AsyncIterator[Grant]:
        """Reserve `tokens` for the block, then settle for what it reports. A failure is free."""
        usage_id = f"use_{uuid.uuid4().hex}"
        grant = Grant(usage_id, await self.admit(usage_id, caller, tokens))
        try:
            yield grant
        finally:
            await asyncio.to_thread(self.limits.settle, usage_id, grant.used_tokens)

    async def admit(self, reservation: str, caller: Principal, tokens: int, **kwargs) -> dict:
        try:
            return await asyncio.to_thread(
                self.limits.admit, reservation, caller.tenant_id, caller.limits, tokens, **kwargs
            )
        except ApiError as e:
            if e.status == 429:
                self.telemetry.limited.labels(caller.tenant_id, e.code).inc()
            raise


def require_scopes(caller: Principal, scopes: list[Scope]) -> None:
    missing = sorted(set(scopes) - set(caller.scopes))
    if missing:
        raise ApiError(
            403,
            f"This API key lacks the scope {', '.join(missing)}.",
            type="permission_error",
            code="missing_scope",
        )


def most_tokens(messages: list[ChatMessage], max_tokens: int) -> int:
    """Upper bound of a call's usage, as far as the prompt estimate matches the model's tokenizer."""
    return estimate_tokens("\n".join(m.content for m in messages)) + max_tokens


@dataclass
class Services:
    identity: IdentityClient
    inference: InferenceClient
    jobs: JobsClient
    metering: MeteringClient


def _model_routes(edge: Edge, services: Services) -> APIRouter:
    api = _router("models")

    @api.post("/chat/completions", responses=_LIMITED)
    async def create_chat_completion(
        body: ChatRequest,
        response: Response,
        caller: Annotated[Principal, Depends(edge.needs(Scope.CHAT))],
    ) -> ChatResponse:
        async with edge.admitted(caller, most_tokens(body.messages, body.max_tokens)) as grant:
            answer = await services.inference.chat(
                body, tenant_id=caller.tenant_id, usage_id=grant.usage_id
            )
            grant.used_tokens = answer.usage.total_tokens
        response.headers.update(grant.headers)
        return answer

    @api.post("/embeddings", responses=_LIMITED)
    async def create_embeddings(
        body: EmbeddingRequest,
        response: Response,
        caller: Annotated[Principal, Depends(edge.needs(Scope.EMBEDDINGS))],
    ) -> EmbeddingResponse:
        tokens = sum(estimate_tokens(text) for text in body.texts())
        async with edge.admitted(caller, tokens) as grant:
            answer = await services.inference.embed(
                body, tenant_id=caller.tenant_id, usage_id=grant.usage_id
            )
            grant.used_tokens = answer.usage.total_tokens
        response.headers.update(grant.headers)
        return answer

    @api.get("/models")
    async def list_models(_: Annotated[Principal, Depends(edge.needs())]) -> ModelList:
        return await services.inference.models()

    return api


def _job_routes(edge: Edge, services: Services, allow_private_webhooks: bool) -> APIRouter:
    api = _router("jobs")
    Caller = Annotated[Principal, Depends(edge.needs(Scope.JOBS))]

    @api.post(
        "/jobs", status_code=202, responses={200: {"description": "Repeated call"}, **_LIMITED}
    )
    async def create_job(
        body: NewJob,
        response: Response,
        caller: Caller,
        idempotency_key: Annotated[
            str | None,
            Header(
                min_length=1,
                max_length=200,
                description="Repeat it to get the first job back (200). Limits apply all the same.",
            ),
        ] = None,
    ) -> Job:
        """Queue one summary per document. The whole job counts as one request."""
        if body.webhook_url is not None:
            check_url(body.webhook_url, allow_private=allow_private_webhooks)
        tokens = sum(
            most_tokens(
                summary_request(body.model, text, body.max_tokens).messages, body.max_tokens
            )
            for text in body.documents
        )
        job_id = f"job_{uuid.uuid4().hex}"
        headers = await edge.admit(job_id, caller, tokens, burst=False, ttl_s=JOB_RESERVATION_S)
        held = True
        try:
            job = await services.jobs.submit(
                SubmitJob(
                    **body.model_dump(),
                    id=job_id,
                    tenant_id=caller.tenant_id,
                    idempotency_key=idempotency_key,
                )
            )
            held = job.id == job_id
        except ApiError as e:
            # Without an answer the job may still exist, so its reservation has to stay.
            held = e.status == 504
            raise
        finally:
            if not held:
                await asyncio.to_thread(edge.limits.settle, job_id, 0)
        response.status_code = 202 if held else 200
        response.headers.update(headers)
        return job

    @api.get("/jobs")
    async def list_jobs(
        caller: Caller, limit: Annotated[int, Query(ge=1, le=100)] = 20
    ) -> list[JobSummary]:
        """The newest jobs first, without their documents' results."""
        return await services.jobs.recent(caller.tenant_id, limit)

    @api.get("/jobs/{job_id}")
    async def get_job(job_id: JobId, caller: Caller) -> Job:
        return await services.jobs.get(caller.tenant_id, job_id)

    return api


def _usage_routes(edge: Edge, services: Services, clock: Callable[[], float]) -> APIRouter:
    api = _router("usage")

    @api.get("/usage")
    async def get_usage(
        caller: Annotated[Principal, Depends(edge.needs(Scope.USAGE_READ))],
        start: Annotated[
            datetime | None, Query(description="With time zone. Default: start of this month.")
        ] = None,
        end: Annotated[
            datetime | None, Query(description="Exclusive. Default: up to the current hour.")
        ] = None,
    ) -> TenantUsage:
        """Metered usage per hour. It trails live traffic by about a second; the quota does not."""
        now = datetime.fromtimestamp(clock(), UTC)
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        report = await services.metering.report(
            caller.tenant_id, start or month, end or now + timedelta(hours=1)
        )
        quota = await asyncio.to_thread(edge.limits.quota, caller.tenant_id)
        return TenantUsage(
            **report.model_dump(),
            quota=QuotaStatus(
                limit=caller.limits.monthly_tokens,
                used=quota.used,
                reserved=quota.reserved,
                resets_at=quota.resets_at,
            ),
        )

    return api


def _key_routes(edge: Edge, services: Services) -> APIRouter:
    api = _router("keys")
    Caller = Annotated[Principal, Depends(edge.needs(Scope.KEYS_WRITE))]

    async def own_key(caller: Principal, key_id: str) -> ApiKey:
        for key in await services.identity.list_keys(caller.tenant_id):
            if key.id == key_id:
                return key
        raise not_found("API key")

    @api.get("/keys")
    async def list_keys(caller: Caller) -> list[ApiKey]:
        return await services.identity.list_keys(caller.tenant_id)

    @api.post("/keys", status_code=201)
    async def create_key(body: NewKey, caller: Caller) -> CreatedKey:
        """The new key can have only scopes that the calling key has."""
        require_scopes(caller, body.scopes)
        return await services.identity.create_key(caller.tenant_id, body)

    @api.post("/keys/{key_id}/rotate", status_code=201)
    async def rotate_key(key_id: KeyId, body: RotateKey, caller: Caller) -> CreatedKey:
        require_scopes(caller, (await own_key(caller, key_id)).scopes)
        new = await services.identity.rotate_key(caller.tenant_id, key_id, body)
        edge.auth.forget(key_id)
        return new

    @api.delete("/keys/{key_id}")
    async def revoke_key(key_id: KeyId, caller: Caller) -> ApiKey:
        """This gateway forgets the key at once, others within the key cache's lifetime."""
        revoked = await services.identity.revoke_key(caller.tenant_id, key_id)
        edge.auth.forget(key_id)
        return revoked

    @api.post("/webhook-secret/rotate")
    async def rotate_webhook_secret(caller: Caller) -> WebhookSecret:
        """Replaces the signing secret at once. The new one is shown only here."""
        return await services.identity.rotate_webhook_secret(caller.tenant_id)

    return api


def _admin_routes(identity: IdentityClient, auth: Callable) -> APIRouter:
    api = _router("admin", "/admin", _ADMIN, dependencies=[Depends(auth)])

    @api.post("/tenants", status_code=201)
    async def create_tenant(body: NewTenant) -> CreatedTenant:
        return await identity.create_tenant(body)

    @api.get("/tenants/{tenant_id}")
    async def get_tenant(tenant_id: TenantId) -> Tenant:
        return await identity.tenant(tenant_id)

    @api.patch("/tenants/{tenant_id}")
    async def update_tenant(tenant_id: TenantId, body: TenantUpdate) -> Tenant:
        return await identity.update_tenant(tenant_id, body)

    @api.post("/tenants/{tenant_id}/users", status_code=201)
    async def create_user(tenant_id: TenantId, body: NewUser) -> User:
        return await identity.create_user(tenant_id, body)

    @api.get("/tenants/{tenant_id}/users")
    async def list_users(tenant_id: TenantId) -> list[User]:
        return await identity.list_users(tenant_id)

    @api.post("/tenants/{tenant_id}/keys", status_code=201)
    async def create_tenant_key(tenant_id: TenantId, body: NewKey) -> CreatedKey:
        return await identity.create_key(tenant_id, body)

    return api


def create_app(
    services: Services,
    limits: LimitStore,
    *,
    admin_token: str,
    telemetry: Telemetry,
    lifecycle: Lifecycle,
    max_body_bytes: int,
    key_cache_ttl_s: float,
    allow_private_webhooks: bool,
    clock: Callable[[], float],
) -> FastAPI:
    edge = Edge(
        Authenticator(services.identity, ttl_s=key_cache_ttl_s, clock=clock), limits, telemetry
    )
    admin = require_token(
        admin_token, bearer, lambda: unauthorized("Send the admin token as a bearer token.")
    )
    app = create_service(
        "gateway",
        telemetry=telemetry,
        lifecycle=lifecycle,
        max_body_bytes=max_body_bytes,
        metrics_auth=admin,
        trust_ids=False,
        summary="Chat, embeddings and batch jobs for many tenants, with limits and metering.",
    )
    app.include_router(_model_routes(edge, services))
    app.include_router(_job_routes(edge, services, allow_private_webhooks))
    app.include_router(_usage_routes(edge, services, clock))
    app.include_router(_key_routes(edge, services))
    app.include_router(_admin_routes(services.identity, admin))
    return app
