"""One immutable, producer-bound envelope per successful attempt."""

import json
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select as sql_select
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
    partial = attempt.intent.get("delivery", {}).get("business_status") == "partial"
    if (
        task.cancelled
        or task.result_ref != result_id
        or (attempt.status != "completed" and (reader or not partial))
    ):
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
        owner = await scope.db.get(ExecutionAttempt, reader.attempt_id)
        if owner and owner.autonomous:
            from cubeplex.services.orchestration.limits import record_evidence

            record_evidence(owner, envelope)
        if deliveries is not None:
            deliveries[task.id] = message_id
    return envelope


async def public_answer(db: AsyncSession, task: AgentTask, answer: str) -> str:
    # A voucher may itself be a UUID. Remove only actual internal identifiers for this goal.
    rows = await db.execute(
        sql_select(
            col(AgentTask.id),
            col(AgentTask.result_ref),
            col(ExecutionAttempt.id),
            col(ExecutionAttempt.run_id),
            col(ExecutionAttempt.session_id),
            col(ExecutionAttempt.instance_id),
        )
        .join(ExecutionAttempt, col(AgentTask.id) == ExecutionAttempt.task_id)
        .where(
            col(AgentTask.root_task_id) == task.id,
            col(AgentTask.conversation_id) == task.conversation_id,
            col(AgentTask.actor_user_id) == task.actor_user_id,
        )
    )
    for token in {value for row in rows for value in row if value}:
        answer = answer.replace(token, "")
    return answer.strip()


async def finalize(db: AsyncSession, task: AgentTask, a: ExecutionAttempt) -> bool:
    rows = await db.execute(
        select(AgentTask, ExecutionAttempt)
        .join(ExecutionAttempt, col(AgentTask.attempt_id) == ExecutionAttempt.id)
        .where(
            AgentTask.parent_task_id == task.id,
            AgentTask.root_task_id == task.id,
            AgentTask.conversation_id == task.conversation_id,
            AgentTask.actor_user_id == task.actor_user_id,
            col(ExecutionAttempt.intent)["supervisor_step"]["revision"].as_integer()
            == task.goal_revision,
        )
        .order_by(col(AgentTask.created_at), col(AgentTask.id))
    )
    direct = a.intent.get("deliver_original")
    gaps: dict[str, str] = {}
    replaced: set[str] = set()
    sources: list[str] = []
    artifacts: list[dict[str, Any]] = []
    agents: set[str] = set()
    children = rows.all()
    for child, run in children:
        step = run.intent["supervisor_step"]
        result = await db.get(AgentResult, child.result_ref) if child.result_ref else None
        if (
            not result
            or child.cancelled
            or run.status != "completed"
            or result.attempt_id != run.id
            or result.goal_revision != child.goal_revision
            or not ((child.result or "").strip() or result.envelope["artifacts"])
        ):
            if step["required"]:
                gaps[child.id] = step["reason"] or run.intent["content"]
            continue
        if replacement := step.get("replaces"):
            replaced.add(replacement)
        agents.add(run.agent_id)
        if direct and result.id != direct:
            continue
        sources.append(result.id)
        artifacts.extend(result.envelope["artifacts"])
        if direct:
            task.result = child.result
    missing = [reason for key, reason in gaps.items() if key not in replaced]
    if not direct and task.result:
        task.result = await public_answer(db, task, task.result)
    if direct and not sources:
        missing.append("Original unavailable")
    failed = not sources and (bool(children) or not (task.result or "").strip())
    status = "failed" if failed else "partial" if missing else "completed"
    a.intent = {
        **a.intent,
        "delivery": {
            "unmet_requirements": missing,
            "business_status": status,
            "sources": sources,
            "artifacts": artifacts,
            "agents": sorted(agents),
        },
    }
    if status == "completed":
        return True
    a.status = "failed"
    if failed:
        task.result = None
        await changed(db, task, a)
    else:
        await store_result(db, task, a)
    return False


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
            ~col(FileOperation.call_key).startswith("upload:"),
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
    if delivery := a.intent.get("delivery"):
        result.envelope["sources"] = delivery["sources"]
        result.envelope["unmet_requirements"] = delivery["unmet_requirements"]
        result.envelope["artifacts"].extend(delivery["artifacts"])
        if a.intent.get("deliver_original"):
            result.envelope["original"] = task.result
    db.add(result)
    task.result_ref = result.id
    event: dict[str, Any] = {"result_ref": result.id}
    if len(json.dumps(result.envelope, ensure_ascii=False).encode()) <= INLINE_BYTES:
        event["result"] = result.envelope
    await changed(db, task, a, **event)
    return json.dumps({"result_ref": result.id, "artifacts": result.envelope["artifacts"]})
