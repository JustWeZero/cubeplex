"""Member controls for durable agent tasks."""

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from cubeplex import db
from cubeplex.api.routes.v1.a2a import router as inbound_router
from cubeplex.api.schemas.orchestration import (
    QUEUE_ERRORS,
    READ_ERRORS,
    WRITE_ERRORS,
    ExternalOperationOut,
    InboxMessage,
    MessageReceipt,
    ResultNotice,
    SubscriptionReceipt,
    TaskOut,
)
from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import require_member
from cubeplex.llm.snapshot import load_llm_snapshot
from cubeplex.services.agent_adapters import dify
from cubeplex.services.agent_adapters.confirmation import Confirmation, confirm, summary
from cubeplex.services.agent_adapters.reconciliation import Check, reconcile, verification
from cubeplex.services.agent_adapters.registry import ExternalRequest, Operations, admit
from cubeplex.services.orchestration.delegation import Delegate, handoff
from cubeplex.services.orchestration.inbox import inbox, publish, subscribe
from cubeplex.services.orchestration.inputs import GoalInput, apply_input
from cubeplex.services.orchestration.tasks import TaskScope
from cubeplex.streams.task_history import timeline

router = APIRouter(prefix="/ws/{workspace_id}/tasks", tags=["tasks"])
router.include_router(inbound_router)
Member = Annotated[RequestContext, Depends(require_member)]


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal_revision: int
    attempt_id: str


