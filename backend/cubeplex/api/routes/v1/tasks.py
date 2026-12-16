"""Member controls for durable agent tasks."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from cubeplex import db
from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import require_member
from cubeplex.llm.snapshot import load_llm_snapshot
from cubeplex.services.conversation_execution import (
    ExecutionConflictError,
    MessageRoute,
    UserMessageIntent,
    WorkerQueueFullError,
)
from cubeplex.services.orchestration.tasks import TaskScope, describe

router = APIRouter(prefix="/ws/{workspace_id}/tasks", tags=["tasks"])
Member = Annotated[RequestContext, Depends(require_member)]


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal_revision: int
    attempt_id: str


class Delegate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_after: list[str] = Field(default_factory=list, max_length=32)
    submit_after: list[str] = Field(default_factory=list, max_length=32)
    client_message_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=20)
    content: str = Field(min_length=1, max_length=32000)


@router.get("/{task_id}")
async def read_task(task_id: str, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker() as session:
        return describe(*await TaskScope(session, ctx).load(task_id))


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, body: Control, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        task, attempt = await scope.load(task_id)
        if task.goal_revision != body.goal_revision or attempt.id != body.attempt_id:
            raise HTTPException(409)
        await scope.cancel(task, attempt)
        return describe(task, attempt)


@router.post("/{task_id}/delegate")
async def delegate(task_id: str, body: Delegate, ctx: Member, request: Request) -> dict[str, Any]:
    async with db.async_session_maker() as reader:
        snapshot = await load_llm_snapshot(reader, ctx.org_id, request.app.state.encryption_backend)
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        parent, source = await scope.load(task_id)
        if (
            parent.depth >= 3
            or parent.cancelled
            or source.status not in {"queued", "running", "waiting"}
        ):
            raise HTTPException(409)
        try:
            admitted = await scope.execution.admit_user_message(
                conversation_id=parent.conversation_id,
                actor_user_id=ctx.user.id,
                namespace="web",
                source_id=f"delegate:{task_id}:{body.client_message_id}",
                intent=UserMessageIntent(content=body.content),
                snapshot=snapshot,
                route=MessageRoute(agent_id=body.agent_id, instance_policy="new"),
                now=datetime.now(UTC),
            )
        except WorkerQueueFullError as exc:
            raise HTTPException(429) from exc
        except LookupError as exc:
            raise HTTPException(404) from exc
        except (ExecutionConflictError, ValueError) as exc:
            raise HTTPException(409) from exc
        attempt = admitted.attempt
        assert attempt and attempt.task_id
        task, _ = await scope.load(attempt.task_id)
        if admitted.created:
            task.parent_task_id = parent.id
            task.root_task_id = parent.root_task_id
            task.depth = parent.depth + 1
            attempt.queue = "agent"
            from cubeplex.services.orchestration.dependencies import changed, ready

            for keys, gates in (
                (body.start_after, task.start_after),
                (body.submit_after, task.submit_after),
            ):
                for key in keys:
                    dep, _ = await scope.load(key)
                    if dep.root_task_id != parent.root_task_id or dep.id == task.id:
                        raise HTTPException(409)
                    gates[key] = dep.goal_revision
            from sqlalchemy.orm.attributes import flag_modified

            flag_modified(task, "start_after")
            flag_modified(task, "submit_after")
            if not await ready(session, task, task.start_after):
                attempt.status = "blocked"
            await changed(session, task, attempt)
        elif (
            task.parent_task_id != parent.id
            or set(body.start_after) != set(task.start_after)
            or set(body.submit_after) != set(task.submit_after)
        ):
            raise HTTPException(409)
        return describe(task, attempt)


@router.post("/{task_id}/retry")
async def retry_task(task_id: str, body: Control, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        task, attempt = await scope.load(task_id)
        if task.goal_revision != body.goal_revision:
            raise HTTPException(409)
        return describe(task, await scope.retry(task, attempt, body.attempt_id))
