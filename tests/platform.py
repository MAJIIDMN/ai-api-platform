"""The whole platform in one process, driven by hand: no sockets, no sleeping, a fake clock."""

from pathlib import Path

import httpx

from apiplatform.core.background import drain
from apiplatform.runtime import build_platform
from apiplatform.settings import Settings

ADMIN = "admin-test-token-0001"
ROOT = Path(__file__).parent.parent


class PlatformUnderTest:
    def __init__(self, tmp_path, clock, *, webhook_transport=None, **settings):
        self.settings = Settings(
            _env_file=None,
            **{
                "data_dir": tmp_path,
                "admin_token": ADMIN,
                "models_config": ROOT / "configs/base.yaml",
                **settings,
            },
        )
        self.clock = clock
        self.platform = build_platform(
            self.settings, clock=clock, webhook_transport=webhook_transport
        )
        self.http = self.client()

    def client(self, token=None):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(self.platform.app, raise_app_exceptions=False),
            base_url="http://platform",
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )

    async def admin(self, method, path, expect=200, **body):
        headers = {"Authorization": f"Bearer {ADMIN}"}
        response = await self.http.request(
            method, path, headers=headers, json=body if method != "GET" else None
        )
        assert response.status_code == expect, response.text
        return response.json()

    async def tenant(self, name="Acme", scopes=None, **limits):
        """A tenant with one key; returns (tenant, client that uses the key)."""
        tenant = await self.admin("POST", "/admin/tenants", 201, name=name, limits=limits)
        body = {"name": "test", **({"scopes": scopes} if scopes else {})}
        key = await self.admin("POST", f"/admin/tenants/{tenant['id']}/keys", 201, **body)
        return tenant, self.client(key["key"])

    async def settle(self):
        """Run background work until nothing is left to do."""
        await drain(self.platform.loops)

    async def close(self):
        await self.http.aclose()
        await self.platform.close()


def chat(text="Hello there, model", **fields):
    return {"model": "demo-chat", "messages": [{"role": "user", "content": text}], **fields}