@router.get("/{task_id}", response_model=TaskOut, responses=READ_ERRORS)
async def read_task(task_id: str, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker() as session:
        scope = TaskScope(session, ctx)
        return await scope.project(*await scope.load(task_id))


@router.post("/{task_id}/inputs", response_model=TaskOut, responses=QUEUE_ERRORS)
async def goal_input(task_id: str, body: GoalInput, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        task, attempt = await scope.load(task_id)
        current = await apply_input(scope, task, attempt, body)
        return await scope.project(task, current)


@router.post("/{task_id}/cancel", response_model=TaskOut, responses=WRITE_ERRORS)
async def cancel_task(task_id: str, body: Control, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        task, attempt = await scope.load(task_id)
        if task.goal_revision != body.goal_revision or attempt.id != body.attempt_id:
            raise HTTPException(409)
        await scope.cancel(task, attempt)
        return await scope.project(task, attempt)


class JobControl(Control):
    approval: str | None = Field(default=None, max_length=128)
    local_only: bool = False


@router.post("/{task_id}/jobs/{job_id}/cancel", responses=WRITE_ERRORS)
async def cancel_tool_job(
    task_id: str, job_id: str, body: JobControl, ctx: Member, request: Request
) -> dict[str, Any]:
    from cubeplex.services.tool_job_cancel import cancel_job

    async with db.async_session_maker.begin() as session:
        task, attempt = await TaskScope(session, ctx).load(task_id)
        if task.goal_revision != body.goal_revision or attempt.id != body.attempt_id:
            raise HTTPException(409)
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            return await cancel_job(
                attempt,
                ctx.user.id,
                job_id,
                request.app.state.encryption_backend,
                http,
                request.app.state.redis,
                approval=body.approval,
                local_only=body.local_only,
            )
    except (PermissionError, ValueError, LookupError) as exc:
        raise HTTPException(404) from exc


@router.post("/{task_id}/delegate", response_model=TaskOut, responses=QUEUE_ERRORS)
async def delegate(task_id: str, body: Delegate, ctx: Member, request: Request) -> dict[str, Any]:
    async with db.async_session_maker() as reader:
        snapshot = await load_llm_snapshot(reader, ctx.org_id, request.app.state.encryption_backend)
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        return await handoff(scope, task_id, body, snapshot)


@router.post("/{task_id}/external", response_model=TaskOut, responses=QUEUE_ERRORS)
async def external(
    task_id: str, body: ExternalRequest, ctx: Member, request: Request
) -> dict[str, Any]:
    async with db.async_session_maker() as reader:
        snapshot = await load_llm_snapshot(reader, ctx.org_id, request.app.state.encryption_backend)
    async with db.async_session_maker.begin() as session:
        return await admit(TaskScope(session, ctx), task_id, body, snapshot)


@router.get(
    "/{task_id}/external",
    response_model=ExternalOperationOut,
    response_model_exclude_unset=True,
    responses=READ_ERRORS,
)
async def external_status(task_id: str, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker() as session:
        scope = TaskScope(session, ctx)
        task, attempt = await scope.load(task_id)
        op = await Operations(session, org_id=ctx.org_id, workspace_id=ctx.workspace_id).lookup(
            task_id
        )
        if not op:
            raise HTTPException(404)
        evidence: dict[str, Any] = {
            "operation_id": op.id,
            "target": op.target,
            "state": op.state,
            "remote_id_received": op.remote_id is not None,
        }
        for key in ("workflow_events", "input_sources", "attachment_delivery"):
            if key in (op.delivery or {}):
                evidence[key] = (op.delivery or {})[key]
        evidence.update(verification(op))
        if evidence.get("verification") == "automatic" and (
            task.cancelled or attempt.status not in {"failed", "reconciling"}
        ):
            evidence["verification"] = "manual"
        if op.state in ("target_changed", "needs_input"):
            evidence.update(await summary(scope, attempt, op))
        elif op.state == "unsupported_file":
            evidence.update(
                state="denied",
                reason="attachment_unsupported",
                missing={
                    "attachment": {
                        "description": "Provide supported input or paste the needed text."
                    }
                },
            )
        elif op.state in ("dify_binding", "dify_credentials", "a2a_unsupported"):
            evidence.update(state="denied", reason=op.state)
        elif op.state == "dify_file" or op.state in dify.REASONS.values():
            evidence.update(state="rejected", reason=op.state)
        return evidence


@router.post(
    "/{task_id}/reconcile",
    response_model=ExternalOperationOut,
    response_model_exclude_unset=True,
    responses=WRITE_ERRORS,
)
async def verify_external(task_id: str, body: Check, ctx: Member) -> dict[str, Any]:
    await reconcile(ctx, task_id, body)
    return await external_status(task_id, ctx)


@router.post("/{task_id}/confirm-target", response_model=TaskOut, responses=WRITE_ERRORS)
async def confirm_target(task_id: str, body: Confirmation, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker.begin() as session:
        return await confirm(TaskScope(session, ctx), task_id, body)


@router.post("/{task_id}/retry", response_model=TaskOut, responses=QUEUE_ERRORS)
async def retry_task(task_id: str, body: Control, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        task, attempt = await scope.load(task_id)
        if task.goal_revision != body.goal_revision:
            raise HTTPException(409)
        return await scope.project(
            task, await scope.restart(task, attempt, body.attempt_id, body.goal_revision)
        )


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


@router.post("/{task_id}/subscribe", response_model=SubscriptionReceipt, responses=READ_ERRORS)
async def subscribe_task(task_id: str, body: Subscription, ctx: Member) -> dict[str, str]:
    """Subscribe and backfill authorized publications after the supplied sequence.

    After subscribing, reread the inbox from this subscription's after value (default zero).
    Backfilled publications may precede the previous page cursor. Deduplicate by message_id.
    """
    async with db.async_session_maker.begin() as session:
        key = await subscribe(
            TaskScope(session, ctx), task_id, body.source_task_id, body.topic or "", body.after
        )
        return {"subscription_id": key}


async def send(task_id: str, body: Message, ctx: RequestContext, kind: str) -> dict[str, str]:
    async with db.async_session_maker.begin() as session:
        source, attempt = await TaskScope(session, ctx).load(task_id)
        msg = await publish(
            session,
            source,
            attempt,
            kind=kind,
            key=f"client:{body.client_message_id}",
            content=body.content,
            expires_at=body.expires_at,
            topic=body.topic if isinstance(body, Publication) else "",
            recipient=body.recipient_task_id if isinstance(body, DirectRequest) else None,
            request_id=body.request_id if isinstance(body, Reply) else None,
        )
        return {"message_id": msg.id, "sequence": str(msg.sequence)}


@router.post("/{task_id}/publish", response_model=MessageReceipt, responses=WRITE_ERRORS)
async def publish_message(task_id: str, body: Publication, ctx: Member) -> dict[str, str]:
    return await send(task_id, body, ctx, "publish")


@router.post("/{task_id}/request", response_model=MessageReceipt, responses=WRITE_ERRORS)
async def request_reply(task_id: str, body: DirectRequest, ctx: Member) -> dict[str, str]:
    return await send(task_id, body, ctx, "request")


@router.post("/{task_id}/reply", response_model=MessageReceipt, responses=WRITE_ERRORS)
async def reply(task_id: str, body: Reply, ctx: Member) -> dict[str, str]:
    return await send(task_id, body, ctx, "reply")


@router.get(
    "/{task_id}/messages",
    response_model=list[ResultNotice | InboxMessage],
    responses=READ_ERRORS,
)
async def read_messages(task_id: str, ctx: Member, after: int = 0) -> list[dict[str, Any]]:
    """Read up to 100 visible messages strictly after a publication sequence.

    Use the last sequence as after for the next page. After subscribing, restart from the
    subscription's after value (default zero) and deduplicate by message_id. An older publication
    can arrive behind a saved cursor.
    """
    async with db.async_session_maker() as session:
        task, _ = await TaskScope(session, ctx).load(task_id)
        return await inbox(session, task, after)


class Revision(Control):
    content: str = Field(min_length=1, max_length=32000)


@router.post("/{task_id}/revise", response_model=TaskOut, responses=QUEUE_ERRORS)
async def revise_task(task_id: str, body: Revision, ctx: Member) -> dict[str, Any]:
    async with db.async_session_maker.begin() as session:
        scope = TaskScope(session, ctx)
        task, attempt = await scope.load(task_id)
        current = await scope.restart(
            task, attempt, body.attempt_id, body.goal_revision, body.content
        )
        return await scope.project(task, current)


Cursor = Annotated[str, Query(pattern=r"^(0|[1-9][0-9]{0,18})$")]


@router.get("/{task_id}/timeline")
async def task_timeline(
    task_id: str,
    ctx: Member,
    response: Response,
    after: Cursor = "0",
    through: Cursor | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    return await timeline(ctx, task_id, int(after), int(through) if through else None, limit)


@router.get("/{task_id}/replay")
async def replay_task(
    task_id: str,
    ctx: Member,
    response: Response,
    at: Cursor | None = None,
    include_candidates: bool = False,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    return await timeline(
        ctx, task_id, 0, int(at) if at else None, None, include_candidates=include_candidates
    )
