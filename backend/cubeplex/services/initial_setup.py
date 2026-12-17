"""Single-tenant first installation. No repository commits inside the claim transaction."""

import hashlib
import hmac
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import SQLModel, col

from cubeplex.auth.email_otp import is_email_verification_enabled, verify_otp
from cubeplex.auth.password_policy import validate_password_from_config
from cubeplex.auth.singleton_org import acquire_setup_lock
from cubeplex.auth.users import UserManager
from cubeplex.config import config, env
from cubeplex.models import (
    AgentConfig,
    InitialSetup,
    Membership,
    Organization,
    OrganizationMembership,
    OrgRole,
    OrgSkillInstall,
    Role,
    Skill,
    User,
    Workspace,
)

SetupState = Literal["required", "ready", "recovery", "not_applicable"]
ORG = "default-org"
WS = "default-ws"


def needs_key() -> bool:
    return env not in ("development", "test") or bool(config.get("auth.setup_key_sha256"))


async def _used(session: AsyncSession) -> bool:
    # Check even tables whose workspace/organization references are not foreign keys.
    checks = [
        exists().select_from(table).where(or_(*columns))
        for table in SQLModel.metadata.tables.values()
        if table.name not in {"workspaces", "agent_configs", "org_skill_installs"}
        if (
            columns := [
                table.c[key].is_not(None)
                for key in ("org_id", "workspace_id", "owner_org_id")
                if key in table.c
            ]
        )
    ]
    # Startup may already have reconciled the system catalog into default-org.
    checks.append(
        select(OrgSkillInstall)
        .join(Skill)
        .where(
            or_(
                col(OrgSkillInstall.org_id) != ORG,
                col(OrgSkillInstall.workspace_id).is_not(None),
                col(OrgSkillInstall.installed_by_user_id).is_not(None),
                col(OrgSkillInstall.auto_bind).is_(False),
                col(Skill.source) != "preinstalled",
            )
        )
        .exists()
    )
    return bool(await session.scalar(select(or_(*checks))))


async def setup_state(session: AsyncSession, mode: str) -> SetupState:
    if mode != "single_tenant":
        return "not_applicable"
    owner = (
        select(OrganizationMembership)
        .join(User)
        .where(
            col(OrganizationMembership.role) == OrgRole.OWNER,
            col(User.is_active).is_(True),
            col(User.deletion_pending_at).is_(None),
        )
    )
    if await session.scalar(owner.limit(1)):
        return "ready"
    if await session.scalar(select(InitialSetup).limit(1)):
        return "recovery"
    orgs = (await session.scalars(select(Organization).limit(2))).all()
    spaces = (await session.scalars(select(Workspace).limit(2))).all()
    agents = (await session.scalars(select(AgentConfig).limit(2))).all()
    if orgs or spaces or agents:
        if not (len(orgs) == len(spaces) == len(agents) == 1):
            return "recovery"
        org, ws, agent = orgs[0], spaces[0], agents[0]
        if (
            (org.id, org.name, org.slug) != (ORG, "Default", "default")
            or (ws.id, ws.org_id, ws.name) != (WS, ORG, "Default Workspace")
            or ws.archived_at
            or ws.deletion_pending_at
            or ws.sandbox_mode != "per_user"
            or (agent.org_id, agent.workspace_id) != (ORG, WS)
            or agent.system_prompt
            or agent.model_id
            or not agent.memory_enabled
            or any(row.created_at != row.updated_at for row in (org, ws, agent))
        ):
            return "recovery"
    users = (await session.scalars(select(User).limit(2))).all()
    if len(users) > 1 or (users and (not users[0].is_active or users[0].deletion_pending_at)):
        return "recovery"
    return "recovery" if await _used(session) else "required"


async def require_initialized(session: AsyncSession, mode: str) -> None:
    if await setup_state(session, mode) in {"required", "recovery"}:
        raise HTTPException(409, "setup_required")


