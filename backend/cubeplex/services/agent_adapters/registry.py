"""Deployment-owned bindings. Users select names, never URLs or credential IDs."""

from hashlib import sha256
from typing import Any, Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cubeplex.config import config, multi_agent_enabled
from cubeplex.llm.snapshot import LLMSnapshot
from cubeplex.models import ExternalOperation
from cubeplex.repositories.base import ScopedRepository
from cubeplex.services.orchestration.delegation import Delegate, handoff
from cubeplex.services.orchestration.files import authorized_version
from cubeplex.services.orchestration.tasks import TaskScope


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    agent_id: str
    workspace_id: str
    user_ids: list[str]
    kind: Literal["workflow", "chatflow", "agent", "hermes", "a2a"]
    endpoint: str
    credential_id: str | None = Field(default=None, min_length=1)
    enabled: bool = False
    # Default transport options must preserve the binding hash of queued calls.
    allow_loopback_http: bool = Field(False, exclude_if=lambda value: not value)
    allow_anonymous: bool = Field(False, exclude_if=lambda value: not value)
    timeout_seconds: int = Field(20, ge=1, le=900, exclude_if=lambda value: value == 20)
    allow_attachment: bool = False
    variable: str = Field("query", pattern=r"^[A-Za-z_][A-Za-z_0-9]{0,63}$")

    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()

    def permits(self, url: httpx.URL) -> bool:
        base = httpx.URL(self.endpoint)
        prefix = base.path.rstrip("/")
        return (
            url.scheme == base.scheme
            and url.netloc == base.netloc
            and not url.userinfo
            and (url.path == prefix or url.path.startswith(prefix + "/"))
            and ".." not in url.path.split("/")
        )


def resolve(target: str, ws: str, actor: str, agent_id: str) -> Binding:
    try:
        item = Binding.model_validate(config.get("multi_agent.external", {}).get(target))
        url = httpx.URL(item.endpoint)
    except (ValidationError, httpx.InvalidURL):
        raise HTTPException(403) from None
    loopback = url.host in {"127.0.0.1", "::1"}
    local_http = url.scheme == "http" and loopback and item.allow_loopback_http
    if item.allow_anonymous:
        if not loopback or item.kind != "a2a" or item.credential_id is not None:
            raise HTTPException(403)
    elif not item.credential_id:
        raise HTTPException(403)
    if (
        not multi_agent_enabled(ws)
        or not item.enabled
        or item.workspace_id != ws
        or item.agent_id != agent_id
        or actor not in item.user_ids
        or (url.scheme != "https" and not local_http)
        or not url.host
        or url.userinfo
        or url.fragment
        or url.query
    ):
        raise HTTPException(403)
    return item


class Operations(ScopedRepository[ExternalOperation]):
    model = ExternalOperation

    async def lookup(self, task_id: str) -> ExternalOperation | None:
        query = self._scoped_select().where(ExternalOperation.task_id == task_id)
        return (await self.session.execute(query)).scalar_one_or_none()


class Attachment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: str = Field(max_length=20)
    version: int = Field(ge=1)


class ExternalRequest(Delegate):
    target: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    attachment: Attachment | None = None
    continue_task_id: str | None = None


async def admit(
    scope: TaskScope, parent_id: str, body: ExternalRequest, snapshot: LLMSnapshot
) -> dict[str, Any]:
    ctx = scope.ctx
    item = resolve(body.target, ctx.workspace_id, ctx.user.id, body.agent_id)
    parent, _ = await scope.load(parent_id)
    ops = Operations(scope.db, org_id=ctx.org_id, workspace_id=ctx.workspace_id)
    previous = None
    if body.continue_task_id:
        source, attempt = await scope.load(body.continue_task_id)
        previous = await ops.lookup(source.id)
        if (
            not previous
            or previous.state != "success"
            or previous.binding_hash != item.digest()
            or source.root_task_id != parent.root_task_id
            or source.cancelled
            or attempt.status != "completed"
            or not previous.remote_session
        ):
            raise HTTPException(409)
    file = body.attachment
    if file:
        if item.kind != "a2a" or not item.allow_attachment:
            raise HTTPException(403)
        await authorized_version(scope, file.file_id, file.version, parent)
    result = await handoff(scope, parent_id, body, snapshot, channel="external")
    task, attempt = await scope.load(result["task_id"])
    existing = await ops.lookup(task.id)
    if existing:
        if (
            existing.target != body.target
            or existing.binding_hash != item.digest()
            or existing.previous_id != (previous.id if previous else None)
            or existing.file_id != (file.file_id if file else None)
            or existing.version != (file.version if file else None)
        ):
            raise HTTPException(409)
        return result
    op = ExternalOperation(
        org_id=ctx.org_id,
        workspace_id=ctx.workspace_id,
        task_id=task.id,
        attempt_id=attempt.id,
        target=body.target,
        binding_hash=item.digest(),
        previous_id=previous.id if previous else None,
        remote_user=previous.remote_user if previous else attempt.id,
        remote_session=previous.remote_session if previous else None,
        file_id=file.file_id if file else None,
        version=file.version if file else None,
    )
    scope.db.add(op)
    attempt.intent = {**attempt.intent, "external_operation": op.id}
    return result


def require_inbound(ws: str, actor: str, agent_id: str) -> None:
    entries = config.get("multi_agent.a2a_inbound", [])
    if (
        multi_agent_enabled(ws)
        and isinstance(entries, list)
        and any(
            isinstance(entry, dict)
            and entry.get("enabled") is True
            and entry.get("workspace_id") == ws
            and entry.get("agent_id") == agent_id
            and isinstance(entry.get("user_ids"), list)
            and actor in entry["user_ids"]
            for entry in entries
        )
    ):
        return
    raise HTTPException(404)
