"""Outbound HTTPS to URLs chosen by someone else (photo links, callbacks).

The host is resolved and checked, then the connection goes to the exact address
that was checked, with the original name used for TLS and Host. A second DNS
answer therefore cannot redirect the request to an internal service.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

import httpx

from haraj.errors import HarajError

_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class UnsafeURL(HarajError):
    """The URL was refused before connecting to it."""


def check_https_url(url: str) -> tuple[str, int]:
    """Host and port of a plain https URL."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port or 443
    except ValueError as exc:
        raise UnsafeURL("The URL is not valid.") from exc
    if parts.scheme != "https" or not host or parts.username or parts.password:
        raise UnsafeURL("The URL must be a plain https:// URL.")
    return host, port


async def _public_address(host: str, port: int) -> str:
    """Resolve `host`, refusing it if any address is not on the public internet."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except (socket.gaierror, UnicodeError) as exc:
        raise UnsafeURL("The URL's host could not be resolved.") from exc
    addresses = [str(info[4][0]) for info in infos]
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        embedded = getattr(ip, "ipv4_mapped", None) or getattr(ip, "sixtofour", None)
        if ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if not ip.is_global or ip.is_multicast or (embedded and not embedded.is_global):
            raise UnsafeURL("The URL points to a non-public address.")
    if not addresses:
        raise UnsafeURL("The URL's host could not be resolved.")
    return addresses[0]


@contextlib.asynccontextmanager
async def public_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    content: bytes | None = None,
    timeout: float = 30.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[httpx.Response]:
    """One request to a public https URL. Redirects are never followed."""
    _, port = check_https_url(url)
    try:
        original = httpx.URL(url)
        # The ASCII form of names like bücher.example, for DNS, TLS and Host alike.
        host = original.raw_host.decode("ascii")
        address = await _public_address(host, port)
        pinned = original.copy_with(host=address, fragment=None)
    except httpx.InvalidURL as exc:
        raise UnsafeURL("The URL is not valid.") from exc
    extensions: dict[str, Any] = {"sni_hostname": host}
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, trust_env=False, transport=transport
    ) as client:
        async with client.stream(
            method, pinned, content=content, extensions=extensions,
            headers={"Host": original.netloc.decode("ascii"), **headers},
        ) as response:
            yield response
