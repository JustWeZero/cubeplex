"""Bind an actor's worker message under the admission conversation lock."""

from dataclasses import dataclass

from sqlmodel import col, select

from cubeplex.llm.snapshot import ModelPreset
from cubeplex.models import AgentConfig
from cubeplex.models.agent_role import AgentInstance, AgentRevision
from cubeplex.repositories.agent_role import InstanceRepository, RoleRepository
from cubeplex.services.conversation_execution import ExecutionConflictError, MessageRoute


@dataclass(frozen=True)
class Binding:
    instance: AgentInstance
    revision: AgentRevision | None
    prompt: str

    def preset(self) -> ModelPreset | None:
        if not self.revision:
            return None
        snapshot = self.revision.snapshot
        primary, *fallbacks = snapshot["chain"]
        return ModelPreset(
            key=snapshot["model_id"],
            primary=primary,
            fallbacks=tuple(fallbacks),
            kind="custom",
            is_default=False,
        )


async def bind_instance(
    instances: InstanceRepository, conversation_id: str, user_id: str, route: MessageRoute
) -> Binding:
    if route.task_id is not None or route.goal_revision is not None:
        from cubeplex.models.agent_task import AgentTask
        from cubeplex.models.execution_attempt import ExecutionAttempt

        match = await instances.session.scalar(
            select(AgentTask)
            .join(ExecutionAttempt, col(ExecutionAttempt.id) == AgentTask.attempt_id)
            .where(
                AgentTask.id == route.task_id,
                AgentTask.actor_user_id == user_id,
                AgentTask.workspace_id == instances.workspace_id,
                AgentTask.org_id == instances.org_id,
                AgentTask.conversation_id == conversation_id,
                AgentTask.goal_revision == route.goal_revision,
                ExecutionAttempt.instance_id == route.recipient_instance_id,
            )
        )
        if not match or match.cancelled:
            raise LookupError("unknown task")
    target = route.recipient_instance_id
    if (target and route.instance_policy not in (None, "reuse")) or (
        not target and route.instance_policy == "reuse"
    ):
        raise ExecutionConflictError("reuse requires one target instance")
    existing = await instances.for_actor(conversation_id, user_id)
    chosen = next((i for i in existing if i.id == target), None)
    if target and (not chosen or (route.agent_id and chosen.agent_id != route.agent_id)):
        raise LookupError("unknown recipient")
    agent_id = chosen.agent_id if chosen else route.agent_id or "supervisor"
    revision = None
    if agent_id == "supervisor":
        # Reading the legacy persona must never commit the admission transaction.
        prompt = (
            await instances.session.scalar(
                select(col(AgentConfig.system_prompt)).where(
                    col(AgentConfig.org_id) == instances.org_id,
                    col(AgentConfig.workspace_id) == instances.workspace_id,
                )
            )
            or ""
        )
    else:
        roles = RoleRepository(
            instances.session, org_id=instances.org_id, workspace_id=instances.workspace_id
        )
        role = await roles.for_use(agent_id, user_id)
        if (
            not role
            or role.kind != "native"
            or not role.active_revision_id
            or not (await roles.policy(agent_id)).permits(user_id)
        ):
            raise LookupError("unknown role")
        revision = await roles.revision(agent_id, role.active_revision_id)
        prompt = revision.snapshot["system_prompt"]
    revision_id = revision.id if revision else None
    if chosen and chosen.revision_id != revision_id:
        raise ExecutionConflictError("instance belongs to an earlier revision")
    if not chosen and route.instance_policy != "new":
        chosen = next(
            (i for i in existing if i.agent_id == agent_id and i.revision_id == revision_id), None
        )
    if not chosen:
        chosen = AgentInstance(
            org_id=instances.org_id,
            workspace_id=instances.workspace_id,
            conversation_id=conversation_id,
            actor_user_id=user_id,
            agent_id=agent_id,
            revision_id=revision_id,
        )
        instances.session.add(chosen)
    return Binding(chosen, revision, prompt)
