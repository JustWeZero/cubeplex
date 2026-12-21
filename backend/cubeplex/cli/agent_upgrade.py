"""Offline, restartable Agent Center upgrade. Default to a read-only inventory."""

import argparse
import asyncio
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.api.app import _build_encryption_backend
from cubeplex.db import async_session_maker
from cubeplex.llm.direct import DirectModel
from cubeplex.models import (
    Conversation,
    Membership,
    Organization,
    OrganizationMembership,
    User,
    Workspace,
)
from cubeplex.models.agent_config import AgentConfig
from cubeplex.models.agent_role import AgentDefinition, AgentPolicy, AgentRevision
from cubeplex.prompts.system import BASE_SYSTEM_PROMPT
from cubeplex.services.agent_profiles import Profile, Profiles

MARKER = "Agent Center legacy workspace import"


async def inventory(db: AsyncSession, org: str) -> dict[str, Any]:
    """Query only baseline columns, so the same report runs before and after expansion."""
    args = {"org": org}
    if not await db.scalar(text("SELECT 1 FROM organizations WHERE id=:org"), args):
        raise ValueError("Unknown organization")
    report: dict[str, Any] = {
        "org": org,
        "revision": await db.scalar(text("SELECT version_num FROM alembic_version")),
        "members": await db.scalar(
            text("SELECT count(*) FROM organization_memberships WHERE org_id=:org"), args
        ),
    }
    queries = {
        "spaces": "SELECT id FROM workspaces WHERE org_id=:org ORDER BY id",
        "roles": "SELECT user_id,role FROM organization_memberships WHERE org_id=:org",
        "attempts": "SELECT workspace_id,status,count(*) FROM execution_attempts "
        "WHERE org_id=:org GROUP BY workspace_id,status",
        "review": (
            "SELECT o.workspace_id,o.id,o.state,o.task_id,o.attempt_id,t.conversation_id,"
            "c.event_cursor,o.remote_id,o.binding_hash FROM external_operations o "
            "LEFT JOIN agent_tasks t ON t.id=o.task_id AND t.org_id=o.org_id "
            "AND t.workspace_id=o.workspace_id "
            "LEFT JOIN conversations c ON c.id=t.conversation_id AND c.org_id=t.org_id "
            "AND c.workspace_id=t.workspace_id "
            "WHERE o.org_id=:org AND o.state NOT IN ('success','cancelled','rejected','denied')"
        ),
    }
    for table in (
        "conversations",
        "agent_definitions",
        "agent_tasks",
        "agent_instances",
        "agent_revisions",
        "agent_policies",
        "external_operations",
    ):
        queries[table] = (
            f"SELECT workspace_id,count(*) FROM {table} WHERE org_id=:org GROUP BY workspace_id"
        )
    if await db.scalar(
        text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name='conversations' "
            "AND column_name='superagent_id'"
        )
    ):
        queries["remaining"] = (
            "SELECT workspace_id,count(*) FROM conversations WHERE "
            "org_id=:org AND multi_agent AND superagent_id IS NULL "
            "AND attributes->>'direct_agent_id' IS NULL GROUP BY workspace_id"
        )
        queries["public"] = "SELECT public_workspace_id FROM organizations WHERE id=:org"
    for key, sql in queries.items():
        report[key] = sorted(list(row) for row in await db.execute(text(sql), args))
    return report


async def provision(db: AsyncSession, org: str, admin: str) -> str:
    tenant = await db.get(Organization, org, with_for_update=True)
    members = (
        await db.execute(
            select(
                OrganizationMembership.user_id,
                OrganizationMembership.role,
                User.is_active,
                User.deletion_pending_at,
            )
            .join(User)
            .where(OrganizationMembership.org_id == org)
        )
    ).all()
    active = {uid: role for uid, role, enabled, pending in members if enabled and not pending}
    if not tenant or "owner" not in active.values():
        raise ValueError("Verify and recover the owner first")
    if active.get(admin) not in ("owner", "admin"):
        raise ValueError("Specify an active organization administrator")
    if tenant.public_workspace_id:
        existing = await db.get(Workspace, tenant.public_workspace_id)
        if (
            not existing
            or existing.org_id != org
            or existing.archived_at
            or existing.deletion_pending_at
        ):
            raise ValueError("Review existing public workspace")
        return existing.id
    public = Workspace(org_id=org, name="Public")
    db.add(public)
    await db.flush()
    tenant.public_workspace_id = public.id
    for uid, *_ in members:
        db.add(
            Membership(
                user_id=uid, workspace_id=public.id, role="admin" if uid == admin else "member"
            )
        )
    await db.flush()
    size = await db.scalar(
        text("SELECT count(*) FROM memberships WHERE workspace_id=:ws"), {"ws": public.id}
    )
    if size != len(members):
        raise ValueError("Membership count mismatch")
    return public.id


