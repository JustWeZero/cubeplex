from typing import Any, ClassVar

from sqlalchemy import JSON, Column, Index, UniqueConstraint
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import (
    PREFIX_AGENT_DEFINITION,
    PREFIX_AGENT_INSTANCE,
    PREFIX_AGENT_POLICY,
    PREFIX_AGENT_REVISION,
)


class AgentDefinition(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_DEFINITION
    __tablename__ = "agent_definitions"
    __table_args__ = (org_scope_index("agent_definitions"),)

    draft: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    active_revision_id: str | None = Field(default=None, max_length=20)


class AgentRevision(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_REVISION
    __tablename__ = "agent_revisions"
    __table_args__ = (
        org_scope_index("agent_revisions"),
        UniqueConstraint("agent_id", "version"),
    )

    agent_id: str = Field(foreign_key="agent_definitions.id")
    version: int
    name: str = Field(max_length=128)
    notes: str
    snapshot: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class AgentPolicy(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_POLICY
    __tablename__ = "agent_policies"
    __table_args__ = (org_scope_index("agent_policies"),)

    agent_id: str = Field(foreign_key="agent_definitions.id", unique=True)
    enabled: bool = True
    allowed_user_ids: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False)
    )
    allowed_tools: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))

    def permits(self, user_id: str) -> bool:
        return self.enabled and (not self.allowed_user_ids or user_id in self.allowed_user_ids)


class AgentInstance(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_INSTANCE
    __tablename__ = "agent_instances"
    __table_args__ = (
        org_scope_index("agent_instances"),
        Index("ix_instance_actor", "conversation_id", "actor_user_id", "agent_id"),
    )

    conversation_id: str = Field(foreign_key="conversations.id", ondelete="CASCADE")
    pending_summary: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    actor_user_id: str = Field(max_length=20)
    agent_id: str = Field(max_length=20)
    revision_id: str | None = Field(default=None, foreign_key="agent_revisions.id")
