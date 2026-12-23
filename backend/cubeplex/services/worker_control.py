"""Direct worker wake-ups are hints. The admission and steering queue decide what to do."""

import asyncio

from loguru import logger
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.config import config
from cubeplex.models import ConversationExecutionAdmission
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.repositories.agent_access import attempt_permits
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.repositories.steering_message import SteeringMessageRepository
from cubeplex.services.conversation_execution import (
    ConversationExecutionService,
    ExecutionConflictError,
)


async def steer_worker(
    db: AsyncSession,
    *,
    org_id: str,
    workspace_id: str,
    actor: str,
    conversation_id: str,
    run_id: str,
    steer_id: str,
    content: str,
) -> tuple[str, bool]:
    admission = await db.scalar(
        select(ConversationExecutionAdmission)
        .join(ExecutionAttempt)
        .where(
            col(ExecutionAttempt.org_id) == org_id,
            col(ExecutionAttempt.workspace_id) == workspace_id,
            col(ExecutionAttempt.run_id) == run_id,
            col(ExecutionAttempt.conversation_id) == conversation_id,
            col(ConversationExecutionAdmission.actor_user_id) == actor,
            attempt_permits(org_id, workspace_id, actor),
        )
    )
    if not admission:
        raise LookupError
    service = ConversationExecutionService(db, org_id=org_id, workspace_id=workspace_id)
    await service.lock_live_admission(admission.id)
    attempt = await db.scalar(
        select(ExecutionAttempt)
        .where(
            col(ExecutionAttempt.admission_id) == admission.id,
            col(ExecutionAttempt.run_id) == run_id,
        )
        .with_for_update()
    )
    if not attempt or not (
        attempt.status == "running"
        or (
            attempt.wait_kind == "tool_jobs"
            and (
                attempt.status == "waiting"
                or (attempt.status == "queued" and attempt.resume_pending)
            )
        )
    ):
        raise ExecutionConflictError
    from cubeplex.services.orchestration.evidence import permitted

    if not await permitted(db, attempt, admission):
        raise LookupError
    if not attempt.is_supervisor:
        from cubeplex.repositories.agent_role import RoleRepository

        roles = RoleRepository(db, org_id=org_id, workspace_id=workspace_id)
        if not (await roles.policy(attempt.agent_id)).permits(actor):
            raise LookupError
    row, _ = await SteeringMessageRepository(db, org_id=org_id, workspace_id=workspace_id).enqueue(
        conversation_id=conversation_id,
        run_id=run_id,
        client_steer_id=steer_id,
        content=content,
        sender_user_id=actor,
        sender_display_name=None,
        hitl_question_id=None,
        execution_generation=admission.execution_generation,
    )
    if row.run_id != run_id:
        raise ExecutionConflictError
    queued = await ExecutionAttemptRepository(db).wake_jobs(attempt, admission)
    if attempt.status == "waiting" and row.state == "queued" and not queued:
        raise ExecutionConflictError
    return str(row.state), queued


DISPATCH_WAKE = "dispatch"


def channel(run_id: str) -> str:
    return f"{config.get('redis.key_prefix')}:worker:wake:{run_id}"


async def notify_worker(run_id: str) -> None:
    try:
        async with asyncio.timeout(0.5), Redis.from_url(config.get("redis.url")) as client:
            await client.publish(channel(run_id), "check")
    except Exception:
        logger.warning("Worker wakeup deferred for run {}", run_id)


async def listen(run_id: str, wakeup: asyncio.Event) -> None:
    try:
        async with Redis.from_url(config.get("redis.url")) as client, client.pubsub() as sub:
            await sub.subscribe(channel(run_id))
            async for msg in sub.listen():
                if msg["type"] == "message":
                    wakeup.set()
    except Exception:
        logger.warning("Polling durable controls for run {}", run_id)
