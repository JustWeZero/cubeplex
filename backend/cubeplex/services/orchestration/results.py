"""One immutable, producer-bound envelope per successful attempt."""

import json
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import (
    AgentDelivery,
    AgentMessage,
    AgentResult,
    AgentTask,
    ExecutionAttempt,
    FileOperation,
)
from cubeplex.services.orchestration.dependencies import changed
from cubeplex.services.orchestration.evidence import remember
from cubeplex.services.orchestration.tasks import TaskScope

INLINE_BYTES = 4096


async def authorized_result(
    scope: TaskScope,
    result_id: str,
    reader: AgentTask | None = None,
    *,
    deliveries: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A worker needs an actual delivery in addition to the caller's live access."""
    ctx = scope.ctx
    query = (
        select(AgentResult.task_id)
        .join(AgentTask, col(AgentResult.task_id) == AgentTask.id)
        .where(
            AgentResult.org_id == ctx.org_id,
            AgentResult.workspace_id == ctx.workspace_id,
            AgentResult.id == result_id,
            AgentTask.org_id == ctx.org_id,
            AgentTask.workspace_id == ctx.workspace_id,
            AgentTask.actor_user_id == ctx.user.id,
            AgentTask.result_ref == AgentResult.id,
            AgentTask.attempt_id == AgentResult.attempt_id,
            AgentTask.goal_revision == AgentResult.goal_revision,
        )
    )
    if reader:
        recipient = reader.id
        if reader.follows:
            run = await scope.db.get(ExecutionAttempt, reader.attempt_id)
            if run and run.intent.get("inbox_for"):
                parent, original = await scope.load(reader.follows)
                if (
                    parent.id != run.intent["inbox_for"]
                    or parent.cancelled
                    or parent.goal_revision != run.intent["inbox_revision"]
                    or original.instance_id != run.instance_id
                    or original.status != "completed"
                ):
                    raise HTTPException(404)
                recipient = parent.id
                query = query.where(
                    AgentDelivery.checkpoint_attempt_id == run.intent.get("inbox_batch", run.id)
                )
        # Only the harness can issue result:<attempt>. Public publications use client:<id>.
        query = (
            query.join(AgentMessage, col(AgentMessage.source_task_id) == AgentTask.id)
            .join(AgentDelivery, col(AgentDelivery.message_id) == AgentMessage.id)
            .where(
                AgentTask.conversation_id == reader.conversation_id,
                AgentTask.root_task_id == reader.root_task_id,
                AgentDelivery.org_id == ctx.org_id,
                AgentDelivery.workspace_id == ctx.workspace_id,
                AgentDelivery.recipient_task_id == recipient,
                AgentMessage.org_id == ctx.org_id,
                AgentMessage.workspace_id == ctx.workspace_id,
                AgentMessage.source_revision == AgentResult.goal_revision,
                AgentMessage.kind == "publish",
                AgentMessage.topic == "result",
                col(AgentMessage.client_message_id) == "result:" + col(AgentResult.attempt_id),
                col(AgentMessage.expires_at).is_(None),
            )
        )
    task_id = await scope.db.scalar(query)
    if not task_id:
        raise HTTPException(404)
    task, attempt = await scope.load(task_id)
    if task.cancelled or task.result_ref != result_id or attempt.status != "completed":
        raise HTTPException(404)
    envelope = await scope.db.scalar(
        select(AgentResult.envelope).where(
            AgentResult.org_id == ctx.org_id,
            AgentResult.workspace_id == ctx.workspace_id,
            AgentResult.id == result_id,
            AgentResult.task_id == task.id,
            AgentResult.attempt_id == attempt.id,
            AgentResult.goal_revision == task.goal_revision,
        )
    )
    if not isinstance(envelope, dict):
        raise HTTPException(404)
    if reader:
        message_id = await scope.db.scalar(query.with_only_columns(col(AgentMessage.id)))
        if not message_id:
            raise HTTPException(404)
        await remember(scope.db, reader, [message_id])
        if deliveries is not None:
            deliveries[task.id] = message_id
    return envelope


def output(content: str) -> tuple[str, Any]:
    try:
        data = json.loads(content)
        if isinstance(data, (dict, list)):
            json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
            return "json", data
    except (ValueError, RecursionError):
        pass
    return "text", content


async def store_result(db: AsyncSession, task: AgentTask, a: ExecutionAttempt) -> str:
    files = await db.scalars(
        select(FileOperation)
        .where(
            FileOperation.attempt_id == a.id,
            FileOperation.org_id == task.org_id,
            FileOperation.workspace_id == task.workspace_id,
            col(FileOperation.object_key).is_not(None),
        )
        .order_by(col(FileOperation.created_at), col(FileOperation.id))
    )
    kind, data = output(task.result or "")
    result = AgentResult(
        org_id=task.org_id,
        workspace_id=task.workspace_id,
        task_id=task.id,
        attempt_id=a.id,
        goal_revision=task.goal_revision,
    )
    result.envelope = {
        "result_id": result.id,
        "type": kind,
        "schema_version": "1",
        "producer": {"instance_id": a.instance_id, "attempt_id": a.id},
        "data": data,
        "validation": {"source": "unknown", "status": "unknown"},
        "artifacts": [{"file_id": op.file_id, "version": op.version} for op in files],
    }
    db.add(result)
    task.result_ref = result.id
    event: dict[str, Any] = {"result_ref": result.id}
    if len(json.dumps(result.envelope, ensure_ascii=False).encode()) <= INLINE_BYTES:
        event["result"] = result.envelope
    await changed(db, task, a, **event)
    return json.dumps({"result_ref": result.id, "artifacts": result.envelope["artifacts"]})
