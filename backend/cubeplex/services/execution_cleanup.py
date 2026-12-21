"""Dependency-ordered removal of durable execution state after cleanup."""

from collections.abc import Sequence

from fastapi import HTTPException
from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.credentials.dependencies import build_credential_service
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.credentials.exceptions import CredentialInUseError
from cubeplex.models.agent_role import AgentDefinition, AgentInstance, AgentPolicy, AgentRevision
from cubeplex.models.background_task import BackgroundTask, BackgroundTaskEvent
from cubeplex.models.conversation import Conversation
from cubeplex.models.conversation_event import ConversationEvent
from cubeplex.models.conversation_execution import ConversationExecutionAdmission
from cubeplex.models.execution_attempt import ExecutionAttempt, ExecutionDispatch
from cubeplex.models.im_connector import IMRunQueueItem
from cubeplex.models.sandbox_command import SandboxCommand, SandboxCommandWake
from cubeplex.models.steering_message import SteeringMessage
from cubeplex.models.trigger import TriggerEvent
from cubeplex.models.user_sandbox import UserSandbox


async def purge_workspace_execution_state(
    session: AsyncSession,
    *,
    backend: EncryptionBackend,
    workspace_id: str,
) -> None:
    """Delete one workspace's lifecycle rows only after cleanup is terminal."""
    await session.execute(
        text("""
        DELETE FROM cubepi_threads WHERE thread_id IN (
            SELECT id FROM agent_instances WHERE workspace_id=:ws
        )"""),
        {"ws": workspace_id},
    )
    # Organization keys belong to the source, even after the last workspace is removed.
    owners = (
        await session.execute(
            select(col(AgentDefinition.org_id), col(AgentDefinition.id))
            .where(
                col(AgentDefinition.workspace_id) == workspace_id,
                col(AgentDefinition.kind) == "external",
                col(AgentDefinition.source_agent_id).is_(None),
            )
            .with_for_update()
        )
    ).all()
    for model in (
        ExecutionDispatch,
        ExecutionAttempt,
        ConversationEvent,
        AgentInstance,
        AgentRevision,
        AgentPolicy,
        AgentDefinition,
        SandboxCommandWake,
        TriggerEvent,
        IMRunQueueItem,
        SteeringMessage,
        BackgroundTaskEvent,
        SandboxCommand,
        BackgroundTask,
        ConversationExecutionAdmission,
    ):
        await session.execute(delete(model).where(col(model.workspace_id) == workspace_id))
    for org_id, agent_id in owners:
        vault = build_credential_service(session, backend, org_id=org_id, actor_user_id=None)
        try:
            await vault.stage_delete_specialist_keys(agent_id)
        except CredentialInUseError:
            raise HTTPException(409, "Specialist credentials are in use") from None


async def purge_user_execution_state(
    session: AsyncSession,
    *,
    backend: EncryptionBackend,
    user_id: str,
    extra_workspace_ids: Sequence[str] = (),
) -> None:
    """Delete actor-owned work and all work in conversations or sandboxes the account owns."""
    for workspace_id in extra_workspace_ids:
        await purge_workspace_execution_state(session, workspace_id=workspace_id, backend=backend)
    owned_conversation_ids = select(col(Conversation.id)).where(
        col(Conversation.creator_user_id) == user_id
    )
    sandbox_predicates = [col(UserSandbox.user_id) == user_id]
    if extra_workspace_ids:
        sandbox_predicates.append(col(UserSandbox.workspace_id).in_(list(extra_workspace_ids)))
    owned_sandbox_ids = select(col(UserSandbox.id)).where(or_(*sandbox_predicates))
    sandbox_task_ids = select(col(SandboxCommand.task_id)).where(
        col(SandboxCommand.user_sandbox_id).in_(owned_sandbox_ids),
        col(SandboxCommand.task_id).is_not(None),
    )
    admission_ids = select(col(ConversationExecutionAdmission.id)).where(
        or_(
            col(ConversationExecutionAdmission.actor_user_id) == user_id,
            col(ConversationExecutionAdmission.conversation_id).in_(owned_conversation_ids),
        )
    )
    instance_ids = select(col(AgentInstance.id)).where(
        or_(
            col(AgentInstance.actor_user_id) == user_id,
            col(AgentInstance.conversation_id).in_(owned_conversation_ids),
        )
    )
    attempt_ids = select(col(ExecutionAttempt.id)).where(
        col(ExecutionAttempt.admission_id).in_(admission_ids)
    )
    await session.execute(
        text("""
        DELETE FROM cubepi_threads WHERE thread_id IN (
            SELECT id FROM agent_instances WHERE actor_user_id=:uid OR conversation_id IN (
                SELECT id FROM conversations WHERE creator_user_id=:uid
            )
        )"""),
        {"uid": user_id},
    )
    await session.execute(
        delete(ExecutionDispatch).where(col(ExecutionDispatch.attempt_id).in_(attempt_ids))
    )
    await session.execute(delete(ExecutionAttempt).where(col(ExecutionAttempt.id).in_(attempt_ids)))
    await session.execute(delete(AgentInstance).where(col(AgentInstance.id).in_(instance_ids)))
    await session.execute(
        delete(ConversationEvent).where(
            or_(
                col(ConversationEvent.actor_user_id) == user_id,
                col(ConversationEvent.conversation_id).in_(owned_conversation_ids),
            )
        )
    )
    task_ids = select(col(BackgroundTask.id)).where(
        or_(
            col(BackgroundTask.admission_id).in_(admission_ids),
            col(BackgroundTask.conversation_id).in_(owned_conversation_ids),
            col(BackgroundTask.started_by_user_id) == user_id,
            col(BackgroundTask.id).in_(sandbox_task_ids),
        )
    )
    command_ids = select(col(SandboxCommand.id)).where(
        or_(
            col(SandboxCommand.task_id).in_(task_ids),
            col(SandboxCommand.conversation_id).in_(owned_conversation_ids),
            col(SandboxCommand.user_sandbox_id).in_(owned_sandbox_ids),
        )
    )
    event_ids = select(col(BackgroundTaskEvent.id)).where(
        col(BackgroundTaskEvent.task_id).in_(task_ids)
    )
    await session.execute(
        delete(SandboxCommandWake).where(col(SandboxCommandWake.command_id).in_(command_ids))
    )
    await session.execute(
        delete(TriggerEvent).where(col(TriggerEvent.execution_admission_id).in_(admission_ids))
    )
    await session.execute(
        delete(IMRunQueueItem).where(
            or_(
                col(IMRunQueueItem.execution_admission_id).in_(admission_ids),
                col(IMRunQueueItem.conversation_id).in_(owned_conversation_ids),
                col(IMRunQueueItem.actor_user_id) == user_id,
            )
        )
    )
    await session.execute(
        delete(SteeringMessage).where(col(SteeringMessage.notice_id).in_(event_ids))
    )
    await session.execute(
        delete(BackgroundTaskEvent).where(col(BackgroundTaskEvent.task_id).in_(task_ids))
    )
    await session.execute(delete(SandboxCommand).where(col(SandboxCommand.id).in_(command_ids)))
    await session.execute(delete(BackgroundTask).where(col(BackgroundTask.id).in_(task_ids)))
    await session.execute(
        delete(ConversationExecutionAdmission).where(
            col(ConversationExecutionAdmission.id).in_(admission_ids)
        )
    )
