from typing import Any, ClassVar

from sqlalchemy import JSON, Column, ForeignKey, ForeignKeyConstraint, Index, UniqueConstraint
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import (
    PREFIX_AGENT_DEFINITION,
    PREFIX_AGENT_INSTANCE,
    PREFIX_AGENT_POLICY,
    PREFIX_AGENT_REVISION,
    PREFIX_ORG_AGENT,
    PREFIX_ORG_AGENT_REVISION,
    PREFIX_SUPERVISOR_TRIAL,
)


class OrganizationAgent(CubeplexBase, table=True):
    _PREFIX: ClassVar[str] = PREFIX_ORG_AGENT
    __tablename__ = "organization_agents"

    org_id: str = Field(foreign_key="organizations.id", index=True, ondelete="CASCADE")
    kind: str = Field(max_length=20)
    credential_id: str | None = Field(
        default=None,
        sa_column=Column(ForeignKey("credentials.id", name="fk_organization_agents_credential")),
    )
    draft_version: int = Field(default=1, sa_column_kwargs={"server_default": "1"})
    draft: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    active_revision_id: str | None = Field(default=None, max_length=20)
    enabled: bool = True
    distribution: str = Field(default="selected", max_length=10)
    workspace_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    policy_revision: int = 0
    member_access: str = Field(default="all", max_length=10)
    allowed_user_ids: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False)
    )


class OrganizationAgentRevision(CubeplexBase, table=True):
    _PREFIX: ClassVar[str] = PREFIX_ORG_AGENT_REVISION
    __tablename__ = "organization_agent_revisions"
    __table_args__ = (UniqueConstraint("agent_id", "version"),)

    agent_id: str = Field(foreign_key="organization_agents.id", ondelete="CASCADE")
    version: int
    name: str = Field(max_length=128)
    notes: str
    snapshot: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class AgentDefinition(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_DEFINITION
    __tablename__ = "agent_definitions"
    __table_args__ = (
        org_scope_index("agent_definitions"),
        UniqueConstraint(
            "org_id", "workspace_id", "source_agent_id", name="uq_workspace_source_agent"
        ),
        ForeignKeyConstraint(
            ["source_agent_id"], ["organization_agents.id"], name="fk_agent_source"
        ),
    )

    kind: str = Field(
        default="native", max_length=20, sa_column_kwargs={"server_default": "native"}
    )
    source_agent_id: str | None = Field(default=None, max_length=20)

    credential_id: str | None = Field(
        default=None,
        sa_column=Column(ForeignKey("credentials.id", name="fk_agent_definitions_credential")),
    )
    draft_version: int = Field(default=1, sa_column_kwargs={"server_default": "1"})
    draft: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    active_revision_id: str | None = Field(default=None, max_length=20)


class AgentRevision(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_REVISION
    __tablename__ = "agent_revisions"
    __table_args__ = (
        org_scope_index("agent_revisions"),
        UniqueConstraint("agent_id", "version"),
        ForeignKeyConstraint(
            ["source_revision_id"], ["organization_agent_revisions.id"], name="fk_revision_source"
        ),
    )

    source_revision_id: str | None = Field(default=None, max_length=20)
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
    # Null preserves the legacy private-role convention (empty list means all).
    member_access: str | None = Field(default=None, max_length=10)
    a2a_inbound_users: list[str] | None = Field(default=None, sa_column=Column(JSON))
    allowed_tools: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))

    def permits(self, user_id: str) -> bool:
        access = self.member_access or ("selected" if self.allowed_user_ids else "all")
        return self.enabled and (
            access == "all" or (access == "selected" and user_id in self.allowed_user_ids)
        )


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


class SupervisorTrial(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_SUPERVISOR_TRIAL
    __tablename__ = "supervisor_trials"
    __table_args__ = (
        org_scope_index("supervisor_trials"),
        UniqueConstraint("agent_id", "actor_user_id", "client_message_id"),
        Index("ix_trials_actor", "agent_id", "actor_user_id", "created_at"),
    )

    conversation_id: str = Field(foreign_key="conversations.id", unique=True, ondelete="CASCADE")
    actor_user_id: str = Field(max_length=20)
    agent_id: str = Field(foreign_key="agent_definitions.id")
    revision_id: str = Field(foreign_key="agent_revisions.id", unique=True)
    draft_version: int
    client_message_id: str = Field(max_length=128)
