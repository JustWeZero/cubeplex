"""Stable task identity across worker attempts."""

from typing import ClassVar

from sqlalchemy import JSON, Column
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import PREFIX_AGENT_TASK


class AgentTask(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_TASK
    __tablename__ = "agent_tasks"
    __table_args__ = (org_scope_index("agent_tasks"),)

    conversation_id: str = Field(foreign_key="conversations.id", ondelete="CASCADE", index=True)
    actor_user_id: str = Field(max_length=20)
    attempt_id: str = Field(unique=True, max_length=20)
    parent_task_id: str | None = Field(default=None, max_length=20)
    follows: str | None = Field(default=None, max_length=20)
    root_task_id: str = Field(max_length=20)
    depth: int = 0
    goal_revision: int = 1
    start_after: dict[str, int] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False)
    )
    submit_after: dict[str, int] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False)
    )
    result: str | None = None
    result_ref: str | None = Field(default=None, max_length=20)
    cancelled: bool = False
