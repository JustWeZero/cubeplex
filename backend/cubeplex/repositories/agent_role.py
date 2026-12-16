from typing import Any

from sqlalchemy import cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import col

from cubeplex.models.agent_role import AgentDefinition, AgentInstance, AgentPolicy, AgentRevision
from cubeplex.repositories.base import ScopedRepository


class RoleRepository(ScopedRepository[AgentDefinition]):
    model = AgentDefinition

    async def published(self, actor: str, after: str, limit: int) -> list[dict[str, Any]]:
        """Expose only the public fields of the revision a new assignment would use."""
        snapshot = col(AgentRevision.snapshot)
        users = col(AgentPolicy.allowed_user_ids)
        rows = await self.session.execute(
            select(
                col(AgentDefinition.id).label("agent_id"),
                col(AgentRevision.version),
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
                col(AgentPolicy.org_id) == self.org_id,
                col(AgentPolicy.workspace_id) == self.workspace_id,
                col(AgentPolicy.enabled),
                or_(func.json_array_length(users) == 0, cast(users, JSONB).contains([actor])),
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

    async def locked(self, agent_id: str) -> AgentDefinition | None:
        stmt = self._scoped_select().where(col(AgentDefinition.id) == agent_id).with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def policy(self, agent_id: str) -> AgentPolicy:
        return (
            await self.session.execute(
                select(AgentPolicy).where(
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
