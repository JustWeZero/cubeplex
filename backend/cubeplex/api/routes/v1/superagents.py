"""Organization publishing and workspace consumption have distinct authorization paths."""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import (
    require_admin,
    require_member,
    require_org_admin,
    resolve_unambiguous_admin_org_id,
)
from cubeplex.credentials.dependencies import get_encryption_backend
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db import get_session
from cubeplex.models import User, Workspace
from cubeplex.models.agent_role import AgentDefinition, OrganizationAgent
from cubeplex.repositories.agent_access import distributed
from cubeplex.services.agent_profiles import (
    Data,
    Draft,
    External,
    Policy,
    Profile,
    Profiles,
    draft_of,
)
from cubeplex.services.profile_distribution import Confirm, Target, distribution

router = APIRouter(tags=["superagents"])
Session = Annotated[AsyncSession, Depends(get_session)]
Backend = Annotated[EncryptionBackend, Depends(get_encryption_backend)]
Member = Annotated[RequestContext, Depends(require_member)]
Admin = Annotated[RequestContext, Depends(require_admin)]


async def organization(
    user: Annotated[User, Depends(require_org_admin)], session: Session, backend: Backend
) -> Profiles:
    return Profiles(
        session, backend, await resolve_unambiguous_admin_org_id(user, session), user.id
    )


def workspace(ctx: Member, session: Session, backend: Backend) -> Profiles:
    return Profiles(session, backend, ctx.org_id, ctx.user.id, ctx.workspace_id)


Org = Annotated[Profiles, Depends(organization)]
Local = Annotated[Profiles, Depends(workspace)]


@router.get("/admin/agent-workspaces")
async def targets(s: Org) -> list[Data]:
    rows = await s.db.scalars(
        select(Workspace)
        .where(
            Workspace.org_id == s.org,
            col(Workspace.archived_at).is_(None),
            col(Workspace.deletion_pending_at).is_(None),
        )
        .order_by(col(Workspace.name))
    )
    return [{"id": row.id, "name": row.name} for row in rows]


Notes = Annotated[str, Body(embed=True, max_length=2000)]


def organization_routes(path: str, kinds: tuple[str, ...]) -> None:
    async def lookup(agent_id: str, s: Org) -> OrganizationAgent:
        row = await s.definition(agent_id, kinds)
        assert isinstance(row, OrganizationAgent)
        return row

    Source = Annotated[OrganizationAgent, Depends(lookup)]

    @router.get(path)
    async def catalog(s: Org) -> list[Data]:
        rows = await s.db.scalars(
            select(OrganizationAgent).where(
                OrganizationAgent.org_id == s.org, col(OrganizationAgent.kind).in_(kinds)
            )
        )
        return [await s.managed(r) for r in rows]

    @router.get(path + "/{agent_id}")
    async def details(s: Org, row: Source) -> Data:
        return await s.managed(row)

    @router.put(path + "/{agent_id}/draft")
    async def edit(s: Org, row: Source, body: Draft) -> Data:
        if isinstance(body, External) != (row.kind == "external"):
            raise HTTPException(422, "Wrong agent kind")
        row.draft = body.model_dump()
        return await s.save(row)

    @router.post(path + "/{agent_id}/preview")
    async def preview(s: Org, row: Source) -> Data:
        return await s.checked(row, draft_of(row.draft))

    @router.post(path + "/{agent_id}/publish")
    async def publish(s: Org, row: Source, notes: Notes = "") -> Data:
        return await s.publish(row, notes)

    @router.post(path + "/{agent_id}/revisions/{revision_id}/restore")
    async def restore(s: Org, row: Source, revision_id: str) -> Data:
        return await s.restore(row, revision_id)

    @router.post(path + "/{agent_id}/distribution/preview")
    async def plan(s: Org, row: Source, body: Target) -> Data:
        return await distribution(s, row, body)

    @router.put(path + "/{agent_id}/distribution")
    async def apply(s: Org, row: Source, body: Confirm) -> Data:
        return await distribution(s, row, body)


A = "/admin/superagents"
W = "/ws/{workspace_id}/superagents"
E = "/ws/{workspace_id}/external-workers"
organization_routes(A, ("supervisor",))
organization_routes("/admin/agents", ("native", "external"))


