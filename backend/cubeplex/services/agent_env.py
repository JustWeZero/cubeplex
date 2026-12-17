"""Definition-owned grants. Never merge a caller's ambient sandbox environment."""

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import Conversation, Credential, Membership, SandboxEnvVar
from cubeplex.models.agent_role import AgentInstance
from cubeplex.models.sandbox_env import AgentEnv
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.services.sandbox_env import SANDBOX_ENV_KIND, ResolvedEnv


async def agent_entries(
    db: AsyncSession, org_id: str, workspace_id: str | None, agent_id: str
) -> Sequence[AgentEnv]:
    query = (
        select(AgentEnv)
        .where(
            AgentEnv.org_id == org_id,
            AgentEnv.workspace_id == workspace_id,
            AgentEnv.agent_id == agent_id if workspace_id else AgentEnv.source_id == agent_id,
        )
        .execution_options(populate_existing=True)
    )
    return (await db.scalars(query)).all()


async def workspace_entry(
    db: AsyncSession, org_id: str, workspace_id: str, entry_id: str
) -> SandboxEnvVar | None:
    row: SandboxEnvVar | None = await db.scalar(
        select(SandboxEnvVar)
        .where(
            SandboxEnvVar.id == entry_id,
            SandboxEnvVar.org_id == org_id,
            SandboxEnvVar.workspace_id == workspace_id,
            SandboxEnvVar.scope == "workspace",
            SandboxEnvVar.status == "valid",
        )
        .execution_options(populate_existing=True)
    )
    return row


async def validate_agent_env(
    db: AsyncSession, org_id: str, workspace_id: str | None, agent_id: str, env_ids: list[str]
) -> None:
    if not env_ids:
        return
    rows = await agent_entries(db, org_id, workspace_id, agent_id)
    valid = {
        row.id
        for row in rows
        if not row.workspace_env_id
        or (workspace_id and await workspace_entry(db, org_id, workspace_id, row.workspace_env_id))
    }
    if not valid.issuperset(env_ids) or len(set(env_ids)) != len(env_ids):
        raise ValueError("Environment entry unavailable")


async def resolve_instance_env(
    db: AsyncSession, org_id: str, workspace_id: str, instance_id: str
) -> list[ResolvedEnv]:
    instance = await db.scalar(
        select(AgentInstance)
        .where(
            AgentInstance.org_id == org_id,
            AgentInstance.workspace_id == workspace_id,
            AgentInstance.id == instance_id,
        )
        .execution_options(populate_existing=True)
    )
    if not instance or not instance.revision_id:
        return []
    roles = RoleRepository(db, org_id=org_id, workspace_id=workspace_id)
    assistant = await db.scalar(
        select(Conversation.superagent_id).where(
            Conversation.id == instance.conversation_id,
            Conversation.org_id == org_id,
            Conversation.workspace_id == workspace_id,
            col(Conversation.execution_closed_at).is_(None),
        )
    )
    if not assistant or not (await roles.policy(assistant)).permits(instance.actor_user_id):
        return []
    role = await roles.get(assistant if instance.agent_id == "supervisor" else instance.agent_id)
    if not role or role.kind not in ("native", "supervisor"):
        return []
    policy = await roles.policy(role.id)
    if not policy.permits(instance.actor_user_id) or not await db.scalar(
        select(Membership.user_id).where(
            Membership.workspace_id == workspace_id, Membership.user_id == instance.actor_user_id
        )
    ):
        return []
    revision = await roles.revision(role.id, instance.revision_id)
    selected = revision.snapshot.get("env_ids", [])
    if not selected or not isinstance(selected, list):
        return []
    rows = await agent_entries(
        db, org_id, None if role.source_agent_id else workspace_id, role.source_agent_id or role.id
    )
    resolved = {}
    for row in sorted(rows, key=lambda row: row.workspace_env_id is None):
        if row.id not in selected:
            continue
        entry: AgentEnv | SandboxEnvVar | None = row
        if row.workspace_env_id:
            entry = await workspace_entry(db, org_id, workspace_id, row.workspace_env_id)
        if entry is None or not entry.credential_id:
            continue
        version = await db.scalar(
            select(Credential.value_revision).where(
                Credential.id == entry.credential_id,
                Credential.org_id == org_id,
                Credential.kind == SANDBOX_ENV_KIND,
            )
        )
        if version is None:
            continue
        resolved[entry.env_name] = ResolvedEnv(
            id=row.id,
            env_name=entry.env_name,
            is_secret=entry.is_secret,
            hosts=entry.hosts,
            header_names=entry.header_names,
            credential_id=entry.credential_id,
            instance_id=instance_id,
            value_revision=version,
        )
    return list(resolved.values())
