"""Separate organization and workspace management for definition-owned variables."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import (
    require_admin,
    require_org_admin,
    resolve_unambiguous_admin_org_id,
)
from cubeplex.credentials.dependencies import build_credential_service, get_encryption_backend
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db import get_session
from cubeplex.models import User
from cubeplex.models.sandbox_env import AgentEnv
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.services.agent_distribution import OrganizationAgents
from cubeplex.services.agent_env import agent_entries, workspace_entry
from cubeplex.services.sandbox_env import (
    SANDBOX_ENV_KIND,
    _validate_env_name,
    _validate_value_shape,
)

router = APIRouter(tags=["agent-environment"])
Session = Annotated[AsyncSession, Depends(get_session)]
Backend = Annotated[EncryptionBackend, Depends(get_encryption_backend)]


class Rotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    secret_value: SecretStr = Field(min_length=1)


class LocalEntry(Rotation):
    env_name: str = Field(max_length=128)
    is_secret: bool = True
    hosts: list[str] | None = None
    header_names: list[str] | None = None


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_env_id: str


class Entry(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    env_name: str
    is_secret: bool
    hosts: list[str] | None
    header_names: list[str] | None
    workspace_env_id: str | None


@dataclass
class Environment:
    db: AsyncSession
    backend: EncryptionBackend
    org: str
    ws: str | None
    agent: str
    actor: str

    async def list(self) -> list[Entry]:
        return [
            Entry.model_validate(r)
            for r in await agent_entries(self.db, self.org, self.ws, self.agent)
        ]

    async def find(self, entry_id: str) -> AgentEnv:
        for row in await agent_entries(self.db, self.org, self.ws, self.agent):
            if row.id == entry_id:
                return row
        raise HTTPException(404, "Unknown environment entry")

    async def create(self, body: LocalEntry | Grant) -> Entry:
        if isinstance(body, Grant):
            if not self.ws:
                raise HTTPException(422, "Workspace required")
            source = await workspace_entry(self.db, self.org, self.ws, body.workspace_env_id)
            if source is None:
                raise HTTPException(404, "Workspace variable unavailable")
            row = AgentEnv(
                org_id=self.org,
                workspace_id=self.ws,
                agent_id=self.agent,
                workspace_env_id=source.id,
                env_name=source.env_name,
                is_secret=source.is_secret,
            )
        else:
            value = body.secret_value.get_secret_value()
            try:
                _validate_env_name(body.env_name)
                _validate_value_shape(body.is_secret, body.hosts, value, None)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            row = AgentEnv(
                org_id=self.org,
                workspace_id=self.ws,
                agent_id=self.agent if self.ws else None,
                source_id=None if self.ws else self.agent,
                env_name=body.env_name,
                is_secret=body.is_secret,
                hosts=body.hosts,
                header_names=body.header_names or None,
            )
            row.credential_id = await build_credential_service(
                self.db, self.backend, org_id=self.org, actor_user_id=self.actor
            ).stage_create(kind=SANDBOX_ENV_KIND, name=f"agent:{row.id}", plaintext=value)
        if any(
            e.env_name == row.env_name and e.workspace_env_id == row.workspace_env_id
            for e in await self.list()
        ):
            raise HTTPException(409, "Variable already exists")
        self.db.add(row)
        await self.db.commit()
        return Entry.model_validate(row)

    async def rotate(self, entry_id: str, body: Rotation) -> Entry:
        row = await self.find(entry_id)
        if not row.credential_id:
            raise HTTPException(422, "Rotate shared variables in their workspace")
        await build_credential_service(
            self.db, self.backend, org_id=self.org, actor_user_id=self.actor
        ).stage_update(
            credential_id=row.credential_id, plaintext=body.secret_value.get_secret_value()
        )
        await self.db.commit()
        return Entry.model_validate(row)

    async def remove(self, entry_id: str) -> None:
        row = await self.find(entry_id)
        await self.db.delete(row)
        await self.db.flush()
        if row.credential_id:
            await build_credential_service(
                self.db, self.backend, org_id=self.org, actor_user_id=self.actor
            ).stage_delete(credential_id=row.credential_id)
        await self.db.commit()


async def workspace_owner(
    agent_id: str,
    ctx: Annotated[RequestContext, Depends(require_admin)],
    db: Session,
    backend: Backend,
) -> Environment:
    role = await RoleRepository(db, org_id=ctx.org_id, workspace_id=ctx.workspace_id).locked(
        agent_id
    )
    if not role or role.source_agent_id or role.kind not in ("supervisor", "native"):
        raise HTTPException(404, "Agent unavailable")
    return Environment(db, backend, ctx.org_id, ctx.workspace_id, agent_id, ctx.user.id)


async def org_owner(
    agent_id: str, user: Annotated[User, Depends(require_org_admin)], db: Session, backend: Backend
) -> Environment:
    org = await resolve_unambiguous_admin_org_id(user, db)
    try:
        role = await OrganizationAgents(db, org, user.id).locked(agent_id)
    except LookupError as exc:
        raise HTTPException(404, "Agent unavailable") from exc
    if role.kind not in ("supervisor", "native"):
        raise HTTPException(404, "Agent unavailable")
    return Environment(db, backend, org, None, agent_id, user.id)


WorkspaceEnv = Annotated[Environment, Depends(workspace_owner)]
OrgEnv = Annotated[Environment, Depends(org_owner)]


@router.get("/ws/{workspace_id}/agents/{agent_id}/environment")
async def list_workspace_env(owner: WorkspaceEnv) -> list[Entry]:
    return await owner.list()


@router.post("/ws/{workspace_id}/agents/{agent_id}/environment", status_code=201)
async def create_workspace_env(owner: WorkspaceEnv, body: LocalEntry | Grant) -> Entry:
    return await owner.create(body)


@router.patch("/ws/{workspace_id}/agents/{agent_id}/environment/{entry_id}")
async def rotate_workspace_env(entry_id: str, owner: WorkspaceEnv, body: Rotation) -> Entry:
    return await owner.rotate(entry_id, body)


@router.delete("/ws/{workspace_id}/agents/{agent_id}/environment/{entry_id}", status_code=204)
async def delete_workspace_env(entry_id: str, owner: WorkspaceEnv) -> None:
    await owner.remove(entry_id)


@router.get("/admin/agents/{agent_id}/environment")
async def list_organization_env(owner: OrgEnv) -> list[Entry]:
    return await owner.list()


@router.post("/admin/agents/{agent_id}/environment", status_code=201)
async def create_organization_env(owner: OrgEnv, body: LocalEntry) -> Entry:
    return await owner.create(body)


@router.patch("/admin/agents/{agent_id}/environment/{entry_id}")
async def rotate_organization_env(entry_id: str, owner: OrgEnv, body: Rotation) -> Entry:
    return await owner.rotate(entry_id, body)


@router.delete("/admin/agents/{agent_id}/environment/{entry_id}", status_code=204)
async def delete_organization_env(entry_id: str, owner: OrgEnv) -> None:
    await owner.remove(entry_id)