@router.post(A)
async def create_supervisor(s: Org, body: Profile) -> Data:
    return await s.create("supervisor", body)


@router.post("/admin/agents")
async def create_worker(s: Org, body: Draft) -> Data:
    return await s.create("external" if isinstance(body, External) else "native", body)


@router.post(W)
async def create_private(ctx: Admin, s: Local, body: Profile) -> Data:
    return await s.create("supervisor", body)


@router.post(E)
async def create_external(ctx: Admin, s: Local, body: External) -> Data:
    return await s.create("external", body)


def restriction(path: str, kind: str) -> None:
    @router.put(path)
    async def restrict(ctx: Admin, s: Local, agent_id: str, body: Policy) -> Policy:
        row = await s.definition(agent_id, (kind,))
        assert isinstance(row, AgentDefinition)
        if not row.source_agent_id:
            raise HTTPException(422, "Edit the private draft policy")
        try:
            await s.dist.restrict(
                row.source_agent_id,
                s.actor,
                enabled=body.enabled,
                access=body.member_access,
                user_ids=body.allowed_user_ids,
            )
        except LookupError as exc:
            raise HTTPException(404, "Unknown agent or member") from exc
        await s.db.commit()
        return body


restriction(W + "/{agent_id}/policy", "supervisor")
restriction(E + "/{agent_id}/policy", "external")
restriction("/ws/{workspace_id}/agents/{agent_id}/restriction", "native")


@router.get("/ws/{workspace_id}/distributed-workers")
async def distributed_workers(ctx: Admin, s: Local) -> list[Data]:
    await s.dist.refresh_catalog(s.actor, "native")
    await s.db.commit()
    sources = set(
        await s.db.scalars(
            select(OrganizationAgent.id).where(
                OrganizationAgent.org_id == s.org,
                OrganizationAgent.kind == "native",
                distributed(s.org, ctx.workspace_id),
            )
        )
    )
    result = []
    for row in await s.roles.list(limit=10000):
        if row.source_agent_id in sources:
            info = await s.public(row, admin=True)
            if info:
                result.append(info)
    return result


