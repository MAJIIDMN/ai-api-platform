"""Settings of every service, read from `APIPLATFORM_*` environment variables or `.env`."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APIPLATFORM_", env_file=".env", extra="ignore")

    data_dir: Path = Path("runs/data")
    database_url: str = Field(
        "sqlite:///{data_dir}/{name}.db",
        description="One database per service; {name} is identity, inference, jobs, metering or limits.",
    )
    sqlite_synchronous: Literal["FULL", "NORMAL", "OFF"] = Field(
        "NORMAL", description="NORMAL survives a crash; FULL also survives a power cut."
    )

    admin_token: SecretStr | None = Field(
        None, min_length=16, description="Bearer token of /admin and /metrics."
    )
    internal_token: SecretStr | None = Field(
        None, min_length=16, description="Shared by the services; generated in all-in-one mode."
    )

    identity_url: str = "http://127.0.0.1:18101"
    inference_url: str = "http://127.0.0.1:18102"
    jobs_url: str = "http://127.0.0.1:18103"
    metering_url: str = "http://127.0.0.1:18104"

    max_body_bytes: int = Field(1_000_000, ge=1_000)
    key_cache_ttl_s: float = Field(
        10.0, ge=0, description="How long a revoked key can still work at the gateway."
    )

    models_config: Path = Path("configs/base.yaml")
    embedding_model: str = "demo-embed"
    embedding_dim: int = Field(256, ge=16)
    max_concurrency: int = Field(8, ge=1, description="Model calls in flight.")
    max_queue: int = Field(200, ge=0, description="Calls waiting for a slot; more get a 503.")

    job_concurrency: int = Field(4, ge=1, description="Documents worked on at once.")
    job_max_attempts: int = Field(4, ge=1)
    job_backoff_s: float = Field(1.0, ge=0)
    job_lease_s: float = Field(
        120.0, gt=0, description="After this long a document of a dead worker is taken over."
    )
    webhook_max_attempts: int = Field(8, ge=1)
    webhook_backoff_s: float = Field(2.0, ge=0)
    webhook_timeout_s: float = Field(10.0, gt=0)
    allow_private_webhooks: bool = Field(
        False, description="Allow http and private addresses. For local demos only."
    )

    otel: bool = Field(False, description="Export traces over OTLP; needs the `otel` extra.")

    def db_url(self, name: str) -> str:
        return self.database_url.format(data_dir=self.data_dir, name=name)
