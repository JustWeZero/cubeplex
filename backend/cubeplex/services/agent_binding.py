"""Bind an actor's worker message under the admission conversation lock."""

from dataclasses import dataclass
from typing import Any

from sqlmodel import col, select

from cubeplex.llm.snapshot import ModelPreset
from cubeplex.models.agent_role import AgentInstance, AgentRevision
from cubeplex.repositories.agent_role import InstanceRepository, RoleRepository
from cubeplex.services.agent_profiles import Profiles
from cubeplex.services.conversation_execution import ExecutionConflictError, MessageRoute


@dataclass(frozen=True)
class Binding:
    instance: AgentInstance
    revision: AgentRevision | None
    prompt: str
    profile: AgentRevision | None
    previous_instance_id: str | None
    kind: str
    worker_revisions: dict[str, str]
    connection_revisions: dict[str, dict[str, Any]]

    def preset(self) -> ModelPreset | None:
        if not self.revision:
            return None
        snapshot = self.revision.snapshot
        if "chain" not in snapshot:
            return None
        primary, *fallbacks = snapshot["chain"]
        return ModelPreset(
            key=snapshot["model_id"],
            primary=primary,
            fallbacks=tuple(fallbacks),
            kind="custom",
            is_default=False,
        )


async def bind_instance(
    instances: InstanceRepository,
    conversation_id: str,
    user_id: str,
    route: MessageRoute,
    profiles: Profiles | None = None,
    superagent_id: str | None = None,
    profile_revision_id: str | None = None,
    worker_revisions: dict[str, str] | None = None,
    connection_revisions: dict[str, dict[str, Any]] | None = None,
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
    kind = "supervisor"
    revision = None
    profile = None
    if superagent_id:
        if not profiles:
            raise ValueError("Missing profile resolver")
        role = await profiles.roles.for_use(superagent_id, user_id, conversation_id)
        if not role or not (profile_revision_id or role.active_revision_id):
            raise LookupError("unknown assistant")
        profile = await profiles.roles.revision(
            role.id, profile_revision_id or role.active_revision_id or ""
        )
        if profile.version < 0:
            from cubeplex.models.agent_role import SupervisorTrial

            trial = await instances.session.scalar(
                select(SupervisorTrial).filter_by(
                    org_id=instances.org_id,
                    workspace_id=instances.workspace_id,
                    actor_user_id=user_id,
                    conversation_id=conversation_id,
                    revision_id=profile.id,
                    agent_id=role.id,
                )
            )
            if not trial:
                raise LookupError("Invalid trial binding")
        try:
            workers = await profiles.authorized_workers(role, profile, worker_revisions)
            if "trial_workers" in profile.snapshot and len(workers) != len(
                profile.snapshot["worker_ids"]
            ):
                raise LookupError("Trial worker unavailable")
            if worker_revisions is None:
                # Immutable revisions include prompts, schemas, tools, skills and model chains.
                worker_revisions = {
                    w.id: w.active_revision_id for w in workers if w.active_revision_id
                }
                connection_revisions = {}
                for worker in workers:
                    if worker.kind == "external":
                        from cubeplex.services.agent_adapters.registry import connection_binding

                        rev = await profiles.roles.revision(worker.id, worker_revisions[worker.id])
                        item = await connection_binding(
                            instances.session, worker, user_id, rev.snapshot["connection_id"]
                        )
                        connection_revisions[worker.id] = item.revisions()
            if agent_id != "supervisor" and not any(w.id == agent_id for w in workers):
                raise LookupError("Worker unavailable")
        except ValueError as exc:
            raise LookupError("Assistant or worker unavailable") from exc
    if agent_id == "supervisor" and profile:
        revision = profile
        prompt = profile.snapshot["system_prompt"]
    elif agent_id == "supervisor":
        raise LookupError("A published assistant is required")
    else:
        roles = RoleRepository(
            instances.session, org_id=instances.org_id, workspace_id=instances.workspace_id
        )
        role = await roles.for_use(agent_id, user_id, conversation_id)
        if (
            not role
            or role.kind not in ("native", "external")
            or not role.active_revision_id
            or not (await roles.policy(agent_id)).permits(user_id)
        ):
            raise LookupError("unknown role")
        kind = role.kind
        worker_revision_id = (
            worker_revisions[agent_id] if worker_revisions is not None else role.active_revision_id
        )
        revision = await roles.revision(agent_id, worker_revision_id)
        prompt = revision.snapshot.get("system_prompt", "")
    revision_id = revision.id if revision else None
    if chosen and chosen.revision_id != revision_id:
        raise ExecutionConflictError("instance belongs to an earlier revision")
    # Independent goals cannot share a pending question or the supervisor checkpoint.
    independent = bool(
        profile
        and agent_id == "supervisor"
        and profile.snapshot.get("dispatch_mode") == "autonomous"
        and not target
    )
    if not chosen and not independent and route.instance_policy != "new":
        chosen = next(
            (i for i in existing if i.agent_id == agent_id and i.revision_id == revision_id), None
        )
    previous = None
    if not chosen:
        if (
            not independent
            and route.instance_policy != "new"
            and profile
            and agent_id == "supervisor"
        ):
            previous = next((i.id for i in existing if i.agent_id == agent_id), None)
        chosen = AgentInstance(
            org_id=instances.org_id,
            workspace_id=instances.workspace_id,
            conversation_id=conversation_id,
            actor_user_id=user_id,
            agent_id=agent_id,
            revision_id=revision_id,
        )
        instances.session.add(chosen)
    return Binding(
        chosen,
        revision,
        prompt,
        profile,
        previous,
        kind,
        worker_revisions or {},
        connection_revisions or {},
    )
