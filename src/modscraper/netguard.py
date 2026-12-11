"""Guard against requests to internal networks (SSRF) for API-submitted jobs.

Checks the start URLs and webhook targets before a job runs. It does not
follow redirects or re-check links discovered while crawling; for full
isolation run the worker in a network that has no route to internal services.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit


class UnsafeURL(ValueError):
    pass


def _is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip.split("%", 1)[0])
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def check_public_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeURL(f"only http/https allowed: {url}")
    host = parts.hostname
    if not host:
        raise UnsafeURL(f"URL without host: {url}")
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise UnsafeURL(f"internal host not allowed: {host}") from None
        try:
            infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
        except socket.gaierror as e:
            raise UnsafeURL(f"cannot resolve {host}: {e}") from None
        addrs = sorted({info[4][0] for info in infos})
    for a in addrs:
        if not _is_public(a):
            raise UnsafeURL(f"{host} resolves to non-public address {a}")


async def check_public_urls(urls: list[str]) -> None:
    for u in urls:
        await asyncio.to_thread(check_public_url, u)
