"""Member controls for durable agent tasks."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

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
from cubeplex.services.orchestration.inbox import inbox, publish, subscribe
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


class Subscription(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_task_id: str
    topic: str | None = Field(None, min_length=1, max_length=96)
    after: int = Field(default=0, ge=0)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_message_id: str = Field(min_length=1, max_length=128)
    content: str = Field(min_length=1, max_length=32000)
    expires_at: AwareDatetime | None = None


class Publication(Message):
    topic: str = Field(min_length=1, max_length=96)


class DirectRequest(Message):
    recipient_task_id: str = Field(min_length=1, max_length=20)


class Reply(Message):
    request_id: str = Field(min_length=1, max_length=20)


@router.post("/{task_id}/subscribe")
async def subscribe_task(task_id: str, body: Subscription, ctx: Member) -> dict[str, str]:
    async with db.async_session_maker.begin() as session:
        key = await subscribe(
            TaskScope(session, ctx), task_id, body.source_task_id, body.topic or "", body.after
        )
        return {"subscription_id": key}


async def send(task_id: str, body: Message, ctx: RequestContext, kind: str) -> dict[str, str]:
    from cubeplex.config import multi_agent_enabled

    if not multi_agent_enabled(ctx.workspace_id):
        raise HTTPException(409)
    async with db.async_session_maker.begin() as session:
        source, attempt = await TaskScope(session, ctx).load(task_id)
        msg = await publish(
            session,
            source,
            attempt,
            kind=kind,
            key=body.client_message_id,
            content=body.content,
            expires_at=body.expires_at,
            topic=body.topic if isinstance(body, Publication) else "",
            recipient=body.recipient_task_id if isinstance(body, DirectRequest) else None,
            request_id=body.request_id if isinstance(body, Reply) else None,
        )
        return {"message_id": msg.id, "sequence": str(msg.sequence)}


@router.post("/{task_id}/publish")
async def publish_message(task_id: str, body: Publication, ctx: Member) -> dict[str, str]:
    return await send(task_id, body, ctx, "publish")


@router.post("/{task_id}/request")
async def request_reply(task_id: str, body: DirectRequest, ctx: Member) -> dict[str, str]:
    return await send(task_id, body, ctx, "request")


@router.post("/{task_id}/reply")
async def reply(task_id: str, body: Reply, ctx: Member) -> dict[str, str]:
    return await send(task_id, body, ctx, "reply")


@router.get("/{task_id}/messages")
async def read_messages(task_id: str, ctx: Member, after: int = 0) -> list[dict[str, Any]]:
    async with db.async_session_maker() as session:
        task, _ = await TaskScope(session, ctx).load(task_id)
        return await inbox(session, task, after)
