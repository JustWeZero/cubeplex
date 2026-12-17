"""UserManager and fastapi_users instance."""

import re
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi_users import BaseUserManager, FastAPIUsers
from fastapi_users.db import SQLAlchemyUserDatabase
from fastapi_users.exceptions import InvalidPasswordException
from fastapi_users.schemas import BaseUserCreate
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.auth.db import get_user_db
from cubeplex.auth.jwt import auth_backend
from cubeplex.config import config
from cubeplex.models import User, Workspace
from cubeplex.models.organization import Organization
from cubeplex.sandbox.scope import WorkspaceSandboxMode

_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_SLUG_DEDUP = re.compile(r"-{2,}")
_SLUG_MAX = 31


def _slugify_org_name(name: str) -> str:
    """Convert an org name → URL-safe slug (max 31 chars)."""
    lowered = name.strip().lower()
    raw = _SLUG_RE.sub("-", lowered)
    deduped = _SLUG_DEDUP.sub("-", raw).strip("-")
    if not deduped:
        return "org"
    return deduped[:_SLUG_MAX].rstrip("-")


async def _allocate_org_slug(session: AsyncSession, base: str) -> str:
    """Pick a slug not already taken; append -2, -3, ... if needed."""
    import sqlalchemy as sa

    from cubeplex.models.organization import Organization

    base = base[:27]  # reserve room for -NNN suffix within 32-char limit
    candidate = base
    n = 2
    while True:
        existing = await session.execute(
            sa.select(Organization).where(Organization.slug == candidate)  # type: ignore[arg-type]
        )
        if existing.scalar_one_or_none() is None:
            return candidate
        candidate = f"{base}-{n}"
        n += 1


async def _install_preinstalled_skills(session: AsyncSession, *, org_id: str, user_id: str) -> None:
    """Auto-install all non-deprecated preinstalled skills for a newly created org."""
    from cubeplex.repositories.skill import OrgSkillInstallRepository, SkillRepository

    try:
        skills = await SkillRepository(session).list_visible_for_org(org_id, source="preinstalled")
    except Exception as e:
        logger.warning("Failed to list preinstalled skills: {}", e)
        return
    installs = OrgSkillInstallRepository(session)
    for skill in skills:
        try:
            await installs.upsert(
                org_id=org_id,
                skill_id=skill.id,
                installed_version=skill.current_version,
                installed_by_user_id=user_id,
                auto_bind=True,
            )
        except Exception:
            logger.warning(
                "Failed to auto-install preinstalled skill {} for org {}", skill.name, org_id
            )


async def _install_preinstalled_skills_safe(
    session: AsyncSession, *, org_id: str, user_id: str
) -> None:
    """Wrap _install_preinstalled_skills; log and swallow on failure."""
    try:
        await _install_preinstalled_skills(session, org_id=org_id, user_id=user_id)
    except Exception:
        logger.warning(
            "Failed to auto-install preinstalled skills for new org {}; skipping",
            org_id,
        )


async def _bootstrap_org_and_workspace(
    session: AsyncSession,
    *,
    user_id: str,
    org_name: str,
    org_slug: str,
    workspace_name: str,
    sandbox_mode: WorkspaceSandboxMode = "per_user",
) -> tuple[Organization, Workspace]:
    """Full first-owner bootstrap: org + workspace + memberships + AgentConfig + MCP + skills."""
    from cubeplex.mcp.workspace_bootstrap import enroll_workspace_in_org_wide_mcp
    from cubeplex.models import OrgRole, Role
    from cubeplex.models.agent_config import AgentConfig
    from cubeplex.repositories import (
        MembershipRepository,
        OrganizationMembershipRepository,
        OrganizationRepository,
        WorkspaceRepository,
    )

    org = await OrganizationRepository(session).create(name=org_name, slug=org_slug)
    await OrganizationMembershipRepository(session).grant(
        user_id=user_id, org_id=org.id, role=OrgRole.OWNER
    )
    ws = await WorkspaceRepository(session).create(
        org_id=org.id, name=workspace_name, sandbox_mode=sandbox_mode
    )
    await MembershipRepository(session).grant(user_id=user_id, workspace_id=ws.id, role=Role.ADMIN)
    session.add(AgentConfig(org_id=org.id, workspace_id=ws.id))
    await enroll_workspace_in_org_wide_mcp(
        session, org_id=org.id, workspace_id=ws.id, actor_user_id=user_id
    )
    await session.flush()
    await _install_preinstalled_skills_safe(session, org_id=org.id, user_id=user_id)
    return org, ws


async def _bootstrap_workspace_in_org(
    session: AsyncSession,
    *,
    user_id: str,
    org_id: str,
    workspace_name: str,
    sandbox_mode: WorkspaceSandboxMode = "per_user",
) -> Workspace:
    """Create a workspace in an existing org for a user who already has an org membership."""
    from cubeplex.mcp.workspace_bootstrap import enroll_workspace_in_org_wide_mcp
    from cubeplex.models import Role
    from cubeplex.models.agent_config import AgentConfig
    from cubeplex.repositories import MembershipRepository, WorkspaceRepository

    ws = await WorkspaceRepository(session).create(
        org_id=org_id, name=workspace_name, sandbox_mode=sandbox_mode
    )
    await MembershipRepository(session).grant(user_id=user_id, workspace_id=ws.id, role=Role.ADMIN)
    session.add(AgentConfig(org_id=org_id, workspace_id=ws.id))
    await enroll_workspace_in_org_wide_mcp(
        session, org_id=org_id, workspace_id=ws.id, actor_user_id=user_id
    )
    await session.flush()
    await _install_preinstalled_skills_safe(session, org_id=org_id, user_id=user_id)
    return ws


