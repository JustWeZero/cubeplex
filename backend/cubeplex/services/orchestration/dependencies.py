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
from cubeplex.repositories.agent_role import RoleRepository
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


async def ready(db: AsyncSession, task: AgentTask, gates: dict[str, int]) -> bool:
    if not gates:
        return True
    rows = await db.execute(
        select(AgentTask, ExecutionAttempt)
        .join(ExecutionAttempt, col(AgentTask.attempt_id) == ExecutionAttempt.id)
        .where(
            AgentTask.conversation_id == task.conversation_id,
            AgentTask.actor_user_id == task.actor_user_id,
            col(AgentTask.id).in_(gates),
            ExecutionAttempt.status == "completed",
        )
    )
    roles = RoleRepository(db, org_id=task.org_id, workspace_id=task.workspace_id)
    found = 0
    for source, attempt in rows:
        if source.cancelled or source.goal_revision != gates[source.id]:
            return False
        if attempt.agent_id != "supervisor" and not (await roles.policy(attempt.agent_id)).permits(
            task.actor_user_id
        ):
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
    if not await ready(db, task, task.submit_after):
        attempt.status = "preparing"
        return
    await db.flush()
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
                    run.deadline = datetime.now(UTC) + timedelta(
                        seconds=worker_timeout_seconds("attempt")
                    )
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
