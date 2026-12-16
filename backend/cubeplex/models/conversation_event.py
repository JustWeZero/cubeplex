"""Durable events for a conversation, ordered by transaction commit."""

from typing import Any, ClassVar

from sqlalchemy import JSON, BigInteger, Column, ForeignKey, String, UniqueConstraint
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin
from cubeplex.models.public_id import PREFIX_CONVERSATION_EVENT


class ConversationEvent(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_CONVERSATION_EVENT
    __tablename__ = "conversation_events"
    __table_args__ = (
        UniqueConstraint("conversation_id", "durable_seq", name="uq_conversation_event_seq"),
    )

    conversation_id: str = Field(
        sa_column=Column(
            String(20), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
        )
    )
    durable_seq: int = Field(sa_column=Column(BigInteger, nullable=False))
    event_type: str = Field(max_length=64)
    session_id: str | None = Field(default=None, max_length=64)
    run_id: str | None = Field(default=None, max_length=64)
    attempt_id: str | None = Field(default=None, max_length=64)
    task_id: str | None = Field(default=None, max_length=64)
    instance_id: str | None = Field(default=None, max_length=64)
    actor_user_id: str | None = Field(default=None, max_length=20)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
