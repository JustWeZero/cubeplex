"""Connection-local trust and pinned destinations for remote agents."""

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Awaitable, Callable

import httpx

_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
    )
)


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
        or ".." in endpoint.split("/")
        or url.port == 0
    ):
        raise ValueError
    try:
        address = ipaddress.ip_address(url.host)
    except ValueError:
        return url
    if not any(address in network for network in _NETWORKS):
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
    if not addresses or any(not any(ip in net for net in _NETWORKS) for ip in addresses):
        raise PermissionError

    async def pin(request: httpx.Request) -> None:
        if (
            request.url.scheme != url.scheme
            or request.url.netloc != url.netloc
            or request.url.userinfo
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
