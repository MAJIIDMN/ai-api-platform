"""Internal HTTP API of the identity service."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, FastAPI

from apiplatform.contracts import (
    ApiKey,
    CreatedKey,
    CreatedTenant,
    NewKey,
    NewTenant,
    NewUser,
    Principal,
    RotateKey,
    Tenant,
    TenantUpdate,
    User,
    VerifyKey,
    WebhookSecret,
)
from apiplatform.core.background import Bulkhead
from apiplatform.core.http import Lifecycle, create_service, require_internal
from apiplatform.core.telemetry import Telemetry
from apiplatform.identity.store import IdentityStore


def create_app(
    store: IdentityStore, *, internal_token: str, telemetry: Telemetry, max_body_bytes: int
) -> FastAPI:
    auth = require_internal(internal_token)
    app = create_service(
        "identity",
        telemetry=telemetry,
        lifecycle=Lifecycle(closers=[store.close]),
        max_body_bytes=max_body_bytes,
        metrics_auth=auth,
    )
    api = APIRouter(prefix="/internal", dependencies=[Depends(auth)])
    # A hash takes 16 MiB and tens of milliseconds, so only a few run at once.
    hashing = Bulkhead(2, 100, "Key verification")

    @api.post("/keys/verify")
    async def verify_key(body: VerifyKey) -> Principal:
        async with hashing:
            return await asyncio.to_thread(store.verify, body.key)

    @api.post("/tenants", status_code=201)
    def create_tenant(body: NewTenant) -> CreatedTenant:
        return store.create_tenant(body)

    @api.get("/tenants/{tenant_id}")
    def get_tenant(tenant_id: str) -> Tenant:
        return store.tenant(tenant_id)

    @api.patch("/tenants/{tenant_id}")
    def update_tenant(tenant_id: str, body: TenantUpdate) -> Tenant:
        return store.update_tenant(tenant_id, body)

    @api.get("/tenants/{tenant_id}/webhook-secret")
    def webhook_secret(tenant_id: str) -> WebhookSecret:
        return store.webhook_secret(tenant_id)

    @api.post("/tenants/{tenant_id}/webhook-secret/rotate")
    def rotate_webhook_secret(tenant_id: str) -> WebhookSecret:
        return store.rotate_webhook_secret(tenant_id)

    @api.post("/tenants/{tenant_id}/users", status_code=201)
    def create_user(tenant_id: str, body: NewUser) -> User:
        return store.create_user(tenant_id, body)

    @api.get("/tenants/{tenant_id}/users")
    def list_users(tenant_id: str) -> list[User]:
        return store.list_users(tenant_id)

    @api.post("/tenants/{tenant_id}/keys", status_code=201)
    def create_key(tenant_id: str, body: NewKey) -> CreatedKey:
        return store.create_key(tenant_id, body)

    @api.get("/tenants/{tenant_id}/keys")
    def list_keys(tenant_id: str) -> list[ApiKey]:
        return store.list_keys(tenant_id)

    @api.post("/tenants/{tenant_id}/keys/{key_id}/rotate", status_code=201)
    def rotate_key(tenant_id: str, key_id: str, body: RotateKey) -> CreatedKey:
        return store.rotate_key(tenant_id, key_id, body.grace_s)

    @api.delete("/tenants/{tenant_id}/keys/{key_id}")
    def revoke_key(tenant_id: str, key_id: str) -> ApiKey:
        return store.revoke_key(tenant_id, key_id)

    app.include_router(api)
    return app
