import json
from dataclasses import dataclass
from typing import Any

import httpx


async def document(
    client: httpx.AsyncClient, path: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    async with client.stream(
        "GET" if body is None else "POST", path, json=body, follow_redirects=False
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
    stoppable: bool = False


class Rejected(Exception):
    pass


def identifier(value: object) -> str:
    import re

    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        raise ValueError("Invalid remote identifier")
    return value