async def migrate_space(
    db: AsyncSession, org: str, ws: str, actor: str, choice: DirectModel | None, batch: int
) -> int:
    space = await db.get(Workspace, ws, with_for_update=True)
    if not space or space.org_id != org or batch < 1:
        raise ValueError("Review workspace and batch size")
    history = (
        await db.scalars(
            select(Conversation)
            .where(
                Conversation.org_id == org,
                Conversation.workspace_id == ws,
                col(Conversation.multi_agent).is_(True),
                col(Conversation.superagent_id).is_(None),
                col(Conversation.attributes)["direct_agent_id"].as_string().is_(None),
            )
            .order_by(Conversation.id)
            .limit(batch)
            .with_for_update()
        )
    ).all()
    if not history:
        return 0
    if space.default_superagent_id:
        existing = await db.get(AgentDefinition, space.default_superagent_id)
        rev = (
            await db.get(AgentRevision, existing.active_revision_id)
            if existing and existing.active_revision_id
            else None
        )
        if (
            not existing
            or existing.kind != "supervisor"
            or existing.source_agent_id
            or existing.org_id != org
            or existing.workspace_id != ws
            or not rev
            or rev.agent_id != existing.id
            or rev.version != 1
            or rev.notes != MARKER
            or not choice
            or rev.snapshot.get("model") != choice.model_dump()
        ):
            raise ValueError("Review conflicting default or model")
        key = existing.id
    else:
        if not choice:
            raise ValueError("Repair required: specify a verified workspace model")
        prompt = await db.scalar(
            select(AgentConfig.system_prompt).where(
                AgentConfig.org_id == org, AgentConfig.workspace_id == ws
            )
        )
        profile = Profile(
            name="Workspace assistant", system_prompt=prompt or BASE_SYSTEM_PROMPT, model=choice
        )
        role = AgentDefinition(org_id=org, workspace_id=ws, kind="supervisor", draft={})
        service = Profiles(db, _build_encryption_backend(), org, actor, ws)
        snapshot = await service.snapshot(role, profile)
        # Never materialize a union of user grants. Execution checks each local policy live.
        profile.worker_ids = list(
            await db.scalars(
                select(AgentDefinition.id)
                .join(AgentPolicy, col(AgentPolicy.agent_id) == AgentDefinition.id)
                .where(
                    AgentDefinition.org_id == org,
                    AgentDefinition.workspace_id == ws,
                    AgentDefinition.kind == "native",
                    col(AgentDefinition.source_agent_id).is_(None),
                    col(AgentDefinition.active_revision_id).is_not(None),
                    AgentPolicy.org_id == org,
                    AgentPolicy.workspace_id == ws,
                    col(AgentPolicy.enabled).is_(True),
                )
                .order_by(AgentDefinition.id)
            )
        )
        snapshot.update(worker_ids=profile.worker_ids, legacy_worker_pool=True)
        role.draft = profile.model_dump()
        db.add(role)
        await db.flush()
        key = role.id
        revision = AgentRevision(
            org_id=org,
            workspace_id=ws,
            agent_id=key,
            version=1,
            name=profile.name,
            notes=MARKER,
            snapshot=snapshot,
        )
        role.active_revision_id = revision.id
        db.add_all([revision, AgentPolicy(org_id=org, workspace_id=ws, agent_id=key)])
        space.default_superagent_id = key
    for item in history:
        item.superagent_id = key
    await db.flush()
    return len(history)


async def run(args: argparse.Namespace) -> None:
    async with async_session_maker() as db, db.begin():
        if not args.apply:
            await db.execute(text("SET TRANSACTION READ ONLY"))
        report = await inventory(db, args.org)
        if args.apply:
            if not args.admin:
                raise ValueError("Specify --admin")
            report["public_id"] = await provision(db, args.org, args.admin)
            if args.workspace:
                choice = (
                    DirectModel(provider_id=args.provider, model_id=args.model)
                    if args.provider and args.model
                    else None
                )
                report["bound"] = await migrate_space(
                    db, args.org, args.workspace, args.admin, choice, args.batch
                )
        result = await inventory(db, args.org)
        for key in (
            "members",
            "conversations",
            "agent_tasks",
            "attempts",
            "agent_instances",
            "external_operations",
            "review",
        ):
            if result[key] != report[key]:
                raise ValueError(f"Inventory changed: {key}")
        report.update(result)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--admin")
    parser.add_argument("--workspace")
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--batch", type=int, default=100)
    try:
        asyncio.run(run(parser.parse_args()))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
