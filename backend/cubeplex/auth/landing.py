"""Resolve sign-in destinations from current grants, never from workspace names."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.models import Membership, Organization, OrganizationMembership, Workspace


async def landing_workspace(
    session: AsyncSession, user_id: str, preferred: str | None = None, org_id: str | None = None
) -> str | None:
    query = (
        select(Workspace, OrganizationMembership, Organization)
        .select_from(Workspace)
        .join(Membership, col(Membership.workspace_id) == col(Workspace.id))
        .join(Organization, col(Organization.id) == col(Workspace.org_id))
        .join(
            OrganizationMembership,
            (col(OrganizationMembership.org_id) == col(Workspace.org_id))
            & (col(OrganizationMembership.user_id) == user_id),
        )
        .where(
            col(Membership.user_id) == user_id,
            col(Workspace.archived_at).is_(None),
            col(Workspace.deletion_pending_at).is_(None),
        )
        .order_by(
            col(OrganizationMembership.last_visited_at).desc().nulls_last(),
            col(OrganizationMembership.created_at),
            col(Workspace.org_id),
            col(Workspace.id),
        )
    )
    if org_id:
        query = query.where(col(Workspace.org_id) == org_id)
    targets = (await session.execute(query)).tuples().all()
    for ws, _, _org in targets:
        if ws.id == preferred:
            return ws.id
    for ws, member, _org in targets:
        if ws.id == member.last_workspace_id:
            return ws.id
    for ws, _, org in targets:
        if ws.id == org.public_workspace_id:
            return ws.id
    return targets[0][0].id if targets else None


async def remember_workspace(session: AsyncSession, user_id: str, workspace_id: str) -> None:
    ws = await session.get(Workspace, workspace_id)
    if ws:
        member = await session.get(OrganizationMembership, (user_id, ws.org_id))
        if member:
            member.last_workspace_id = workspace_id
            member.last_visited_at = datetime.now(UTC)
            await session.commit()
