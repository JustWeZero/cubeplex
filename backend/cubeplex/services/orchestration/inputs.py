"""Accept explicit changes to a live autonomous goal under its conversation lock."""

from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select

from cubeplex.models import AgentTask, ConversationExecutionAdmission, ExecutionAttempt
from cubeplex.services.conversation_execution import WorkerQueueFullError
from cubeplex.services.orchestration import limits
from cubeplex.services.orchestration.dependencies import invalidate_waiters
from cubeplex.services.orchestration.tasks import TaskScope, enqueue_attempt


class GoalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    client_message_id: str = Field(min_length=1, max_length=128)
    goal_revision: int = Field(ge=1)
    attempt_id: str | None = None
    kind: Literal["supplement", "change_goal"]
    content: str = Field(min_length=1, max_length=32000)


async def apply_input(
    scope: TaskScope, task: AgentTask, old: ExecutionAttempt, body: GoalInput
) -> ExecutionAttempt:
    if not old.autonomous or task.parent_task_id or task.root_task_id != task.id:
        raise HTTPException(409, "Select an autonomous root task")
    key = f"{task.id}:{body.client_message_id}"
    digest = sha256(body.model_dump_json().encode()).hexdigest()
    receipt = await scope.db.scalar(
        select(ConversationExecutionAdmission).where(
            ConversationExecutionAdmission.org_id == task.org_id,
            ConversationExecutionAdmission.workspace_id == task.workspace_id,
            ConversationExecutionAdmission.actor_user_id == task.actor_user_id,
            ConversationExecutionAdmission.conversation_id == task.conversation_id,
            ConversationExecutionAdmission.source_kind == "goal_input",
            ConversationExecutionAdmission.source_id == key,
        )
    )
    if receipt:
        if receipt.request_fingerprint != digest:
            raise HTTPException(409, "Input ID already used")
        return old
    previous = await scope.db.get(ConversationExecutionAdmission, old.admission_id)
    if (
        not previous
        or previous.run_stop_requested_at
        or task.cancelled
        or task.goal_revision != body.goal_revision
        or body.attempt_id not in (None, old.id)
        or not (
            old.status in {"queued", "running", "waiting"}
            or (old.status == "completed" and old.awaiting_result)
        )
    ):
        raise HTTPException(409, "Goal is no longer current")

    now = datetime.now(UTC)
    if (old.status == "waiting" and old.deadline <= now) or await limits.remaining(
        scope.db, old, now
    ) <= 0:
        raise HTTPException(409, "Goal expired")
    if old.status != "completed":
        await scope.execution.stop_run(
            conversation_id=task.conversation_id,
            run_id=old.run_id,
            actor_user_id=task.actor_user_id,
            now=now,
        )
    intent = old.intent.copy()
    for field in ("receipt", "child_failure", "retry_of", "revision_of"):
        intent.pop(field, None)
    if body.kind == "change_goal":
        intent.pop("awaited_task_ids", None)
        intent.pop("managed_inputs", None)
        await invalidate_waiters(scope.db, task)
        await scope.cancel_children(task)
        task.goal_revision += 1
        await scope.execution.stop_ineligible_readers(task.conversation_id, now)
        intent["content"] = body.content
    else:
        intent["content"] = f"{intent['content']}\n{body.content}"
    if body.kind == "change_goal":
        try:
            await scope.execution.check_worker_capacity()
        except WorkerQueueFullError as exc:
            raise HTTPException(429) from exc
    return await enqueue_attempt(
        scope.db, task, old, previous, intent, "goal_input", key, fingerprint=digest
    )
