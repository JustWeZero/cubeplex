"""Download a bound result and expose bounded, revision-specific JSON pages."""

import base64
import json
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from redis.asyncio import Redis

from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.models import ToolJob
from cubeplex.services.tool_job_access import Catalog, call_once
from cubeplex.services.tool_job_protocol import (
    Data,
    Operation,
    mcp_data,
    resolve_args,
    validate_data,
)

# A JSON chunk can double in length when escaped into the 20k tool response.
_PAGE = 8192


def expiring(data: Data) -> bool:
    return any(
        key.lower().replace("_", "") in {"expiresat", "expiresin", "expiry", "ttl", "expiration"}
        or isinstance(value, dict)
        and expiring(value)
        for key, value in data.items()
    )


def download_args(catalog: Catalog, op: Operation, receipt: Data, observed: Data) -> Data:
    args = resolve_args(op.args, receipt, observed)
    validate_data(args, catalog.schemas[op.tool].get("input_schema"))
    return args


async def download(
    catalog: Catalog,
    op: Operation,
    args: Data,
    actor: str,
    backend: EncryptionBackend,
    http: httpx.AsyncClient,
    redis: Redis,
) -> bytes:
    raw = await call_once(catalog, op.tool, args, actor, backend, http, redis)
    value = mcp_data(raw, catalog.schemas[op.tool].get("output_schema"))
    if not value:
        raise ValueError("Empty result")
    return await backend.encrypt(json.dumps(value, allow_nan=False).encode())


async def page(row: ToolJob, data: Any, cursor: str | None, backend: EncryptionBackend) -> Data:
    scope = ["tool-job-page", row.org_id, row.workspace_id, row.id, row.revision]
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    offset = 0
    if cursor is not None:
        try:
            token = base64.b64decode(cursor, altchars=b"-_", validate=True)
            if base64.urlsafe_b64encode(token).decode() != cursor:
                raise ValueError
            decoded = json.loads(await backend.decrypt(token))
            if not isinstance(decoded, list) or decoded[:-1] != scope:
                raise ValueError
            offset = decoded[-1]
            if type(offset) is not int or not 0 < offset < len(serialized) or offset % _PAGE:
                raise ValueError
        except (ValueError, InvalidToken):
            return {"error": "invalid_cursor"}
    if len(serialized) <= _PAGE:
        return {"result": data, "next_cursor": None}
    end = offset + _PAGE
    following = None
    if end < len(serialized):
        encrypted = await backend.encrypt(json.dumps([*scope, end]).encode())
        following = base64.urlsafe_b64encode(encrypted).decode()
    return {"result": serialized[offset:end], "format": "json_chunk", "next_cursor": following}
