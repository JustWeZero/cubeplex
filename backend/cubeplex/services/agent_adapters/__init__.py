"""Read-only provider discovery at a deployment-configured HTTPS endpoint."""

import httpx

from . import a2a, dify, hermes
from .wire import document


async def probe(client: httpx.AsyncClient, kind: str) -> bool:
    if kind == "hermes":
        return hermes.supports(await document(client, "v1/capabilities"))
    if kind == "a2a":
        return a2a.supports(
            await document(client, "/.well-known/agent-card.json"), str(client.base_url)
        )
    return dify.supports(await document(client, "info"), kind)
