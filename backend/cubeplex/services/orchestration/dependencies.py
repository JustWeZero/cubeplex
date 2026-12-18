"""Release start and submission gates while holding the conversation lock."""

from datetime import UTC, datetime, timedelta
from typing import Any

import msgpack
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.config import worker_timeout_seconds
from cubeplex.models import (
    AgentTask,
    ConversationExecutionAdmission,
    ExecutionAttempt,
    ExecutionDispatch,
)
from cubeplex.repositories.agent_access import attempt_permits
from cubeplex.services.orchestration.evidence import permitted
from cubeplex.services.orchestration.inbox import deliver, publish, visible
from cubeplex.streams.conversation_events import append_event


async def changed(db: AsyncSession, task: AgentTask, a: ExecutionAttempt, **extra: Any) -> None:
    await db.flush()
    await append_event(
        db,
        task.conversation_id,
        event_type="task_updated",
        actor_user_id=task.actor_user_id,
        task_id=task.id,
        attempt_id=a.id,
        session_id=a.session_id,
        run_id=a.run_id,
        instance_id=a.instance_id,
        data={"status": a.status, "goal_revision": task.goal_revision, **extra},
    )


async def finish_root(db: AsyncSession, attempt: ExecutionAttempt) -> None:
    if not attempt.autonomous or not attempt.task_id:
        return
    task = await db.get(AgentTask, attempt.task_id)
    if not task or task.parent_task_id or task.attempt_id != attempt.id:
        return
    if not task.cancelled and (
        attempt.awaiting_result or attempt.status not in {"completed", "failed", "cancelled"}
    ):
        return
    from cubeplex.models.conversation_event import ConversationEvent

    # All terminal writers already hold the conversation lock.
    if await db.scalar(
        select(ConversationEvent.id).where(
            ConversationEvent.conversation_id == task.conversation_id,
            ConversationEvent.task_id == task.id,
            ConversationEvent.event_type == "execution_finished",
        )
    ):
        return
    delivery = attempt.intent.get("delivery", {})
    status = "cancelled" if task.cancelled else attempt.status
    data: dict[str, Any] = {
        "status": status,
        "schema_version": 1,
        "goal_revision": task.goal_revision,
        "business_status": "stopped"
        if status == "cancelled"
        else delivery.get("business_status", status),
        "unmet_requirements": delivery.get("unmet_requirements", []),
        "stats": {
            "workers": len(delivery.get("agents", [])),
            "sources": len(delivery.get("sources", [])),
            "artifacts": len(delivery.get("artifacts", [])),
        },
    }
    if task.result_ref and delivery and not task.cancelled:
        data.update(result_ref=task.result_ref, final_result_ref=task.result_ref)
    await append_event(
        db,
        task.conversation_id,
        event_type="execution_finished",
        actor_user_id=task.actor_user_id,
        task_id=task.id,
        attempt_id=attempt.id,
        session_id=attempt.session_id,
        run_id=attempt.run_id,
        instance_id=attempt.instance_id,
        data=data,
    )


async def invalidate_waiters(db: AsyncSession, source: AgentTask) -> None:
    """A cancelled or replaced revision can never supply its promised result."""
    rows = await db.execute(
        select(AgentTask, ExecutionAttempt, ConversationExecutionAdmission, ExecutionDispatch)
        .join(ExecutionAttempt, col(AgentTask.attempt_id) == ExecutionAttempt.id)
        .join(
            ConversationExecutionAdmission,
            col(ExecutionAttempt.admission_id) == ConversationExecutionAdmission.id,
        )
        .join(ExecutionDispatch, col(ExecutionDispatch.attempt_id) == ExecutionAttempt.id)
        .where(
            AgentTask.org_id == source.org_id,
            AgentTask.workspace_id == source.workspace_id,
            AgentTask.conversation_id == source.conversation_id,
            AgentTask.actor_user_id == source.actor_user_id,
            col(ExecutionAttempt.status).in_(("blocked", "preparing")),
            col(ExecutionDispatch.status).in_(("pending", "claimed")),
        )
    )
    for task, run, admission, dispatch in rows:
        if source.id not in task.start_after and source.id not in task.submit_after:
            continue
        run.status = "failed"
        dispatch.status = "expired"
        admission.run_finished_at = admission.run_terminal_at = datetime.now(UTC)
        admission.run_terminal_status = "failed"
        await changed(db, task, run)
        if run.intent.get("supervisor_step"):
            await invalidate_waiters(db, task)


