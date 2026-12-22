"""Messages exchanged between services and with API clients. `proto/` mirrors the internal ones."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Contract(BaseModel):
    # hide_input_in_errors: a logged validation error must not print prompts or answers.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ErrorDetail(BaseModel):
    message: str
    type: str
    param: str | None
    code: str | None = Field(description="Stable name of the error, for programs.")


class ErrorResponse(BaseModel):
    error: ErrorDetail


class Scope(StrEnum):
    CHAT = "chat"
    EMBEDDINGS = "embeddings"
    JOBS = "jobs"
    USAGE_READ = "usage:read"
    KEYS_WRITE = "keys:write"


Scopes = Annotated[list[Scope], Field(min_length=1)]
Name = Annotated[str, Field(min_length=1, max_length=100)]


class Limits(Contract):
    requests_per_min: int = Field(60, ge=1, le=10**9)
    tokens_per_min: int = Field(20_000, ge=1, le=10**9)
    monthly_tokens: int = Field(
        1_000_000, ge=0, le=10**15, description="Quota per calendar month, UTC."
    )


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


Prompt = Annotated[str, Field(max_length=200_000)]


class ChatMessage(Contract):
    role: Literal["system", "user", "assistant"]
    content: Prompt


class ChatRequest(Contract):
    """The part of the OpenAI chat format whose cost can be bounded before the call.

    Unknown fields are refused: `n` or `max_completion_tokens` would spend more than was reserved.
    """

    model: str = Field(max_length=200)
    messages: list[ChatMessage] = Field(min_length=1, max_length=200)
    max_tokens: int = Field(512, ge=1, le=8_192)
    temperature: float | None = Field(None, ge=0, le=2)
    stream: Literal[False] = Field(False, description="Streaming is not supported yet.")


class TokenUsage(Contract):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatChoice(Contract):
    index: int = 0
    message: ChatMessage
    finish_reason: str | None


class ChatResponse(Contract):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[ChatChoice]
    usage: TokenUsage


class EmbeddingRequest(Contract):
    model: str = Field(max_length=200)
    input: Prompt | Annotated[list[Prompt], Field(min_length=1, max_length=256)]

    def texts(self) -> list[str]:
        return [self.input] if isinstance(self.input, str) else self.input


class Embedding(Contract):
    object: Literal["embedding"] = "embedding"
    index: int
    embedding: list[float]


class EmbeddingUsage(Contract):
    prompt_tokens: int
    total_tokens: int


class EmbeddingResponse(Contract):
    object: Literal["list"] = "list"
    model: str
    data: list[Embedding]
    usage: EmbeddingUsage


class Model(Contract):
    id: str
    object: Literal["model"] = "model"
    owned_by: str = "ai-api-platform"


class ModelList(Contract):
    object: Literal["list"] = "list"
    data: list[Model]


class UsageEvent(Contract):
    """One successful model call. `event_id` makes delivery safe to repeat."""

    event_id: str
    tenant_id: str
    kind: Literal["chat", "embeddings"]
    model: str
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    occurred_at: datetime


class UsageBatch(Contract):
    events: list[UsageEvent] = Field(max_length=1_000)


class IngestResult(Contract):
    accepted: int
    duplicates: int


class UsageTotals(Contract):
    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class UsageHour(UsageTotals):
    hour: datetime = Field(description="Start of the hour, UTC.")
    kind: Literal["chat", "embeddings"]
    model: str


class UsageReport(Contract):
    tenant_id: str
    start: datetime
    end: datetime
    totals: UsageTotals
    hours: list[UsageHour]


class QuotaStatus(Contract):
    limit: int
    used: int = Field(description="Tokens settled this month.")
    reserved: int = Field(description="Tokens held by calls and jobs in flight.")
    resets_at: datetime


class TenantUsage(UsageReport):
    quota: QuotaStatus


Document = Annotated[str, Field(min_length=1, max_length=50_000)]


class NewJob(Contract):
    type: Literal["summarize"] = "summarize"
    model: str = Field(max_length=200)
    documents: list[Document] = Field(min_length=1, max_length=100)
    max_tokens: int = Field(64, ge=1, le=1_024, description="Per summary.")
    webhook_url: str | None = Field(
        None, max_length=2_000, description="Called once the job has ended. Needs https."
    )


class SubmitJob(NewJob):
    id: str
    tenant_id: str
    idempotency_key: str | None


JobState = Literal["queued", "running", "succeeded", "failed"]


class JobItem(Contract):
    index: int
    state: Literal["queued", "running", "done", "failed"]
    attempts: int
    output: str | None
    error: str | None


class WebhookStatus(Contract):
    id: str
    url: str
    state: Literal["pending", "delivered", "failed"]
    attempts: int
    last_error: str | None


class JobSummary(Contract):
    id: str
    type: Literal["summarize"]
    state: JobState = Field(description="`failed` when at least one document failed for good.")
    model: str
    created_at: datetime
    finished_at: datetime | None
    webhook: WebhookStatus | None


class Job(JobSummary):
    usage: TokenUsage
    items: list[JobItem]
