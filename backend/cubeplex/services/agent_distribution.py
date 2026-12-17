"""Publish once per organization. Materialize workspace versions inside the caller's transaction."""

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import ExecutionAttempt, Membership, OrganizationMembership, Workspace
from cubeplex.models.agent_role import (
    AgentDefinition,
    AgentPolicy,
    AgentRevision,
    OrganizationAgent,
    OrganizationAgentRevision,
)
from cubeplex.repositories.agent_access import distributed, source_permits
from cubeplex.repositories.organization_membership import OrganizationMembershipRepository

AgentKind = Literal["native", "external", "supervisor"]
Access = Literal["all", "selected", "none"]


async def invalidate_visibility(db: AsyncSession, policy: OrganizationAgent | AgentPolicy) -> None:
    """Invalidate replay cursors and stop affected executions in the policy transaction."""
    from cubeplex.services.conversation_execution import ConversationExecutionService
    from cubeplex.streams.conversation_events import append_event

    await db.flush()
    roles = select(AgentDefinition.id).where(
        AgentDefinition.org_id == policy.org_id,
        AgentDefinition.workspace_id == ExecutionAttempt.workspace_id,
        (
            (col(AgentDefinition.source_agent_id) == policy.id)
            | (
                col(AgentDefinition.kind).startswith("trial")
                & (col(AgentDefinition.draft)["source"].as_string() == policy.id)
            )
        )
        if isinstance(policy, OrganizationAgent)
        else AgentDefinition.id == policy.agent_id,
    )
    conversations = await db.execute(
        select(ExecutionAttempt.workspace_id, ExecutionAttempt.conversation_id)
        .where(
            ExecutionAttempt.org_id == policy.org_id,
            col(ExecutionAttempt.agent_id).in_(roles)
            | col(ExecutionAttempt.intent)["superagent_id"].as_string().in_(roles),
        )
        .distinct()
        .order_by(col(ExecutionAttempt.conversation_id))
    )
    for ws, cid in conversations:
        await append_event(db, cid, event_type="visibility_changed", data={})
        service = ConversationExecutionService(db, org_id=policy.org_id, workspace_id=ws)
        await service.stop_ineligible_readers(cid, datetime.now(UTC))


def _set_access(
    policy: OrganizationAgent | AgentPolicy, enabled: bool, access: Access, user_ids: list[str]
) -> None:
    if access not in ("all", "none", "selected") or (access != "selected" and user_ids):
        raise ValueError("Invalid access")
    policy.enabled = enabled
    policy.member_access = "none" if access == "selected" and not user_ids else access
    policy.allowed_user_ids = sorted(set(user_ids))


