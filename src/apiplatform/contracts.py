"""Messages exchanged between services and with API clients. `proto/` mirrors the internal ones."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Scope(StrEnum):
    CHAT = "chat"
    EMBEDDINGS = "embeddings"
    JOBS = "jobs"
    USAGE_READ = "usage:read"
    KEYS_WRITE = "keys:write"


Scopes = Annotated[list[Scope], Field(min_length=1)]
Name = Annotated[str, Field(min_length=1, max_length=100)]


class Limits(Contract):
    requests_per_min: int = Field(60, ge=1)
    tokens_per_min: int = Field(20_000, ge=1)
    monthly_tokens: int = Field(1_000_000, ge=0, description="Quota per calendar month, UTC.")


class NewTenant(Contract):
    name: Name
    limits: Limits = Limits()


class TenantUpdate(Contract):
    limits: Limits | None = None
    status: Literal["active", "suspended"] | None = None


class Tenant(Contract):
    id: str
    name: str
    status: Literal["active", "suspended"]
    limits: Limits
    created_at: datetime


class WebhookSecret(Contract):
    webhook_secret: str


class CreatedTenant(Tenant, WebhookSecret):
    """The webhook secret is shown here and when it is rotated, nowhere else."""


class NewUser(Contract):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$", max_length=254)
    role: Literal["owner", "member"] = "member"


class User(NewUser):
    id: str
    tenant_id: str
    created_at: datetime


class NewKey(Contract):
    name: Name
    scopes: Scopes = Field(default_factory=lambda: list(Scope))
    user_id: str | None = Field(None, description="The user this key was made for.")


class ApiKey(Contract):
    id: str
    name: str
    prefix: str = Field(description="The part of the key that is safe to show and log.")
    scopes: Scopes
    user_id: str | None
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None


class CreatedKey(ApiKey):
    key: str = Field(description="The full key. It is stored as a hash and never shown again.")


class RotateKey(Contract):
    grace_s: int = Field(
        0, ge=0, le=7 * 86_400, description="How long the old key keeps working, in seconds."
    )


class VerifyKey(Contract):
    key: str = Field(max_length=200)


class Principal(Contract):
    """Who is calling, what they may do and how much."""

    tenant_id: str
    key_id: str
    scopes: Scopes
    limits: Limits
