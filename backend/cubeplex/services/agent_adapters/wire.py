import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx


async def document(
    client: httpx.AsyncClient,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    async with client.stream(
        "GET" if body is None else "POST", path, json=body, headers=headers, follow_redirects=False
    ) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > 1048576:
                raise ValueError("Oversized response")
            data.extend(chunk)
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("Expected object")
        return value


@dataclass
class Run:
    text: str
    operation: str
    session: str | None = None
    remote_id: str | None = None
    attachment: bytes | None = None
    variable: str = "query"
    actor: str | None = None
    idempotent: bool = False
    stream_events: bool = False
    stoppable: bool = False
    on_started: Callable[[str], Awaitable[None]] | None = None

    async def accept(self, value: object) -> str:
        remote = identifier(value)
        if self.remote_id is None:
            self.remote_id = remote
            if self.on_started is not None:
                await self.on_started(remote)
        elif self.remote_id != remote:
            raise ValueError("Task identifier changed")
        return remote


class Rejected(Exception):
    pass


def identifier(value: object) -> str:
    import re

    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        raise ValueError("Invalid remote identifier")
    return value
