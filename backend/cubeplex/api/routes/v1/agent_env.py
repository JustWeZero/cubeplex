"""Separate organization and workspace management for definition-owned variables."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import (
    require_admin,
    require_org_admin,
    resolve_unambiguous_admin_org_id,
)
from cubeplex.credentials.dependencies import get_encryption_backend
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db import get_session
from cubeplex.models import User
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.services.agent_distribution import OrganizationAgents
from cubeplex.services.agent_env import Entry, Environment, Grant, LocalEntry, Rotation

router = APIRouter(tags=["agent-environment"])
Session = Annotated[AsyncSession, Depends(get_session)]
Backend = Annotated[EncryptionBackend, Depends(get_encryption_backend)]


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
