"""Real servers for the smoke run, the bench and the split-mode test."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI

HOST = "127.0.0.1"


@contextmanager
def serving(app: FastAPI, port: int) -> Iterator[str]:
    """Serve `app` from a thread of this process."""
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            if not thread.is_alive():
                raise RuntimeError(f"no server on port {port}; is the port taken?")
            time.sleep(0.02)
        yield f"http://{HOST}:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@dataclass
class Server:
    """A platform in its own process, and the admin calls that set up tenants."""

    url: str
    admin_token: str
    pid: int = 0

    def admin(self, method: str, path: str, body: dict | None = None) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.admin_token}"}
        response = httpx.request(method, self.url + path, headers=headers, json=body, timeout=30)
        response.raise_for_status()
        return response.json()

    def tenant(self, name: str, **limits: int) -> dict[str, Any]:
        """Create a tenant and a key for it; the result has the tenant's fields plus `key`."""
        tenant = self.admin("POST", "/admin/tenants", {"name": name, "limits": limits})
        key = self.admin("POST", f"/admin/tenants/{tenant['id']}/keys", {"name": name})
        return {**tenant, "key": key["key"]}


@contextmanager
def platform_process(service: str = "all", port: int = 18110, **settings: Any) -> Iterator[Server]:
    """Run `apiplatform serve` with its data in a temporary directory, then stop it."""
    token = secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory(prefix="apiplatform-") as data:
        settings = {"data_dir": data, "admin_token": token, "internal_token": token, **settings}
        env = os.environ | {f"APIPLATFORM_{k.upper()}": str(v) for k, v in settings.items()}
        command = [sys.executable, "-m", "apiplatform.cli", "serve", service]
        process = subprocess.Popen(
            [*command, "--port", str(port), "--log-level", "warning"], env=env
        )
        url = f"http://{HOST}:{port}"
        try:
            _wait_until_healthy(url, process)
            yield Server(url, token, process.pid)
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


def _wait_until_healthy(url: str, process: subprocess.Popen, timeout_s: float = 60) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"the server exited with code {process.returncode}")
        try:
            if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"{url} was not healthy after {timeout_s:.0f} s")