async def ready(db: AsyncSession, task: AgentTask, gates: dict[str, int]) -> bool:
    if not gates:
        return True
    rows = await db.scalars(
        select(AgentTask)
        .join(ExecutionAttempt, col(AgentTask.attempt_id) == ExecutionAttempt.id)
        .where(
            AgentTask.conversation_id == task.conversation_id,
            AgentTask.actor_user_id == task.actor_user_id,
            col(AgentTask.id).in_(gates),
            ExecutionAttempt.status == "completed",
            attempt_permits(task.org_id, task.workspace_id, task.actor_user_id),
        )
    )
    found = 0
    for source in rows:
        if source.cancelled or source.goal_revision != gates[source.id]:
            return False
        found += 1
    return found == len(gates)


async def publish_result(db: AsyncSession, task: AgentTask, attempt: ExecutionAttempt) -> None:
    from cubeplex.services.orchestration.results import store_result

    if task.result_ref or not await visible(db, task, task.id):
        return
    reference = await store_result(db, task, attempt)
    message = await publish(
        db,
        task,
        attempt,
        kind="publish",
        topic="result",
        key=f"result:{attempt.id}",
        content=reference,
    )
    if task.parent_task_id:
        await deliver(db, task, message, task.parent_task_id)
    downstream = await db.scalars(
        select(AgentTask).where(
            AgentTask.conversation_id == task.conversation_id,
            AgentTask.root_task_id == task.root_task_id,
        )
    )
    for consumer in downstream:
        if task.id in consumer.start_after or task.id in consumer.submit_after:
            await deliver(db, task, message, consumer.id)


async def complete(db: AsyncSession, attempt: ExecutionAttempt) -> None:
    if not attempt.task_id:
        return
    task = await db.get(AgentTask, attempt.task_id)
    if not task or task.attempt_id != attempt.id or task.cancelled:
        attempt.status = "cancelled"
        return
    payload = await db.scalar(
        text("""
         SELECT payload FROM cubepi_messages WHERE thread_id=:thread AND run_id=:run
         AND role='assistant' ORDER BY seq DESC LIMIT 1
    """),
        {"thread": attempt.session_id, "run": attempt.run_id},
    )
    if payload:
        content = msgpack.unpackb(bytes(payload), raw=False).get("content", [])
        task.result = (
            content
            if isinstance(content, str)
            else "\n".join(part["text"] for part in content if part.get("type") == "text")
        )
    if attempt.intent.get("supervisor_step") and task.submit_after:
        failed_gate = await db.scalar(
            select(AgentTask.id)
            .join(ExecutionAttempt, col(AgentTask.attempt_id) == ExecutionAttempt.id)
            .where(
                AgentTask.root_task_id == task.root_task_id,
                col(AgentTask.id).in_(task.submit_after),
                col(ExecutionAttempt.status).in_(("failed", "cancelled")),
            )
        )
        if failed_gate:
            from cubeplex.services.orchestration.wake import resume_failure

            attempt.status = "failed"
            task.result = None
            await changed(db, task, attempt)
            await resume_failure(db, task.id)
            return
    if not await ready(db, task, task.submit_after):
        attempt.status = "preparing"
        return
    await db.flush()
    if attempt.autonomous:
        from cubeplex.services.orchestration.results import finalize

        if not await finalize(db, task, attempt):
            return
    await publish_result(db, task, attempt)
    pending = list(
        (
            await db.execute(
                select(AgentTask, ExecutionAttempt)
                .join(ExecutionAttempt, col(AgentTask.attempt_id) == ExecutionAttempt.id)
                .where(
                    AgentTask.conversation_id == task.conversation_id,
                    AgentTask.actor_user_id == task.actor_user_id,
                    col(ExecutionAttempt.status).in_(("blocked", "preparing")),
                )
            )
        ).all()
    )
    # Edges point to older tasks only. A single completion can release a chain.
    released = {task.id}
    while released:
        following: set[str] = set()
        for child, run in pending:
            start = run.status == "blocked"
            gates = child.start_after if start else child.submit_after
            if run.status not in {"blocked", "preparing"} or not released.intersection(gates):
                continue
            if not child.cancelled and await ready(db, child, gates):
                run.status = "queued" if start else "completed"
                if start:
                    now = datetime.now(UTC)
                    if run.intent.get("autonomous"):
                        run.intent = {**run.intent, "since": now.timestamp()}
                    run.deadline = now + timedelta(seconds=worker_timeout_seconds("attempt"))
                else:
                    admission = await db.get(ConversationExecutionAdmission, run.admission_id)
                    if not admission or not await permitted(db, run, admission):
                        run.status = "cancelled"
                        await changed(db, child, run)
                        continue
                    await publish_result(db, child, run)
                    following.add(child.id)
                if start or not child.result_ref:
                    await changed(db, child, run)
        released = following
