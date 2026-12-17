from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.api.routes.v1._connection_validation import ConnectionRoute
from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import require_admin
from cubeplex.credentials.dependencies import build_credential_service, get_encryption_backend
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db import get_session
from cubeplex.repositories.external_connection import Connections
from cubeplex.services.external_connection import (
    ChangeConnection,
    CreateConnection,
    ExternalConnections,
    present,
)

router = APIRouter(
    route_class=ConnectionRoute,
    prefix="/ws/{workspace_id}/external-agents",
    tags=["ws-external-agents"],
)


def service(
    ctx: Annotated[RequestContext, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
    backend: Annotated[EncryptionBackend, Depends(get_encryption_backend)],
) -> ExternalConnections:
    vault = build_credential_service(db, backend, org_id=ctx.org_id, actor_user_id=ctx.user.id)
    return ExternalConnections(Connections(db, ctx.org_id, ctx.workspace_id), vault)


Manager = Annotated[ExternalConnections, Depends(service)]


@router.get("")
async def connections(manager: Manager) -> list[dict[str, Any]]:
    return await manager.list_all()


@router.post("", status_code=201)
async def create(manager: Manager, body: CreateConnection) -> dict[str, Any]:
    return await manager.create(body)


@router.get("/{key}")
async def read(key: str, manager: Manager) -> dict[str, Any]:
    return present(await manager.repo.get(key))


@router.patch("/{key}")
async def update(key: str, manager: Manager, body: ChangeConnection) -> dict[str, Any]:
    return await manager.update(key, body)


@router.get("/{key}/references")
async def references(key: str, manager: Manager) -> dict[str, list[str]]:
    await manager.repo.get(key)
    return await manager.repo.references(key)


@router.post("/{key}/check")
async def check(key: str, manager: Manager) -> dict[str, Any]:
    return await manager.check(key)


@router.delete("/{key}", status_code=204)
async def delete(key: str, manager: Manager) -> None:
    await manager.delete(key)
