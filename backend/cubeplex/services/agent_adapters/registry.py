"""Deployment-owned bindings. Users select names, never URLs or credential IDs."""

from hashlib import sha256
from typing import Any, Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.config import config, multi_agent_enabled
from cubeplex.llm.snapshot import LLMSnapshot
from cubeplex.models import AgentTask, ExecutionAttempt, ExternalOperation
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.repositories.base import ScopedRepository
from cubeplex.repositories.external_connection import Connections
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
    settings: dict[str, Any] | None = Field(None, exclude_if=lambda x: x is None)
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
    target: str | None = Field(default=None, pattern=r"^[a-z0-9_-]{1,64}$")
    attachment: Attachment | None = None
    continue_task_id: str | None = None


async def admit(
    scope: TaskScope, parent_id: str, body: ExternalRequest, snapshot: LLMSnapshot
) -> dict[str, Any]:
    ctx = scope.ctx
    if body.target is None:
        if body.attachment or body.continue_task_id:
            raise HTTPException(409)
        result = await handoff(scope, parent_id, body, snapshot, channel="external")
        _, admitted = await scope.load(result["task_id"])
        if admitted.intent.get("role_kind") != "external":
            raise HTTPException(404)
        return result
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
    if attempt.intent.get("role_kind") == "external":
        raise HTTPException(404)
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
    register(scope.db, task, attempt, body.target, item, previous, file)
    return result


async def resolve_operation(
    db: AsyncSession, attempt: ExecutionAttempt, actor: str, target: str
) -> Binding:
    ws, org = attempt.workspace_id, attempt.org_id
    if attempt.intent.get("role_kind") != "external":
        return resolve(target, ws, actor, attempt.agent_id)
    roles = RoleRepository(db, org_id=org, workspace_id=ws)
    role = await roles.for_use(attempt.agent_id, actor)
    if (
        not multi_agent_enabled(ws)
        or not role
        or role.kind != "external"
        or not (await roles.policy(role.id)).permits(actor)
        or not (await roles.policy(attempt.intent["superagent_id"])).permits(actor)
    ):
        raise HTTPException(404)
    rev = await roles.revision(role.id, attempt.intent["revision_id"])
    if rev.snapshot["connection_id"] != target:
        raise HTTPException(404)
    supervisor = await roles.for_use(attempt.intent["superagent_id"], actor)
    if not supervisor or supervisor.kind != "supervisor":
        raise HTTPException(404)
    profile = await roles.revision(supervisor.id, attempt.intent["profile_revision_id"])
    worker_key = role.source_agent_id if supervisor.source_agent_id else role.id
    if worker_key not in profile.snapshot["worker_ids"]:
        raise HTTPException(404)
    try:
        row = await Connections(db, org, None if role.source_agent_id else ws).authorized(
            target, actor
        )
    except ValueError as exc:
        raise HTTPException(404) from exc
    data = row.settings
    return Binding(
        agent_id=role.id,
        workspace_id=ws,
        user_ids=[actor],
        enabled=True,
        kind=data["kind"],
        endpoint=data["endpoint"],
        credential_id=row.credential_id,
        allow_loopback_http=False,
        allow_anonymous=False,
        variable="query",
        timeout_seconds=data["timeout_seconds"],
        allow_attachment=data["allow_attachment"],
        settings=data,
    )


def register(
    db: AsyncSession,
    task: AgentTask,
    attempt: ExecutionAttempt,
    target: str,
    item: Binding,
    previous: ExternalOperation | None = None,
    file: Attachment | None = None,
) -> None:
    op = ExternalOperation(
        org_id=task.org_id,
        workspace_id=task.workspace_id,
        task_id=task.id,
        attempt_id=attempt.id,
        target=target,
        binding_hash=item.digest(),
        previous_id=previous.id if previous else None,
        remote_user=previous.remote_user if previous else attempt.id,
        remote_session=previous.remote_session if previous else None,
        file_id=file.file_id if file else None,
        version=file.version if file else None,
    )
    db.add(op)
    attempt.queue = "external"
    attempt.intent = {**attempt.intent, "external_operation": op.id}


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
