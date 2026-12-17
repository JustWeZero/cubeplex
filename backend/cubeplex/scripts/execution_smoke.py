"""Post-install read-only checks from the worker's network and credentials."""

import asyncio
from collections.abc import Awaitable
from typing import cast
from uuid import uuid4

import httpx
from redis.asyncio import Redis
from sqlalchemy import text

from cubeplex.config import config
from cubeplex.db.engine import async_session_maker
from cubeplex.objectstore.client import get_objectstore_client
from cubeplex.services.orchestration.tls import multi_agent_ssl_context


async def main() -> None:
    print("Checking migrated outbox")
    async with async_session_maker() as session:
        await session.execute(text("SELECT 1 FROM execution_dispatches LIMIT 0"))

    print("Checking event Redis and broker")
    for name in ("redis.url", "multi_agent.broker_url"):
        async with Redis.from_url(
            config.get(name), socket_connect_timeout=3, socket_timeout=3
        ) as client:
            await cast(Awaitable[bool], client.ping())

    print("Checking object bucket")
    await get_objectstore_client().list_objects(f"smoke/{uuid4()}/")

    # Any HTTP response establishes connectivity. Never send credentials, follow
    # redirects, create a sandbox, or invoke a model in the install check.
    async with httpx.AsyncClient(
        verify=multi_agent_ssl_context(), timeout=5, trust_env=False
    ) as http:
        provider = config.get("sandbox.provider", "cubepod")
        print(f"Checking sandbox transport ({provider})")
        if provider == "cubepod":
            await http.head(config.get("sandbox.cubepod.base_url"))
        elif provider == "opensandbox":
            protocol = config.get("sandbox.protocol", "http")
            await http.head(f"{protocol}://{config.get('sandbox.domain')}/health")

        targets = config.get("multi_agent.allowed_model_base_urls")
        if not targets:
            print("No explicit model endpoints to probe. Verify a model in admin settings.")
            return
        if not isinstance(targets, list):
            raise ValueError("multi_agent.allowed_model_base_urls must be a list")
        for index, value in enumerate(targets, start=1):
            print(f"Checking configured model endpoint {index}")
            url = httpx.URL(value)
            if url.scheme not in ("http", "https") or url.userinfo or url.query or url.fragment:
                raise ValueError("Expected an HTTP(S) model base URL without credentials")
            await http.head(url)


if __name__ == "__main__":
    asyncio.run(main())
