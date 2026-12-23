"""Answer a paused worker only through its original checkpoint and a new delivery."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.models import ConversationExecutionAdmission
from cubeplex.models.conversation_event import ConversationEvent
from cubeplex.models.execution_attempt import ExecutionAttempt, ExecutionDispatch
from cubeplex.services.conversation_execution import (
    ConversationExecutionService,
    ExecutionConflictError,
)
from cubeplex.services.orchestration import limits
from cubeplex.services.orchestration.evidence import permitted
from cubeplex.streams.conversation_events import append_event


async def answer_worker(
    db: AsyncSession,
    *,
    org_id: str,
    workspace_id: str,
    conversation_id: str,
    actor: str,
    attempt_id: str,
    approval_id: str,
    question_id: str,
    version: int,
    answer_id: str,
    answers: dict[str, Any],
) -> str:
    admission = await db.scalar(
        select(ConversationExecutionAdmission)
        .join(ExecutionAttempt)
        .where(
            col(ExecutionAttempt.id) == attempt_id,
            col(ExecutionAttempt.org_id) == org_id,
            col(ExecutionAttempt.workspace_id) == workspace_id,
            col(ExecutionAttempt.conversation_id) == conversation_id,
            col(ConversationExecutionAdmission.actor_user_id) == actor,
        )
    )
    if not admission:
        raise LookupError
    service = ConversationExecutionService(db, org_id=org_id, workspace_id=workspace_id)
    await service.lock_live_admission(admission.id)
    attempt = await db.get(
        ExecutionAttempt, attempt_id, with_for_update=True, populate_existing=True
    )
    assert attempt
    if not await permitted(db, attempt, admission):
        raise LookupError
    if not attempt.is_supervisor:
        from cubeplex.repositories.agent_role import RoleRepository

        roles = RoleRepository(db, org_id=org_id, workspace_id=workspace_id)
        if not (await roles.policy(attempt.agent_id)).permits(actor):
            raise LookupError
    if approval_id != f"{attempt.id}.{version}":
        raise ExecutionConflictError
    payload = {
        "approval_id": approval_id,
        "question_id": question_id,
        "version": version,
        "answer_id": answer_id,
        "answers": answers,
    }
    for event in await db.scalars(
        select(ConversationEvent).where(
            col(ConversationEvent.attempt_id) == attempt.id,
            col(ConversationEvent.event_type) == "approval_resolved",
        )
    ):
        if event.data == payload:
            return attempt.run_id
        if event.data.get("answer_id") == answer_id:
            raise ExecutionConflictError
    pending = await pending_request(db, attempt)
    now = datetime.now(UTC)
    if (
        attempt.status != "waiting"
        or attempt.lease_epoch != version
        or not pending
        or pending["question_id"] != question_id
        or pending["payload"]["kind"] != "ask"
        or attempt.deadline <= now
        or admission.run_finished_at
    ):
        raise ExecutionConflictError
    if "approval_remaining" in attempt.intent:
        key = pending["payload"]["questions"][0]["key"]
        if answers not in ({key: "approve"}, {key: "deny"}):
            raise ExecutionConflictError
    await db.execute(
        update(ExecutionDispatch)
        .where(
            col(ExecutionDispatch.attempt_id) == attempt.id,
            col(ExecutionDispatch.status) == "claimed",
        )
        .values(status="settled")
    )
    if "approval_remaining" in attempt.intent:
        data = dict(attempt.intent)
        remaining = data.pop("approval_remaining")
        if not attempt.intent.get("autonomous"):
            attempt.deadline = now + timedelta(seconds=remaining)
        attempt.intent = data
    if not await limits.requeue(db, attempt, now):
        raise ExecutionConflictError
    db.add(
        ExecutionDispatch(
            org_id=org_id,
            workspace_id=workspace_id,
            attempt_id=attempt.id,
            expected_generation=admission.execution_generation,
            available_at=now,
            created_at=now,
            updated_at=now,
        )
    )
    await append_event(
        db,
        conversation_id,
        event_type="approval_resolved",
        actor_user_id=actor,
        run_id=attempt.run_id,
        session_id=attempt.session_id,
        attempt_id=attempt.id,
        task_id=attempt.task_id,
        instance_id=attempt.instance_id,
        data=payload,
    )
    return attempt.run_id


async def resume_answer(db: AsyncSession, attempt: ExecutionAttempt) -> dict[str, Any] | None:
    event = await db.scalar(
        select(ConversationEvent)
        .where(
            col(ConversationEvent.attempt_id) == attempt.id,
            col(ConversationEvent.event_type) == "approval_resolved",
        )
        .order_by(col(ConversationEvent.durable_seq).desc())
        .limit(1)
    )
    if event and event.data["version"] == attempt.lease_epoch - 1:
        return event.data
    return None


async def pending_request(db: AsyncSession, attempt: ExecutionAttempt) -> dict[str, Any] | None:
    if "external_operation" not in attempt.intent:
        pending: dict[str, Any] | None = await db.scalar(
            text("""
                SELECT pending_request FROM cubepi_threads
                WHERE thread_id=:thread AND run_id=:run FOR UPDATE
            """),
            {"thread": attempt.session_id, "run": attempt.run_id},
        )
        return pending
    # External adapters have no CubeLoop thread. The durable question is their checkpoint.
    event = await db.scalar(
        select(ConversationEvent)
        .where(
            col(ConversationEvent.attempt_id) == attempt.id,
            col(ConversationEvent.event_type) == "approval_requested",
        )
        .order_by(col(ConversationEvent.durable_seq).desc())
        .limit(1)
    )
    if event and event.data["version"] == attempt.lease_epoch:
        return event.data
    return None


async def clear_pending(db: AsyncSession, attempt: ExecutionAttempt, actor: str) -> None:
    # Stop the exact parent and child waits in the cancellation transaction.
    # The attempt lock fences LeasedCheckpointer until commit or rollback.
    for thread, run in [
        (attempt.session_id, attempt.run_id),
        *((child, child) for child in attempt.intent.get("child_calls", {})),
    ]:
        await db.execute(
            text("""
                UPDATE cubepi_threads
                SET extra = extra - '__cubeloop_host_wait', updated_at = now()
                WHERE thread_id = :thread
                  AND extra -> '__cubeloop_host_wait' ->> 'run_id' = :run
            """),
            {"thread": thread, "run": run},
        )
    pending = await pending_request(db, attempt)
    if not pending:
        return
    await db.execute(
        text("""
        UPDATE cubepi_threads SET pending_request=NULL, run_id=NULL, updated_at=now()
        WHERE thread_id=:thread AND run_id=:run
    """),
        {"thread": attempt.session_id, "run": attempt.run_id},
    )
    if attempt.status == "waiting":
        await append_event(
            db,
            attempt.conversation_id,
            event_type="approval_resolved",
            actor_user_id=actor,
            run_id=attempt.run_id,
            session_id=attempt.session_id,
            attempt_id=attempt.id,
            task_id=attempt.task_id,
            instance_id=attempt.instance_id,
            data={
                "approval_id": f"{attempt.id}.{attempt.lease_epoch}",
                "question_id": pending["question_id"],
                "cancelled": True,
            },
        )