class UserManager(BaseUserManager[User, str]):
    reset_password_token_secret = config.get("auth.jwt_secret", "CHANGE_ME")
    verification_token_secret = config.get("auth.jwt_secret", "CHANGE_ME")

    def parse_id(self, value: object) -> str:
        # uuid7 strings, not UUIDs
        return str(value)

    async def validate_password(
        self,
        password: str,
        user: BaseUserCreate | User,
    ) -> None:
        """Override the fastapi-users no-op. Backend is authoritative."""
        from cubeplex.auth.password_policy import validate_password_from_config

        result = validate_password_from_config(password)
        if not result.ok:
            # reason carries the structured per-rule error keys for the API layer.
            raise InvalidPasswordException(reason=result.errors)

    async def on_after_register(self, user: User, request: Request | None = None) -> None:
        logger.info("User registered: {}", user.email)
        session = self.user_db.session  # type: ignore[attr-defined]

        mode = request.app.state.deployment_mode if request is not None else "multi_tenant"
        if mode == "single_tenant":
            await self._on_register_single_tenant(user=user, session=session)
        else:
            await self._on_register_multi_tenant(user=user, session=session)

        from cubeplex.plugins.audit import audit_log

        await audit_log(
            action="auth.register",
            user_id=user.id,
            ip=request.client.host if request and request.client else None,
            user_agent=request.headers.get("user-agent") if request else None,
        )

        # Verification email is no longer sent here — the register endpoint
        # issues an OTP when email verification is enabled (Task 5).

    async def _on_register_multi_tenant(self, *, user: User, session: AsyncSession) -> None:
        """multi_tenant: register creates the user only; onboarding bootstraps."""
        user._default_workspace_id = None

    async def _on_register_single_tenant(
        self,
        *,
        user: User,
        session: AsyncSession,
    ) -> None:
        """Registration only joins an initialized organization."""
        from cubeplex.auth.singleton_org import get_singleton_org_id
        from cubeplex.models import OrgRole
        from cubeplex.repositories import OrganizationMembershipRepository

        singleton_org_id = await get_singleton_org_id(session)
        if singleton_org_id is None:
            await self._best_effort_cleanup_register(user=user, org=None, session=session)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="REGISTER_BOOTSTRAP_FAILED",
            )

        try:
            await OrganizationMembershipRepository(session).grant(
                user_id=user.id, org_id=singleton_org_id, role=OrgRole.MEMBER
            )
            ws = await _bootstrap_workspace_in_org(
                session, user_id=user.id, org_id=singleton_org_id, workspace_name="Personal"
            )
        except Exception as exc:
            await self._best_effort_cleanup_register(user=user, org=None, session=session)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="REGISTER_BOOTSTRAP_FAILED",
            ) from exc
        user._default_workspace_id = ws.id

    async def _best_effort_cleanup_register(
        self,
        *,
        user: User,
        org: Organization | None,
        session: AsyncSession,
    ) -> None:
        """Best-effort delete of user (and org if provided) rows on registration failure."""
        from sqlalchemy import delete

        from cubeplex.models import User as UserModel

        try:
            if org is not None:
                await session.execute(
                    delete(Organization).where(Organization.id == org.id)  # type: ignore[arg-type]
                )
            await session.execute(
                delete(UserModel).where(UserModel.id == user.id)  # type: ignore[arg-type]
            )
            await session.commit()
        except Exception:
            await session.rollback()

    async def on_after_login(
        self,
        user: User,
        request: Request | None = None,
        response: Response | None = None,
    ) -> None:
        from cubeplex.plugins.audit import audit_log

        await audit_log(
            action="auth.login",
            user_id=user.id,
            ip=request.client.host if request and request.client else None,
            user_agent=request.headers.get("user-agent") if request else None,
        )

    async def on_after_forgot_password(
        self, user: User, token: str, request: Request | None = None
    ) -> None:
        from cubeplex.services.email import get_email_service

        base_url = config.get("frontend_base_url", "http://localhost:3000")
        reset_url = f"{base_url}/reset-password?token={token}"
        try:
            await get_email_service().send(
                to=user.email,
                subject="Reset your cubeplex password",
                template="password_reset",
                context={"reset_url": reset_url, "email": user.email},
            )
        except Exception:
            logger.warning("Failed to send password reset email to {}", user.email)

    async def on_after_request_verify(
        self, user: User, token: str, request: Request | None = None
    ) -> None:
        """No-op — magic-link verification was replaced by OTP (Task 5)."""


async def get_user_manager(
    user_db: Annotated[SQLAlchemyUserDatabase[User, str], Depends(get_user_db)],
) -> AsyncIterator[UserManager]:
    yield UserManager(user_db)


fastapi_users = FastAPIUsers[User, str](get_user_manager, [auth_backend])
