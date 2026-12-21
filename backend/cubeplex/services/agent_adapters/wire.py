import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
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
        return await read_document(response)


async def read_document(response: httpx.Response) -> dict[str, Any]:
    response.raise_for_status()
    return await read_object(response)


async def read_object(response: httpx.Response) -> dict[str, Any]:
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > 1048576:
            raise ValueError("Oversized response")
        data.extend(chunk)
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("Expected object")
    return value


async def event_documents(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Limit bytes before buffering lines, including unterminated event data."""
    response.raise_for_status()
    if response.headers.get("content-type", "").partition(";")[0].strip() != "text/event-stream":
        raise ValueError("Expected event stream")
    total = 0
    pending = bytearray()
    data: list[bytes] = []
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > 4194304:
            raise ValueError("Oversized event stream")
        offset = len(pending)
        pending.extend(chunk)
        while (end := pending.find(b"\n", offset)) != -1:
            line = bytes(pending[:end]).removesuffix(b"\r")
            del pending[: end + 1]
            offset = 0
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line and data:
                value = json.loads(b"\n".join(data))
                data.clear()
                if not isinstance(value, dict):
                    raise ValueError("Expected event object")
                yield value


@dataclass
class Run:
    text: str
    operation: str
    session: str | None = None
    remote_id: str | None = None
    attachment: bytes | None = None
    direct_files: bool = False
    parameters: dict[str, Any] = field(default_factory=dict)
    files: list[dict[str, Any]] = field(default_factory=list)
    media_type: str = "text/plain"
    accept_extracted_text: bool = False
    extracted: bool = False
    variable: str = "query"
    profile: str | None = None
    mapping: dict[str, str] | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    form: object = None
    validated: dict[str, Any] | None = None
    missing: dict[str, Any] = field(default_factory=dict)
    actor: str | None = None
    idempotent: bool = False
    stream_events: bool = False
    tool_progress: bool = False
    stoppable: bool = False
    a2a_rpc: bool = False
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    on_answer: Callable[[str, bool], Awaitable[None]] | None = None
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


def match_identifier(expected: str | None, value: object) -> str:
    current = identifier(value)
    if expected is not None and current != expected:
        raise ValueError("Remote identifier changed")
    return current
