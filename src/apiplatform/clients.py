"""Typed clients for the internal APIs. The transport decides between TCP and in-process calls."""

from __future__ import annotations

from datetime import datetime
from typing import Any, TypeVar

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, TypeAdapter

from apiplatform.contracts import (
    ApiKey,
    ChatRequest,
    ChatResponse,
    CreatedKey,
    CreatedTenant,
    EmbeddingRequest,
    EmbeddingResponse,
    IngestResult,
    Job,
    JobSummary,
    ModelList,
    NewKey,
    NewTenant,
    NewUser,
    Principal,
    RotateKey,
    SubmitJob,
    Tenant,
    TenantUpdate,
    UsageBatch,
    UsageReport,
    User,
    VerifyKey,
    WebhookSecret,
)
from apiplatform.core.errors import ApiError, unavailable
from apiplatform.core.http import (
    INTERNAL_AUTH,
    NOT_INTERNAL,
    REQUEST_ID,
    TENANT,
    USAGE_ID,
    current_request_id,
)

T = TypeVar("T")

_PASSED_ON = ("retry-after", "www-authenticate")


def connect(
    target: str | FastAPI, *, internal_token: str, timeout_s: float = 30.0
) -> httpx.AsyncClient:
    """`target` is a base URL, or an app to call in this process."""
    options: dict[str, Any] = {"base_url": target}
    if isinstance(target, FastAPI):
        transport = httpx.ASGITransport(target, raise_app_exceptions=False)
        options = {"base_url": "http://internal", "transport": transport}
    return httpx.AsyncClient(headers={INTERNAL_AUTH: internal_token}, timeout=timeout_s, **options)


class _Client:
    service = "service"

    def __init__(self, http: httpx.AsyncClient):
        self._http = http

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        returns: type[T],
        body: BaseModel | None = None,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> T:
        headers = {"content-type": "application/json", **(headers or {})}
        if request_id := current_request_id.get():
            headers[REQUEST_ID] = request_id
        content = body.model_dump_json() if body is not None else None
        try:
            response = await self._http.request(
                method, path, content=content, headers=headers, params=params
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise unavailable(f"The {self.service} service cannot be reached.") from e
        except httpx.TransportError as e:
            # The request was sent, so the work may have been done all the same.
            raise ApiError(
                504,
                f"The {self.service} service did not answer in time.",
                type="service_unavailable",
                code="upstream_timeout",
            ) from e
        if response.is_success:
            return TypeAdapter(returns).validate_json(response.content)
        raise self._error(response)

    def _error(self, response: httpx.Response) -> ApiError:
        try:
            error = response.json()["error"]
            message, kind, code = error["message"], error["type"], error["code"]
        except (ValueError, KeyError, TypeError):
            message, kind, code = f"The {self.service} service failed.", "server_error", None
        if code == NOT_INTERNAL:
            # The caller's key is fine; the platform is misconfigured.
            return unavailable(f"The {self.service} service refused the call.")
        headers = {k: response.headers[k] for k in _PASSED_ON if k in response.headers}
        return ApiError(response.status_code, message, type=kind, code=code, headers=headers)


class IdentityClient(_Client):
    service = "identity"

    async def verify_key(self, key: str) -> Principal:
        return await self._call("POST", "/internal/keys/verify", Principal, VerifyKey(key=key))

    async def create_tenant(self, new: NewTenant) -> CreatedTenant:
        return await self._call("POST", "/internal/tenants", CreatedTenant, new)

    async def tenant(self, tenant_id: str) -> Tenant:
        return await self._call("GET", f"/internal/tenants/{tenant_id}", Tenant)

    async def update_tenant(self, tenant_id: str, change: TenantUpdate) -> Tenant:
        return await self._call("PATCH", f"/internal/tenants/{tenant_id}", Tenant, change)

    async def webhook_secret(self, tenant_id: str) -> WebhookSecret:
        path = f"/internal/tenants/{tenant_id}/webhook-secret"
        return await self._call("GET", path, WebhookSecret)

    async def rotate_webhook_secret(self, tenant_id: str) -> WebhookSecret:
        path = f"/internal/tenants/{tenant_id}/webhook-secret/rotate"
        return await self._call("POST", path, WebhookSecret)

    async def create_user(self, tenant_id: str, new: NewUser) -> User:
        return await self._call("POST", f"/internal/tenants/{tenant_id}/users", User, new)

    async def list_users(self, tenant_id: str) -> list[User]:
        return await self._call("GET", f"/internal/tenants/{tenant_id}/users", list[User])

    async def create_key(self, tenant_id: str, new: NewKey) -> CreatedKey:
        return await self._call("POST", f"/internal/tenants/{tenant_id}/keys", CreatedKey, new)

    async def list_keys(self, tenant_id: str) -> list[ApiKey]:
        return await self._call("GET", f"/internal/tenants/{tenant_id}/keys", list[ApiKey])

    async def rotate_key(self, tenant_id: str, key_id: str, body: RotateKey) -> CreatedKey:
        path = f"/internal/tenants/{tenant_id}/keys/{key_id}/rotate"
        return await self._call("POST", path, CreatedKey, body)

    async def revoke_key(self, tenant_id: str, key_id: str) -> ApiKey:
        path = f"/internal/tenants/{tenant_id}/keys/{key_id}"
        return await self._call("DELETE", path, ApiKey)


class InferenceClient(_Client):
    """`usage_id` names the usage event: repeat it when retrying work that must be billed once."""

    service = "inference"

    async def chat(self, request: ChatRequest, *, tenant_id: str, usage_id: str) -> ChatResponse:
        headers = {TENANT: tenant_id, USAGE_ID: usage_id}
        return await self._call("POST", "/internal/chat", ChatResponse, request, headers=headers)

    async def embed(
        self, request: EmbeddingRequest, *, tenant_id: str, usage_id: str
    ) -> EmbeddingResponse:
        headers = {TENANT: tenant_id, USAGE_ID: usage_id}
        return await self._call(
            "POST", "/internal/embeddings", EmbeddingResponse, request, headers=headers
        )

    async def models(self) -> ModelList:
        return await self._call("GET", "/internal/models", ModelList)


class MeteringClient(_Client):
    service = "metering"

    async def ingest(self, batch: UsageBatch) -> IngestResult:
        return await self._call("POST", "/internal/events", IngestResult, batch)

    async def report(self, tenant_id: str, start: datetime, end: datetime) -> UsageReport:
        params = {"start": start.isoformat(), "end": end.isoformat()}
        return await self._call("GET", f"/internal/usage/{tenant_id}", UsageReport, params=params)


class JobsClient(_Client):
    service = "jobs"

    async def submit(self, job: SubmitJob) -> Job:
        return await self._call("POST", "/internal/jobs", Job, job)

    async def recent(self, tenant_id: str, limit: int) -> list[JobSummary]:
        headers, params = {TENANT: tenant_id}, {"limit": limit}
        return await self._call(
            "GET", "/internal/jobs", list[JobSummary], headers=headers, params=params
        )

    async def get(self, tenant_id: str, job_id: str) -> Job:
        return await self._call("GET", f"/internal/jobs/{job_id}", Job, headers={TENANT: tenant_id})
