"""Identity data and rules. API keys look like `ak_<prefix>_<secret>`; only a scrypt hash is kept."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Column,
    Double,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    insert,
    select,
    update,
)

from apiplatform.contracts import (
    ApiKey,
    CreatedKey,
    CreatedTenant,
    Limits,
    NewKey,
    NewTenant,
    NewUser,
    Principal,
    Tenant,
    TenantUpdate,
    User,
    WebhookSecret,
)
from apiplatform.core.db import Database, insert_new
from apiplatform.core.errors import ApiError, conflict, not_found, unauthorized

metadata = MetaData()

tenants = Table(
    "tenants",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, nullable=False),
    Column("status", String, nullable=False),
    Column("requests_per_min", Integer, nullable=False),
    Column("tokens_per_min", Integer, nullable=False),
    Column("monthly_tokens", BigInteger, nullable=False),
    Column("webhook_secret", String, nullable=False),
    Column("created_at", Double, nullable=False),
)
users = Table(
    "users",
    metadata,
    Column("id", String, primary_key=True),
    Column("tenant_id", ForeignKey("tenants.id"), nullable=False),
    Column("email", String, nullable=False),
    Column("role", String, nullable=False),
    Column("created_at", Double, nullable=False),
    UniqueConstraint("tenant_id", "email"),
)
api_keys = Table(
    "api_keys",
    metadata,
    Column("id", String, primary_key=True),
    Column("tenant_id", ForeignKey("tenants.id"), nullable=False, index=True),
    Column("user_id", ForeignKey("users.id")),
    Column("name", String, nullable=False),
    Column("prefix", String, nullable=False, unique=True),
    Column("hash", String, nullable=False),
    Column("scopes", String, nullable=False),
    Column("created_at", Double, nullable=False),
    Column("expires_at", Double),
    Column("revoked_at", Double),
)

_LOG2_N, _R, _P = 14, 8, 1  # 16 MiB and tens of milliseconds per hash


def _scrypt(secret: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(secret.encode(), salt=salt, n=2**log2_n, r=r, p=p, dklen=32)


def hash_secret(secret: str) -> str:
    """The parameters travel with the hash, so they can be raised later."""
    salt = secrets.token_bytes(16)
    digest = _scrypt(secret, salt, _LOG2_N, _R, _P)
    return f"scrypt${_LOG2_N}${_R}${_P}${salt.hex()}${digest.hex()}"


def check_secret(secret: str, stored: str) -> bool:
    _, log2_n, r, p, salt, digest = stored.split("$")
    actual = _scrypt(secret, bytes.fromhex(salt), int(log2_n), int(r), int(p))
    return hmac.compare_digest(actual, bytes.fromhex(digest))


def _new_webhook_secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


def _id(kind: str) -> str:
    return f"{kind}_{uuid.uuid4().hex}"


def _when(at: float | None) -> datetime | None:
    return None if at is None else datetime.fromtimestamp(at, UTC)


def _limits(row: Any) -> Limits:
    return Limits(
        requests_per_min=row.requests_per_min,
        tokens_per_min=row.tokens_per_min,
        monthly_tokens=row.monthly_tokens,
    )


def _tenant(row: Any) -> Tenant:
    return Tenant(
        id=row.id,
        name=row.name,
        status=row.status,
        limits=_limits(row),
        created_at=_when(row.created_at),
    )


def _key(row: Any) -> ApiKey:
    return ApiKey(
        id=row.id,
        name=row.name,
        prefix=f"ak_{row.prefix}",
        scopes=row.scopes.split(" "),
        user_id=row.user_id,
        created_at=_when(row.created_at),
        expires_at=_when(row.expires_at),
        revoked_at=_when(row.revoked_at),
    )


class IdentityStore:
    def __init__(
        self, url: str, *, clock: Callable[[], float] = time.time, synchronous: str = "NORMAL"
    ):
        self._db = Database(url, metadata, synchronous=synchronous)
        self._clock = clock

    def close(self) -> None:
        self._db.close()

    def create_tenant(self, new: NewTenant) -> CreatedTenant:
        row = {
            "id": _id("ten"),
            "name": new.name,
            "status": "active",
            **new.limits.model_dump(),
            "webhook_secret": _new_webhook_secret(),
            "created_at": self._clock(),
        }
        with self._db.write() as db:
            db.execute(insert(tenants).values(**row))
        return CreatedTenant(
            id=row["id"],
            name=new.name,
            status="active",
            limits=new.limits,
            created_at=_when(row["created_at"]),
            webhook_secret=row["webhook_secret"],
        )

    def tenant(self, tenant_id: str) -> Tenant:
        with self._db.read() as db:
            return _tenant(self._tenant_row(db, tenant_id))

    def update_tenant(self, tenant_id: str, change: TenantUpdate) -> Tenant:
        values = change.limits.model_dump() if change.limits else {}
        if change.status:
            values["status"] = change.status
        with self._db.write() as db:
            if values:
                db.execute(update(tenants).where(tenants.c.id == tenant_id).values(**values))
            return _tenant(self._tenant_row(db, tenant_id))

    def webhook_secret(self, tenant_id: str) -> WebhookSecret:
        with self._db.read() as db:
            return WebhookSecret(webhook_secret=self._tenant_row(db, tenant_id).webhook_secret)

    def rotate_webhook_secret(self, tenant_id: str) -> WebhookSecret:
        secret = _new_webhook_secret()
        with self._db.write() as db:
            self._tenant_row(db, tenant_id)
            db.execute(
                update(tenants).where(tenants.c.id == tenant_id).values(webhook_secret=secret)
            )
        return WebhookSecret(webhook_secret=secret)

    def create_user(self, tenant_id: str, new: NewUser) -> User:
        user = User(
            id=_id("usr"),
            tenant_id=tenant_id,
            email=new.email.lower(),
            role=new.role,
            created_at=_when(self._clock()),
        )
        row = {**user.model_dump(), "created_at": user.created_at.timestamp()}
        with self._db.write() as db:
            self._tenant_row(db, tenant_id)
            if not insert_new(db, users, **row):
                raise conflict(f"{user.email} is already a user of this tenant.", "user_exists")
        return user

    def list_users(self, tenant_id: str) -> list[User]:
        query = select(users).where(users.c.tenant_id == tenant_id).order_by(users.c.created_at)
        with self._db.read() as db:
            return [
                User(**{**row._mapping, "created_at": _when(row.created_at)})
                for row in db.execute(query)
            ]

    def create_key(self, tenant_id: str, new: NewKey) -> CreatedKey:
        with self._db.write() as db:
            self._tenant_row(db, tenant_id)
            if new.user_id is not None:
                owned = select(users.c.id).where(
                    users.c.id == new.user_id, users.c.tenant_id == tenant_id
                )
                if db.execute(owned).first() is None:
                    raise not_found("User")
            return self._insert_key(db, tenant_id, new)

    def list_keys(self, tenant_id: str) -> list[ApiKey]:
        query = select(api_keys).where(api_keys.c.tenant_id == tenant_id)
        with self._db.read() as db:
            return [_key(row) for row in db.execute(query.order_by(api_keys.c.created_at))]

    def rotate_key(self, tenant_id: str, key_id: str, grace_s: int) -> CreatedKey:
        """A new key with the same name and scopes; the old one expires after `grace_s`."""
        now = self._clock()
        with self._db.write() as db:
            old = self._key_row(db, tenant_id, key_id)
            if old.revoked_at is not None:
                raise conflict("A revoked key cannot be rotated.", "key_revoked")
            expires = min(now + grace_s, old.expires_at or float("inf"))
            db.execute(update(api_keys).where(api_keys.c.id == key_id).values(expires_at=expires))
            new = NewKey(name=old.name, scopes=old.scopes.split(" "), user_id=old.user_id)
            return self._insert_key(db, tenant_id, new)

    def revoke_key(self, tenant_id: str, key_id: str) -> ApiKey:
        with self._db.write() as db:
            if self._key_row(db, tenant_id, key_id).revoked_at is None:
                db.execute(
                    update(api_keys).where(api_keys.c.id == key_id).values(revoked_at=self._clock())
                )
            return _key(self._key_row(db, tenant_id, key_id))

    def verify(self, key: str) -> Principal:
        """401 for a key that does not work, 403 when its tenant is suspended."""
        kind, _, rest = key.partition("_")
        prefix, _, secret = rest.partition("_")
        if kind != "ak" or not prefix or not secret:
            raise unauthorized()
        query = (
            select(
                api_keys,
                tenants.c.status,
                tenants.c.requests_per_min,
                tenants.c.tokens_per_min,
                tenants.c.monthly_tokens,
            )
            .join(tenants, tenants.c.id == api_keys.c.tenant_id)
            .where(api_keys.c.prefix == prefix)
        )
        with self._db.read() as db:
            row = db.execute(query).first()
        # An unknown prefix costs no hash, so random keys cannot be used to burn CPU.
        if row is None or not check_secret(secret, row.hash):
            raise unauthorized()
        if row.revoked_at is not None or (row.expires_at or float("inf")) <= self._clock():
            raise unauthorized("This API key was revoked or has expired.")
        if row.status != "active":
            raise ApiError(
                403, "This tenant is suspended.", type="permission_error", code="tenant_suspended"
            )
        return Principal(
            tenant_id=row.tenant_id,
            key_id=row.id,
            scopes=row.scopes.split(" "),
            limits=_limits(row),
        )

    def _insert_key(self, db, tenant_id: str, new: NewKey) -> CreatedKey:
        prefix, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
        row = {
            "id": _id("key"),
            "tenant_id": tenant_id,
            "user_id": new.user_id,
            "name": new.name,
            "prefix": prefix,
            "hash": hash_secret(secret),
            "scopes": " ".join(sorted(set(new.scopes))),
            "created_at": self._clock(),
        }
        db.execute(insert(api_keys).values(**row))
        stored = _key(self._key_row(db, tenant_id, row["id"]))
        return CreatedKey(**stored.model_dump(), key=f"ak_{prefix}_{secret}")

    @staticmethod
    def _tenant_row(db, tenant_id: str):
        row = db.execute(select(tenants).where(tenants.c.id == tenant_id)).first()
        if row is None:
            raise not_found("Tenant")
        return row

    @staticmethod
    def _key_row(db, tenant_id: str, key_id: str):
        query = select(api_keys).where(api_keys.c.id == key_id, api_keys.c.tenant_id == tenant_id)
        row = db.execute(query).first()
        if row is None:
            raise not_found("API key")
        return row
