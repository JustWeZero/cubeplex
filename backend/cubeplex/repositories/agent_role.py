from typing import Any

from sqlalchemy import func, select
from sqlmodel import col

from cubeplex.models.agent_role import (
    AgentDefinition,
    AgentInstance,
    AgentPolicy,
    AgentRevision,
    OrganizationAgent,
)
from cubeplex.repositories.agent_access import distributed, policy_permits
from cubeplex.repositories.base import ScopedRepository
from cubeplex.services.agent_distribution import AgentDistribution


class RoleRepository(ScopedRepository[AgentDefinition]):
    model = AgentDefinition

    async def published(
        self, actor: str, after: str, limit: int, allowed: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Expose only the public fields of the revision a new assignment would use."""
        if allowed is None:
            await AgentDistribution(self.session, self.org_id, self.workspace_id).refresh_catalog(
                actor
            )
        snapshot = col(AgentRevision.snapshot)

        rows = await self.session.execute(
            select(
                col(AgentDefinition.id).label("agent_id"),
                col(AgentRevision.version),
                col(AgentDefinition.kind),
                snapshot["name"].as_string().label("name"),
                func.left(snapshot["description"].as_string(), 300).label("description"),
                snapshot["input_schema"]["properties"].label("input_fields"),
                snapshot["output_schema"]["properties"].label("output_fields"),
            )
            .join(AgentRevision, col(AgentRevision.id) == AgentDefinition.active_revision_id)
            .join(AgentPolicy, col(AgentPolicy.agent_id) == AgentDefinition.id)
            .where(
                col(AgentDefinition.org_id) == self.org_id,
                col(AgentDefinition.workspace_id) == self.workspace_id,
                col(AgentRevision.org_id) == self.org_id,
                col(AgentRevision.workspace_id) == self.workspace_id,
                col(AgentRevision.agent_id) == AgentDefinition.id,
                policy_permits(self.org_id, self.workspace_id, actor),
                col(AgentDefinition.id).in_(allowed)
                if allowed is not None
                else col(AgentDefinition.kind) == "native",
                col(AgentDefinition.kind).in_(["native", "external"]),
                col(AgentDefinition.id) > after,
            )
            .order_by(col(AgentDefinition.id))
            .limit(limit)
        )
        published = []
        for row in rows.mappings():
            item = dict(row)
            # Do not disclose schema defaults, examples or instructions in discovery.
            for key in ("input_fields", "output_fields"):
                properties = item.pop(key)
                if isinstance(properties, dict):
                    item[key] = [name for name in properties if len(name) <= 64][:10]
            published.append(item)
        return published

    async def for_use(self, agent_id: str, actor: str) -> AgentDefinition | None:
        role = await self.get(agent_id)
        if role and role.source_agent_id:
            return await AgentDistribution(self.session, self.org_id, self.workspace_id).resolve(
                role.source_agent_id, actor
            )
        return await self.locked(agent_id)

    async def locked(self, agent_id: str) -> AgentDefinition | None:
        stmt = (
            self._scoped_select()
            .where(col(AgentDefinition.id) == agent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def policy(self, agent_id: str) -> AgentPolicy:
        local = await self.local_policy(agent_id)
        source_id = await self.session.scalar(
            self._scoped_select()
            .with_only_columns(col(AgentDefinition.source_agent_id))
            .where(col(AgentDefinition.id) == agent_id)
        )
        if not source_id:
            return local
        # A detached copy prevents persisting the intersection over the local restriction.
        effective = local.model_copy()
        source = await self.session.scalar(
            select(OrganizationAgent)
            .where(
                col(OrganizationAgent.id) == source_id, distributed(self.org_id, self.workspace_id)
            )
            .execution_options(populate_existing=True)
        )
        if not source:
            effective.enabled = False
            effective.allowed_tools = []
        elif source.member_access != "all":
            effective.allowed_user_ids = [
                uid
                for uid in source.allowed_user_ids
                if source.member_access == "selected" and local.permits(uid)
            ]
            effective.member_access = "selected" if effective.allowed_user_ids else "none"
        return effective

    async def local_policy(self, agent_id: str) -> AgentPolicy:
        return (
            await self.session.execute(
                select(AgentPolicy)
                .execution_options(populate_existing=True)
                .where(
                    col(AgentPolicy.org_id) == self.org_id,
                    col(AgentPolicy.workspace_id) == self.workspace_id,
                    col(AgentPolicy.agent_id) == agent_id,
                )
            )
        ).scalar_one()

    async def revision(self, agent_id: str, revision_id: str) -> AgentRevision:
        return (
            await self.session.execute(
                select(AgentRevision).where(
                    col(AgentRevision.org_id) == self.org_id,
                    col(AgentRevision.workspace_id) == self.workspace_id,
                    col(AgentRevision.agent_id) == agent_id,
                    col(AgentRevision.id) == revision_id,
                )
            )
        ).scalar_one()

    async def revisions(self, agent_id: str) -> list[AgentRevision]:
        return list(
            await self.session.scalars(
                select(AgentRevision)
                .where(
                    col(AgentRevision.org_id) == self.org_id,
                    col(AgentRevision.workspace_id) == self.workspace_id,
                    col(AgentRevision.agent_id) == agent_id,
                )
                .order_by(col(AgentRevision.version).desc())
            )
        )


class InstanceRepository(ScopedRepository[AgentInstance]):
    model = AgentInstance

    async def for_actor(self, conversation_id: str, user_id: str) -> list[AgentInstance]:
        return list(
            await self.session.scalars(
                self._scoped_select()
                .where(
                    col(AgentInstance.conversation_id) == conversation_id,
                    col(AgentInstance.actor_user_id) == user_id,
                )
                .order_by(col(AgentInstance.created_at).desc())
            )
        )
