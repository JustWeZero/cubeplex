"""Keep only the delivery identities actually read during this execution attempt."""

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import (
    AgentDelivery,
    AgentMessage,
    AgentTask,
    ConversationExecutionAdmission,
    ExecutionAttempt,
)
from cubeplex.repositories.agent_access import attempt_permits


async def remember(db: AsyncSession, reader: AgentTask, message_ids: list[str]) -> None:
    """The caller holds the worker lease and conversation lock through the read."""
    if not message_ids:
        return
    attempt = await db.get(ExecutionAttempt, reader.attempt_id)
    if not attempt or attempt.task_id != reader.id:
        raise PermissionError("Reader is no longer current")
    seen = set(attempt.intent.get("read_messages", []))
    if not seen.issuperset(message_ids):
        attempt.intent = {**attempt.intent, "read_messages": sorted(seen.union(message_ids))}


async def permitted(
    db: AsyncSession, attempt: ExecutionAttempt, admission: ConversationExecutionAdmission
) -> bool:
    assistant = attempt.intent.get("superagent_id")
    if assistant or attempt.intent.get("role_kind") == "external":
        from cubeplex.repositories.agent_role import RoleRepository

        roles = RoleRepository(db, org_id=attempt.org_id, workspace_id=attempt.workspace_id)
        if assistant and not (await roles.policy(assistant)).permits(admission.actor_user_id):
            return False
        if not attempt.is_supervisor and not (await roles.policy(attempt.agent_id)).permits(
            admission.actor_user_id
        ):
            return False
    ids = attempt.intent.get("read_messages")
    step = attempt.intent.get("supervisor_step")
    if step and step["deliveries"]:
        if not await _permitted_messages(
            db, attempt, admission, attempt.intent["supervisor_root_id"], step["deliveries"]
        ):
            return False
    if not ids:
        return True
    actor = admission.actor_user_id
    recipient = attempt.intent.get("inbox_for", attempt.task_id)
    if not attempt.is_supervisor:
        from cubeplex.services.orchestration.wake import can_read

        if not await can_read(db, attempt, actor):
            return False
    if not recipient:
        return False
    return await _permitted_messages(db, attempt, admission, recipient, ids)


async def _permitted_messages(
    db: AsyncSession,
    attempt: ExecutionAttempt,
    admission: ConversationExecutionAdmission,
    recipient: str,
    ids: list[str],
) -> bool:
    actor = admission.actor_user_id
    org, ws = attempt.org_id, attempt.workspace_id
    # Recheck the original publication without loading its body or result envelope.
    query = (
        select(AgentMessage.id, attempt_permits(org, ws, actor))
        .select_from(AgentMessage)
        .join(AgentDelivery, col(AgentDelivery.message_id) == col(AgentMessage.id))
        .join(AgentTask, col(AgentMessage.source_task_id) == col(AgentTask.id))
        .join(ExecutionAttempt, col(AgentTask.attempt_id) == col(ExecutionAttempt.id))
        .join(
            ConversationExecutionAdmission,
            col(ExecutionAttempt.admission_id) == col(ConversationExecutionAdmission.id),
        )
        .where(
            col(AgentMessage.id).in_(ids),
            AgentMessage.org_id == org,
            AgentMessage.workspace_id == ws,
            AgentDelivery.org_id == org,
            AgentDelivery.workspace_id == ws,
            AgentDelivery.recipient_task_id == recipient,
            AgentTask.org_id == org,
            AgentTask.workspace_id == ws,
            AgentTask.conversation_id == attempt.conversation_id,
            AgentTask.actor_user_id == actor,
            col(AgentTask.cancelled).is_(False),
            AgentMessage.source_revision == col(AgentTask.goal_revision),
            col(AgentMessage.expires_at).is_(None)
            | (col(AgentMessage.expires_at) > datetime.now(UTC)),
            ExecutionAttempt.status != "cancelled",
            ConversationExecutionAdmission.execution_generation == admission.execution_generation,
            col(ConversationExecutionAdmission.revoked_at).is_(None),
            col(ConversationExecutionAdmission.run_stop_requested_at).is_(None),
        )
    )
    if attempt.intent.get("inbox_for"):
        parent = await db.get(AgentTask, recipient)
        if (
            not parent
            or parent.cancelled
            or parent.goal_revision != attempt.intent["inbox_revision"]
        ):
            return False
        query = query.where(
            AgentDelivery.checkpoint_attempt_id == attempt.intent.get("inbox_batch", attempt.id)
        )
    allowed = {message_id for message_id, policy in await db.execute(query) if policy}
    return allowed == set(ids)
