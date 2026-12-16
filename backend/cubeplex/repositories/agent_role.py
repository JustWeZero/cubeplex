from sqlalchemy import select
from sqlmodel import col

from cubeplex.models.agent_role import AgentDefinition, AgentInstance, AgentPolicy, AgentRevision
from cubeplex.repositories.base import ScopedRepository


class RoleRepository(ScopedRepository[AgentDefinition]):
    model = AgentDefinition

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
