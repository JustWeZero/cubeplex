from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import Credential, ExternalOperation
from cubeplex.models.agent_role import (
    AgentDefinition,
    AgentRevision,
    OrganizationAgent,
    OrganizationAgentRevision,
)
from cubeplex.models.external_connection import (
    Connection,
    OrganizationConnection,
    WorkspaceConnection,
)
from cubeplex.repositories.base import ScopedRepository


class WorkspaceConnections(ScopedRepository[WorkspaceConnection]):
    model = WorkspaceConnection

    def query(self) -> Any:
        return self._scoped_select()


class Connections:
    def __init__(self, db: AsyncSession, org_id: str, workspace_id: str | None):
        self.db = db
        self.org_id = org_id
        self.workspace_id = workspace_id

    def new(self, settings: dict[str, Any]) -> Connection:
        if self.workspace_id:
            return WorkspaceConnection(
                org_id=self.org_id, workspace_id=self.workspace_id, settings=settings
            )
        return OrganizationConnection(org_id=self.org_id, settings=settings)

    def query(self) -> Any:
        if self.workspace_id:
            return WorkspaceConnections(
                self.db, org_id=self.org_id, workspace_id=self.workspace_id
            ).query()
        return select(OrganizationConnection).where(OrganizationConnection.org_id == self.org_id)

    async def get(self, key: str, *, lock: bool = False) -> Connection:
        model = WorkspaceConnection if self.workspace_id else OrganizationConnection
        query = self.query().where(col(model.id) == key)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        row: Connection | None = (await self.db.execute(query)).scalar_one_or_none()
        if row is None:
            raise HTTPException(404)
        return row

    async def authorized(self, key: str, actor: str | None, *, lock: bool = True) -> Connection:
        """Organization authoring checks the binding before a workspace actor exists."""
        conn = await self.get(key, lock=lock)
        secret = await self.db.scalar(
            select(Credential.value_revision).where(
                Credential.org_id == self.org_id,
                Credential.id == conn.credential_id,
                Credential.kind == "agent_adapter",
                Credential.name == conn.id,
            )
        )
        if secret is None or not conn.settings.get("enabled"):
            raise ValueError("Connection unavailable")
        if (
            actor is not None
            and conn.settings["member_access"] != "all"
            and not (
                conn.settings["member_access"] == "selected"
                and actor in conn.settings["allowed_user_ids"]
            )
        ):
            raise ValueError("Connection permission required")
        return conn

    async def references(self, key: str) -> dict[str, list[str]]:
        tasks = select(ExternalOperation.task_id).where(
            ExternalOperation.org_id == self.org_id,
            ExternalOperation.target == key,
            col(ExternalOperation.state).in_(
                ["pending", "unknown", "target_changed", "needs_input"]
            ),
        )
        if self.workspace_id:
            tasks = tasks.where(ExternalOperation.workspace_id == self.workspace_id)
            agents = (
                select(AgentDefinition.id, AgentDefinition.draft, AgentRevision.snapshot)
                .outerjoin(
                    AgentRevision, col(AgentDefinition.active_revision_id) == col(AgentRevision.id)
                )
                .where(
                    AgentDefinition.org_id == self.org_id,
                    AgentDefinition.workspace_id == self.workspace_id,
                )
            )
        else:
            agents = (
                select(
                    OrganizationAgent.id,
                    OrganizationAgent.draft,
                    OrganizationAgentRevision.snapshot,
                )
                .outerjoin(
                    OrganizationAgentRevision,
                    col(OrganizationAgent.active_revision_id) == col(OrganizationAgentRevision.id),
                )
                .where(OrganizationAgent.org_id == self.org_id)
            )
        return {
            "agents": [
                aid
                for aid, draft, snapshot in await self.db.execute(agents)
                if draft.get("connection_id") == key or (snapshot or {}).get("connection_id") == key
            ],
            "tasks": list((await self.db.scalars(tasks)).all()),
        }
