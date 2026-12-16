"""One durable payload and one delivery per consumer."""

from datetime import datetime
from typing import ClassVar

from sqlalchemy import BigInteger, Column, DateTime, UniqueConstraint
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import (
    PREFIX_AGENT_DELIVERY,
    PREFIX_AGENT_MESSAGE,
    PREFIX_AGENT_SUBSCRIPTION,
)


class AgentMessage(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_MESSAGE
    __tablename__ = "agent_messages"
    __table_args__ = (
        org_scope_index("agent_messages"),
        UniqueConstraint("source_task_id", "client_message_id"),
    )
    source_task_id: str = Field(foreign_key="agent_tasks.id", ondelete="CASCADE")
    source_revision: int
    client_message_id: str = Field(max_length=160)
    sequence: int = Field(sa_type=BigInteger)
    topic: str = Field(max_length=96)
    kind: str = Field(max_length=16)
    content: str
    recipient_task_id: str | None = Field(default=None, max_length=20)
    request_id: str | None = Field(default=None, unique=True, max_length=20)
    expires_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class AgentSubscription(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_SUBSCRIPTION
    __tablename__ = "agent_subscriptions"
    __table_args__ = (
        org_scope_index("agent_subscriptions"),
        UniqueConstraint("source_task_id", "recipient_task_id", "topic"),
    )
    source_task_id: str = Field(foreign_key="agent_tasks.id", ondelete="CASCADE")
    recipient_task_id: str = Field(foreign_key="agent_tasks.id", ondelete="CASCADE")
    topic: str = Field(max_length=96)


class AgentDelivery(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_DELIVERY
    __tablename__ = "agent_deliveries"
    __table_args__ = (
        org_scope_index("agent_deliveries"),
        UniqueConstraint("recipient_task_id", "message_id"),
    )
    recipient_task_id: str = Field(foreign_key="agent_tasks.id", ondelete="CASCADE")
    message_id: str = Field(foreign_key="agent_messages.id", ondelete="CASCADE")
    checkpoint_attempt_id: str | None = Field(default=None, max_length=20)
