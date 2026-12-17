"""Authenticated A2A 1.0 HTTP+JSON subset, scoped to one parent and specialist."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from cubeplex import db
from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import require_member
from cubeplex.config import config
from cubeplex.llm.snapshot import load_llm_snapshot
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.services.agent_adapters.registry import require_inbound
from cubeplex.services.orchestration.delegation import Delegate, handoff
from cubeplex.services.orchestration.tasks import TaskScope

router = APIRouter(prefix="/{parent_id}/a2a/{agent_id}", tags=["a2a"])
Member = Annotated[RequestContext, Depends(require_member)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Part(Strict):
    text: str = Field(min_length=1, max_length=32000)


class Message(Strict):
    messageId: str = Field(min_length=1, max_length=128)
    role: Literal["ROLE_USER"]
    parts: list[Part] = Field(min_length=1, max_length=1)
    contextId: str | None = None


class Send(Strict):
    message: Message


async def authorize(scope: TaskScope, parent_id: str, agent_id: str) -> str:
    ctx = scope.ctx
    await require_inbound(scope.db, ctx.org_id, ctx.workspace_id, ctx.user.id, agent_id)
    _, source = await scope.load(parent_id)
    if source.intent.get("a2a") or "external_operation" in source.intent:
        raise HTTPException(404)
    roles = RoleRepository(scope.db, org_id=ctx.org_id, workspace_id=ctx.workspace_id)
    allowed = await scope.workers(source)
    role = next((r for r in allowed if r.id == agent_id and r.kind == "native"), None)
    if (
        not role
        or not role.active_revision_id
        or not (await roles.policy(agent_id)).permits(ctx.user.id)
    ):
        raise HTTPException(404)
    revision_id = source.intent.get("worker_revisions", {}).get(agent_id, role.active_revision_id)
    return str((await roles.revision(agent_id, revision_id)).snapshot["name"])


@router.get("/.well-known/agent-card.json")
async def card(parent_id: str, agent_id: str, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker() as session:
        name = await authorize(TaskScope(session, ctx), parent_id, agent_id)
    base = str(config.get("public_base_url", "")).rstrip("/")
    url = f"{base}/api/v1/ws/{ctx.workspace_id}/tasks/{parent_id}/a2a/{agent_id}"
    return {
        "name": name,
        "description": name,
        "version": "1.0",
        "supportedInterfaces": [
            {"url": url, "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0"}
        ],
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
        "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
        "skills": [{"id": agent_id, "name": name, "description": name, "tags": ["text"]}],
    }


async def status(
    scope: TaskScope, parent_id: str, agent_id: str, task_id: str, *, cancel: bool = False
) -> dict[str, Any]:
    task, attempt = await scope.load(task_id)
    if (
        task.parent_task_id != parent_id
        or attempt.agent_id != agent_id
        or not attempt.intent.get("a2a")
    ):
        raise HTTPException(404)
    if cancel:
        await scope.cancel(task, attempt)
    states = {
        "queued": "SUBMITTED",
        "running": "WORKING",
        "failed": "FAILED",
        "completed": "COMPLETED",
        "cancelled": "CANCELED",
    }
    state = "CANCELED" if task.cancelled else states.get(attempt.status, "WORKING")
    result: dict[str, Any] = {
        "id": task.id,
        "contextId": parent_id,
        "status": {"state": f"TASK_STATE_{state}"},
    }
    if state == "COMPLETED" and task.result_ref:
        result["artifacts"] = [
            {"artifactId": task.result_ref, "parts": [{"text": task.result or ""}]}
        ]
    return result


@router.post("/message:send")
async def send(
    parent_id: str, agent_id: str, body: Send, ctx: Member, request: Request
) -> dict[str, Any]:
    message = body.message
    if message.contextId not in (None, parent_id):
        raise HTTPException(404)
    async with db.async_session_maker() as reader:
        snapshot = await load_llm_snapshot(reader, ctx.org_id, request.app.state.encryption_backend)
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        await authorize(scope, parent_id, agent_id)
        task = await handoff(
            scope,
            parent_id,
            Delegate(
                client_message_id=message.messageId,
                agent_id=agent_id,
                content=message.parts[0].text,
            ),
            snapshot,
            channel="a2a",
        )
        return {"task": await status(scope, parent_id, agent_id, task["task_id"])}


@router.get("/tasks/{task_id}")
async def get_task(parent_id: str, agent_id: str, task_id: str, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker() as session:
        scope = TaskScope(session, ctx)
        await authorize(scope, parent_id, agent_id)
        return await status(scope, parent_id, agent_id, task_id)


@router.post("/tasks/{task_id}:cancel")
async def cancel_task(parent_id: str, agent_id: str, task_id: str, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        await authorize(scope, parent_id, agent_id)
        return await status(scope, parent_id, agent_id, task_id, cancel=True)