def workspace_routes(path: str, kind: str) -> None:
    async def lookup(agent_id: str, s: Local) -> AgentDefinition:
        row = await s.definition(agent_id, (kind,))
        assert isinstance(row, AgentDefinition)
        if row.source_agent_id:
            current = await s.dist.resolve(row.source_agent_id, s.actor)
            if not current:
                raise HTTPException(404, "Agent unavailable")
        return row

    async def private(agent_id: str, ctx: Admin, s: Local) -> AgentDefinition:
        row = await lookup(agent_id, s)
        if row.source_agent_id:
            raise HTTPException(404)
        return row

    Private = Annotated[AgentDefinition, Depends(private)]
    LocalRow = Annotated[AgentDefinition, Depends(lookup)]

    @router.get(path)
    async def catalog(ctx: Member, s: Local) -> list[Data]:
        await s.dist.refresh_catalog(s.actor, kind)
        await s.db.commit()
        rows = await s.roles.list(limit=10000)
        result = []
        for row in rows:
            if row.kind != kind:
                continue
            info = await s.public(row)
            if info:
                result.append(info)
        return result

    @router.get(path + "/manage")
    async def management(ctx: Admin, s: Local) -> list[Data]:
        await s.dist.refresh_catalog(s.actor, kind)
        await s.db.commit()
        result = []
        for row in await s.roles.list(limit=10000):
            if row.kind != kind:
                continue
            if not row.source_agent_id:
                item = await s.managed(row)
                live = await s.public(row, admin=True)
                if live:
                    item.update(available=live["available"], is_default=live["is_default"])
                result.append(item)
            elif await s.db.scalar(
                select(OrganizationAgent.id).where(
                    OrganizationAgent.id == row.source_agent_id,
                    distributed(s.org, ctx.workspace_id),
                )
            ):
                info = await s.public(row, admin=True)
                if info:
                    result.append(info)
        return result

    @router.get(path + "/{agent_id}/manage")
    async def authoring(s: Local, row: Private) -> Data:
        return await s.managed(row)

    @router.post(path + "/{agent_id}/copy")
    async def copy(ctx: Admin, s: Local, row: LocalRow, connection_id: str | None = None) -> Data:
        if not row.source_agent_id or not row.active_revision_id:
            raise HTTPException(404)
        revision = await s.roles.revision(row.id, row.active_revision_id)
        draft = draft_of(revision.snapshot)
        if isinstance(draft, External):
            if not connection_id:
                raise HTTPException(422, "Choose a private connection")
            draft.connection_id = connection_id
            draft.policy = Policy()
            external = await s.dist.copy_private(row.source_agent_id, s.actor)
            await s.checked(external, draft)
            external.draft = draft.model_dump()
            return await s.save(external)
        try:
            draft.worker_ids = [(await s.worker(key, True)).id for key in draft.worker_ids]
        except ValueError as exc:
            raise HTTPException(422, "Worker unavailable") from exc
        draft.env_ids = []
        draft.policy = Policy()
        private_row = await s.dist.copy_private(row.source_agent_id, s.actor)
        await s.checked(private_row, draft)
        private_row.draft = draft.model_dump()
        return await s.save(private_row)

    @router.get(path + "/{agent_id}")
    async def details(ctx: Member, s: Local, row: LocalRow) -> Data:
        info = await s.public(row)
        if not info:
            raise HTTPException(404)
        await s.db.commit()
        return info

    @router.put(path + "/{agent_id}/draft")
    async def edit(s: Local, row: Private, body: Draft) -> Data:
        if isinstance(body, External) != (kind == "external"):
            raise HTTPException(422, "Wrong agent kind")
        row.draft = body.model_dump()
        return await s.save(row)

    @router.post(path + "/{agent_id}/publish")
    async def publish(s: Local, row: Private, notes: Notes = "") -> Data:
        return await s.publish(row, notes)

    @router.post(path + "/{agent_id}/preview")
    async def preview(s: Local, row: Private) -> Data:
        return await s.checked(row, draft_of(row.draft))

    @router.post(path + "/{agent_id}/revisions/{revision_id}/restore")
    async def restore(s: Local, row: Private, revision_id: str) -> Data:
        return await s.restore(row, revision_id)


workspace_routes(W, "supervisor")
workspace_routes(E, "external")


@router.put(W + "/{agent_id}/default")
async def set_default(ctx: Admin, s: Local, agent_id: str) -> Data:
    row = await s.definition(agent_id, ("supervisor",))
    assert isinstance(row, AgentDefinition)
    if row.source_agent_id and not await s.dist.resolve(row.source_agent_id, s.actor):
        raise HTTPException(404)
    info = await s.public(row)
    if not info or not info["available"]:
        raise HTTPException(422, "Assistant unavailable")
    ws = await s.workspace()
    ws.default_superagent_id = row.id
    await s.db.commit()
    return {"default_superagent_id": agent_id}


@router.get(W + "/{agent_id}/workers")
async def workers(ctx: Member, s: Local, agent_id: str) -> list[Data]:
    role = await s.roles.for_use(agent_id, s.actor)
    if not role or role.kind != "supervisor" or not role.active_revision_id:
        raise HTTPException(404)
    revision = await s.roles.revision(role.id, role.active_revision_id)
    try:
        allowed = await s.authorized_workers(role, revision)
    except ValueError as exc:
        raise HTTPException(404, "Assistant unavailable") from exc
    result = []
    # The published assistant requires every selected Worker, unlike an in-flight task.
    if not revision.snapshot.get("legacy_worker_pool") and len(allowed) != len(
        revision.snapshot.get("worker_ids", [])
    ):
        raise HTTPException(404, "Assistant unavailable")
    for agent in allowed:
        assert agent.active_revision_id
        data = (await s.roles.revision(agent.id, agent.active_revision_id)).snapshot
        result.append(
            {
                "id": agent.id,
                "kind": agent.kind,
                "name": data["name"],
                "description": data.get("description", ""),
                "input_fields": list((data.get("input_schema") or {}).get("properties") or {})[:10],
            }
        )
    await s.db.commit()
    return result
