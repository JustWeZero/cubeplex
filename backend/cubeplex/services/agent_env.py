"""Definition-owned grants. Never merge a caller's ambient sandbox environment."""

from collections.abc import Sequence
from dataclasses import dataclass

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.credentials.dependencies import build_credential_service
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.models import Conversation, Credential, Membership, SandboxEnvVar
from cubeplex.models.agent_role import AgentInstance
from cubeplex.models.sandbox_env import AgentEnv
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.services.sandbox_env import (
    SANDBOX_ENV_KIND,
    ResolvedEnv,
    _validate_env_name,
    _validate_value_shape,
)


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
    key = assistant if instance.agent_id == "supervisor" else instance.agent_id
    role = await roles.get(key)
    if role and role.kind.startswith("trial_"):
        role = await roles.for_use(key, instance.actor_user_id, instance.conversation_id)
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