async def claim(
    session: AsyncSession,
    mode: str,
    manager: UserManager,
    actor: User | None,
    *,
    org_name: str,
    org_slug: str,
    workspace_name: str,
    email: str,
    password: str,
    display_name: str,
    setup_key: str,
    otp: str,
) -> tuple[User, str]:
    if mode != "single_tenant" or not await acquire_setup_lock(session):
        raise HTTPException(409, "setup_unavailable")
    if await setup_state(session, mode) != "required":
        raise HTTPException(409, "setup_unavailable")
    digest = str(config.get("auth.setup_key_sha256") or "")
    if needs_key():
        if (
            not digest
            or not digest.isascii()
            or not setup_key
            or not hmac.compare_digest(hashlib.sha256(setup_key.encode()).hexdigest(), digest)
        ):
            raise HTTPException(403, "invalid_setup_key")
    user = await session.scalar(select(User))
    if user:
        if actor is None or actor.id != user.id or email.casefold() != user.email.casefold():
            raise HTTPException(409, "setup_login_required")
        if not manager.password_helper.verify_and_update(password, user.hashed_password)[0]:
            raise HTTPException(403, "invalid_credentials")
    else:
        rules = validate_password_from_config(password)
        if not rules.ok:
            raise HTTPException(400, {"code": "weak_password", "errors": rules.errors})
        user = User(email=email, hashed_password=manager.password_helper.hash(password))
    if is_email_verification_enabled() and not user.is_verified:
        if not otp.isascii() or not otp.isdigit() or not (await verify_otp(email, otp)).ok:
            raise HTTPException(400, "invalid_otp")
    user.is_verified = True
    user.display_name = display_name
    session.add(user)
    org = await session.get(Organization, ORG)
    if not org:
        org = Organization(name=org_name, slug=org_slug)
    org.name, org.slug = org_name, org_slug
    session.add(org)
    await session.flush()
    ws = await session.get(Workspace, WS)
    if ws:
        ws.name = workspace_name
    else:
        ws = Workspace(org_id=org.id, name=workspace_name)
        session.add(ws)
        await session.flush()
        session.add(AgentConfig(org_id=org.id, workspace_id=ws.id))
    org.public_workspace_id = ws.id
    ws.sandbox_mode = "per_user"
    session.add(OrganizationMembership(user_id=user.id, org_id=org.id, role=OrgRole.OWNER))
    session.add(Membership(user_id=user.id, workspace_id=ws.id, role=Role.ADMIN))
    session.add(
        InitialSetup(
            org_id=org.id, workspace_id=ws.id, user_id=user.id, consumed_key_sha256=digest or None
        )
    )
    await session.commit()
    workspace_id = ws.id
    session.expunge(user)
    await reconcile_defaults(session)
    return user, workspace_id


async def reconcile_defaults(session: AsyncSession) -> None:
    """Retry failed catalog provisioning on startup without reverting admin choices."""
    from loguru import logger

    from cubeplex.mcp.workspace_bootstrap import enroll_workspace_in_org_wide_mcp
    from cubeplex.repositories.skill import (
        OrgPreinstalledTombstoneRepository,
        OrgSkillInstallRepository,
        SkillRepository,
    )

    try:
        receipt = await session.scalar(
            select(InitialSetup)
            .where(col(InitialSetup.defaults_pending).is_(True))
            .with_for_update(skip_locked=True)
        )
        if receipt is None:
            return
        org_id = receipt.org_id
        await enroll_workspace_in_org_wide_mcp(
            session,
            org_id=org_id,
            workspace_id=receipt.workspace_id,
            actor_user_id=receipt.user_id,
        )
        installs = OrgSkillInstallRepository(session)
        tombstones = OrgPreinstalledTombstoneRepository(session)
        for skill in await SkillRepository(session).list_visible_for_org(
            org_id, source="preinstalled"
        ):
            if await installs.get(org_id, skill.id) or await tombstones.get(org_id, skill.id):
                continue
            session.add(
                OrgSkillInstall(
                    org_id=org_id,
                    skill_id=skill.id,
                    installed_version=skill.current_version,
                    installed_by_user_id=receipt.user_id,
                    auto_bind=True,
                )
            )
        receipt.defaults_pending = False
        await session.commit()
    except Exception:
        await session.rollback()
        logger.warning("Initial workspace defaults pending; will retry on next startup")
