"""Keeps tenants from pointing webhooks at addresses inside the platform's own network."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import httpx

from apiplatform.core.errors import ApiError, bad_request

Resolver = Callable[[str, int], Awaitable[list[str]]]
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class BlockedAddress(Exception):
    """The URL leads to an address that is not on the public internet."""


@dataclass(frozen=True)
class Target:
    url: httpx.URL
    headers: dict[str, str] = field(default_factory=dict)
    extensions: dict[str, str] = field(default_factory=dict)


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    # These IPv6 forms carry an IPv4 address that the global check does not look at.
    if ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip in _NAT64):
        return False
    return ip.is_global and not ip.is_multicast


def check_url(url: str, *, allow_private: bool) -> None:
    """Refuse what can be refused without DNS. The address is checked again at each delivery."""

    def refuse(reason: str) -> ApiError:
        return bad_request(f"webhook_url {reason}", code="invalid_webhook_url")

    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as e:
        raise refuse("is not a valid URL.") from e
    if parsed.scheme not in (("http", "https") if allow_private else ("https",)):
        raise refuse("must start with https://.")
    if not parsed.host:
        raise refuse("has no host.")
    if parsed.userinfo:
        raise refuse("must not contain a user name or password.")
    if allow_private:
        return
    try:
        public = is_public(parsed.host)
    except ValueError:  # a name, not an address
        public = parsed.host != "localhost" and not parsed.host.endswith(".localhost")
    if not public:
        raise refuse("must lead to a public address.")


async def resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in found]


async def pin(url: str, resolver: Resolver = resolve) -> Target:
    """Resolve once, check every address, and connect to exactly the one that was checked.

    Letting the HTTP client resolve again would allow a second DNS answer to differ from the first.
    """
    parsed = httpx.URL(url)
    addresses = await resolver(parsed.host, parsed.port or 443)
    if not addresses or not all(is_public(a) for a in addresses):
        raise BlockedAddress(parsed.host)
    return Target(
        url=parsed.copy_with(host=addresses[0]),
        headers={"host": parsed.netloc.decode()},
        extensions={"sni_hostname": parsed.host},
    )
