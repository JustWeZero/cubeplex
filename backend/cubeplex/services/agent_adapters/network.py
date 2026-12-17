"""Connection-local trust and pinned destinations for remote agents."""

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Awaitable, Callable

import httpx

from cubeplex.config import config

_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
    )
)


def _allowed(endpoint: str, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if str(ip) in {"fd00:ec2::254", "168.63.129.16"}:
        return False
    if any(ip in net for net in _NETWORKS):
        return True
    trusted = config.get("multi_agent.trusted_endpoints", [])
    if not isinstance(trusted, list) or not any(
        isinstance(entry, str) and entry.removesuffix("/") == endpoint.removesuffix("/")
        for entry in trusted
    ):
        return False
    url = httpx.URL(endpoint)
    if ip.is_loopback:
        return url.host == str(ip) == "127.0.0.1"
    return (
        url.scheme == "https"
        and ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and (ip.version == 4 or ip in ipaddress.ip_network("2000::/3"))
    )


def apply_auth(request: httpx.Request, kind: str, token: str) -> None:
    if token:
        request.headers["Authorization"] = "Bearer " + token
    elif kind != "a2a":
        raise PermissionError
    if kind == "a2a":
        request.headers["A2A-Version"] = "1.0"


def checked_url(endpoint: str) -> httpx.URL:
    url = httpx.URL(endpoint)
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or "%" in endpoint
        or "\\" in endpoint
        or any(part in {".", ".."} for part in endpoint.split("/"))
        or url.port == 0
    ):
        raise ValueError
    try:
        address = ipaddress.ip_address(url.host)
    except ValueError:
        return url
    if not _allowed(endpoint, address):
        raise ValueError
    return url


def connection_tls(ca_pem: str | None) -> ssl.SSLContext:
    context = httpx.create_ssl_context(trust_env=False)
    if ca_pem is not None:
        if "PRIVATE KEY" in ca_pem:
            raise ValueError
        context.load_verify_locations(cadata=ca_pem)
    return context


async def connection_client(
    endpoint: str,
    ca_pem: str | None,
    timeout: int,
    authorize: Callable[[httpx.Request], Awaitable[None]],
) -> httpx.AsyncClient:
    url = checked_url(endpoint)
    records = await asyncio.get_running_loop().getaddrinfo(
        url.host, url.port or (443 if url.scheme == "https" else 80), type=socket.SOCK_STREAM
    )
    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or any(not _allowed(endpoint, ip) for ip in addresses):
        raise PermissionError

    async def pin(request: httpx.Request) -> None:
        if (
            request.url.scheme != url.scheme
            or request.url.netloc != url.netloc
            or request.url.userinfo
            or "%" in request.url.path
            or "\\" in request.url.path
            or ".." in request.url.path.split("/")
            or not request.url.path.startswith(url.path.rstrip("/") + "/")
        ):
            raise PermissionError
        await authorize(request)
        # Keep HTTP Host and TLS identity, connect only to the vetted numeric address.
        request.extensions["sni_hostname"] = url.raw_host.decode("ascii")
        request.url = request.url.copy_with(host=str(addresses[0]))

    return httpx.AsyncClient(
        base_url=url,
        verify=connection_tls(ca_pem),
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
        headers={"Accept-Encoding": "identity"},
        event_hooks={"request": [pin]},
    )
