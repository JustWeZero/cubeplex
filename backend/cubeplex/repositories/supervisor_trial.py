from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select
from sqlmodel import col

from cubeplex.models import Conversation
from cubeplex.models.agent_role import (
    AgentDefinition,
    AgentRevision,
    OrganizationAgent,
    OrganizationAgentRevision,
    SupervisorTrial,
)
from cubeplex.repositories.base import ScopedRepository


class TrialRepository(ScopedRepository[SupervisorTrial]):
    model = SupervisorTrial

    def __init__(
        self,
        db: AsyncSession,
        org: str,
        ws: str,
        actor: str,
        row: OrganizationAgent | AgentDefinition,
    ):
        super().__init__(db, org_id=org, workspace_id=ws)
        self.actor = actor
        self.row = row

    def query(self) -> Select[tuple[SupervisorTrial]]:
        stmt = select(SupervisorTrial).filter_by(
            org_id=self.org_id,
            workspace_id=self.workspace_id,
            actor_user_id=self.actor,
        )
        if isinstance(self.row, OrganizationAgent):
            return stmt.join(
                AgentDefinition, col(SupervisorTrial.agent_id) == AgentDefinition.id
            ).where(
                col(AgentDefinition.org_id) == self.org_id,
                col(AgentDefinition.workspace_id) == self.workspace_id,
                col(AgentDefinition.kind) == "trial_supervisor",
                col(AgentDefinition.draft)["source"].as_string() == self.row.id,
            )
        return stmt.filter_by(agent_id=self.row.id)

    async def find(self, key: str) -> SupervisorTrial | None:
        return (
            await self.session.execute(self.query().where(col(SupervisorTrial.id) == key))
        ).scalar_one_or_none()

    async def prior(self, message: str) -> SupervisorTrial | None:
        return (
            await self.session.execute(
                self.query().where(col(SupervisorTrial.client_message_id) == message)
            )
        ).scalar_one_or_none()

    async def history(self, before: str | None) -> list[SupervisorTrial]:
        stmt = self.query()
        if before:
            stmt = stmt.where(col(SupervisorTrial.id) < before)
        return list(
            await self.session.scalars(stmt.order_by(col(SupervisorTrial.id).desc()).limit(50))
        )

    async def minimum(self, agent: str) -> int | None:
        return (
            await self.session.execute(
                select(func.min(col(AgentRevision.version))).where(
                    col(AgentRevision.org_id) == self.org_id,
                    col(AgentRevision.workspace_id) == self.workspace_id,
                    col(AgentRevision.agent_id) == agent,
                )
            )
        ).scalar_one_or_none()

    async def published(self, agent: str) -> OrganizationAgentRevision | None:
        return (
            await self.session.execute(
                select(OrganizationAgentRevision)
                .join(
                    OrganizationAgent,
                    col(OrganizationAgentRevision.agent_id) == OrganizationAgent.id,
                )
                .where(
                    col(OrganizationAgent.org_id) == self.org_id,
                    col(OrganizationAgent.id) == agent,
                    col(OrganizationAgentRevision.id) == OrganizationAgent.active_revision_id,
                )
            )
        ).scalar_one_or_none()

    async def conversation(self, key: str) -> Conversation | None:
        return (
            await self.session.execute(
                select(Conversation).where(
                    col(Conversation.org_id) == self.org_id,
                    col(Conversation.workspace_id) == self.workspace_id,
                    col(Conversation.creator_user_id) == self.actor,
                    col(Conversation.id) == key,
                )
            )
        ).scalar_one_or_none()