class OrganizationAgents:
    def __init__(self, db: AsyncSession, org_id: str, actor: str):
        self.db, self.org_id, self.actor = db, org_id, actor

    async def _admin(self) -> None:
        if not await OrganizationMembershipRepository(self.db).is_admin(
            user_id=self.actor, org_id=self.org_id
        ):
            raise PermissionError("Organization administrator required")

    async def create(self, kind: AgentKind, draft: dict[str, Any]) -> OrganizationAgent:
        await self._admin()
        source = OrganizationAgent(org_id=self.org_id, kind=kind, draft=deepcopy(draft))
        self.db.add(source)
        await self.db.flush()
        return source

    async def locked(self, agent_id: str) -> OrganizationAgent:
        await self._admin()
        source = await self.db.scalar(
            select(OrganizationAgent)
            .where(OrganizationAgent.org_id == self.org_id, OrganizationAgent.id == agent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not source:
            raise LookupError("Unknown organization agent")
        return source

    async def publish(
        self, agent_id: str, name: str, snapshot: dict[str, Any], notes: str = ""
    ) -> OrganizationAgentRevision:
        """Accept a validated, pinned snapshot from the publisher, never raw member input."""
        source = await self.locked(agent_id)
        last = await self.db.scalar(
            select(func.max(OrganizationAgentRevision.version)).where(
                OrganizationAgentRevision.agent_id == agent_id
            )
        )
        revision = OrganizationAgentRevision(
            agent_id=agent_id,
            version=(last or 0) + 1,
            name=name,
            notes=notes,
            snapshot=deepcopy(snapshot),
        )
        self.db.add(revision)
        source.active_revision_id = revision.id
        await self.db.flush()
        return revision

    async def set_access(
        self, agent_id: str, *, enabled: bool, access: Access, user_ids: list[str]
    ) -> OrganizationAgent:
        source = await self.locked(agent_id)
        members = await self.db.scalars(
            select(OrganizationMembership.user_id).where(
                OrganizationMembership.org_id == self.org_id,
                col(OrganizationMembership.user_id).in_(user_ids),
            )
        )
        if set(members) != set(user_ids):
            raise LookupError("Unknown organization member")
        _set_access(source, enabled, access, user_ids)
        source.policy_revision += 1
        await invalidate_visibility(self.db, source)
        return source

    async def distribute(
        self, agent_id: str, scope: Literal["all", "selected"], workspace_ids: list[str]
    ) -> OrganizationAgent:
        source = await self.locked(agent_id)
        if scope not in ("all", "selected") or (scope == "all" and workspace_ids):
            raise ValueError("Invalid distribution")
        if workspace_ids:
            found = await self.db.scalars(
                select(Workspace.id).where(
                    Workspace.org_id == self.org_id,
                    col(Workspace.id).in_(workspace_ids),
                    col(Workspace.archived_at).is_(None),
                    col(Workspace.deletion_pending_at).is_(None),
                )
            )
            if set(found) != set(workspace_ids):
                raise LookupError("Unknown workspace")
        source.distribution = scope
        source.workspace_ids = sorted(set(workspace_ids))
        source.policy_revision += 1
        await invalidate_visibility(self.db, source)
        return source


class AgentDistribution:
    def __init__(self, db: AsyncSession, org_id: str, workspace_id: str):
        self.db, self.org_id, self.workspace_id = db, org_id, workspace_id

    async def refresh_catalog(self, actor: str, kind: str = "native") -> None:
        """Only lock sources missing their current local mapping."""
        current = (
            select(AgentDefinition.id)
            .join(AgentRevision, col(AgentRevision.id) == AgentDefinition.active_revision_id)
            .where(
                AgentDefinition.org_id == self.org_id,
                AgentDefinition.workspace_id == self.workspace_id,
                col(AgentDefinition.source_agent_id) == OrganizationAgent.id,
                col(AgentRevision.source_revision_id) == OrganizationAgent.active_revision_id,
            )
            .exists()
        )
        pending = await self.db.scalars(
            select(OrganizationAgent.id)
            .where(
                source_permits(self.org_id, self.workspace_id, actor),
                OrganizationAgent.kind == kind,
                ~current,
            )
            .order_by(col(OrganizationAgent.id))
        )
        for source_id in pending:
            await self.resolve(source_id, actor)

    async def resolve(self, source_id: str, actor: str) -> AgentDefinition | None:
        role = await self._materialize(source_id, actor)
        if not role:
            return None
        policy = await self._local_policy(role.id)
        return role if policy.permits(actor) else None

    async def _local_policy(self, agent_id: str) -> AgentPolicy:
        result = await self.db.execute(
            select(AgentPolicy)
            .where(
                AgentPolicy.org_id == self.org_id,
                AgentPolicy.workspace_id == self.workspace_id,
                AgentPolicy.agent_id == agent_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one()

    async def _require_admin(self, actor: str) -> None:
        member = await self.db.get(Membership, (actor, self.workspace_id), populate_existing=True)
        if not member or member.role != "admin":
            raise PermissionError("Workspace administrator required")

    async def restrict(
        self, source_id: str, actor: str, *, enabled: bool, access: Access, user_ids: list[str]
    ) -> AgentPolicy:
        await self._require_admin(actor)
        role = await self._materialize(source_id, actor, admin=True)
        if not role:
            raise LookupError("Unknown organization agent")
        members = await self.db.scalars(
            select(Membership.user_id).where(
                Membership.workspace_id == self.workspace_id, col(Membership.user_id).in_(user_ids)
            )
        )
        if set(members) != set(user_ids):
            raise LookupError("Unknown workspace member")
        policy = await self._local_policy(role.id)
        _set_access(policy, enabled, access, user_ids)
        await invalidate_visibility(self.db, policy)
        return policy

    async def copy_private(self, source_id: str, actor: str) -> AgentDefinition:
        await self._require_admin(actor)
        role = await self.resolve(source_id, actor)
        if not role or not role.active_revision_id:
            raise LookupError("Unknown organization agent")
        revision = await self.db.get(AgentRevision, role.active_revision_id)
        if not revision:
            raise LookupError("Unknown revision")
        # Only portable authoring fields. Never copy grants, environment or pinned resources.
        fields = (
            "name",
            "description",
            "system_prompt",
            "model_id",
            "avatar",
            "temperature",
            "max_tokens",
            "reasoning",
        )
        private = AgentDefinition(
            org_id=self.org_id,
            workspace_id=self.workspace_id,
            kind=role.kind,
            draft={
                key: deepcopy(revision.snapshot[key]) for key in fields if key in revision.snapshot
            },
        )
        self.db.add(private)
        await self.db.flush()
        self.db.add(
            AgentPolicy(org_id=self.org_id, workspace_id=self.workspace_id, agent_id=private.id)
        )
        await self.db.flush()
        return private

    async def _materialize(
        self, source_id: str, actor: str, *, admin: bool = False
    ) -> AgentDefinition | None:
        source = await self.db.scalar(
            select(OrganizationAgent)
            .where(
                OrganizationAgent.id == source_id,
                distributed(self.org_id, self.workspace_id)
                if admin
                else source_permits(self.org_id, self.workspace_id, actor),
            )
            .with_for_update(of=OrganizationAgent)
            .execution_options(populate_existing=True)
        )
        if not source:
            return None
        revision = await self.db.scalar(
            select(OrganizationAgentRevision).where(
                OrganizationAgentRevision.agent_id == source.id,
                OrganizationAgentRevision.id == source.active_revision_id,
            )
        )
        if not revision:
            return None
        role = await self.db.scalar(
            select(AgentDefinition)
            .where(
                AgentDefinition.org_id == self.org_id,
                AgentDefinition.workspace_id == self.workspace_id,
                AgentDefinition.source_agent_id == source.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not role:
            role = AgentDefinition(
                org_id=self.org_id,
                workspace_id=self.workspace_id,
                source_agent_id=source.id,
                kind=source.kind,
                draft={},
            )
            self.db.add(role)
            await self.db.flush()
            self.db.add(
                AgentPolicy(
                    org_id=self.org_id,
                    workspace_id=self.workspace_id,
                    agent_id=role.id,
                    member_access="all",
                )
            )
        mapped = await self.db.scalar(
            select(AgentRevision).where(
                AgentRevision.org_id == self.org_id,
                AgentRevision.workspace_id == self.workspace_id,
                AgentRevision.agent_id == role.id,
                AgentRevision.source_revision_id == revision.id,
            )
        )
        if not mapped:
            mapped = AgentRevision(
                org_id=self.org_id,
                workspace_id=self.workspace_id,
                agent_id=role.id,
                version=revision.version,
                name=revision.name,
                notes=revision.notes,
                source_revision_id=revision.id,
                snapshot=deepcopy(revision.snapshot),
            )
            self.db.add(mapped)
        if role.active_revision_id != mapped.id:
            await self.db.flush()
            policy = await self._local_policy(role.id)
            policy.allowed_tools = list(revision.snapshot.get("tools", []))
        role.active_revision_id = mapped.id
        await self.db.flush()
        return role
