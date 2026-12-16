"""Durable results and append-only managed file history."""

from typing import Any, ClassVar

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import PREFIX_AGENT_RESULT, PREFIX_FILE_OPERATION


class AgentResult(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_AGENT_RESULT
    __tablename__ = "agent_results"
    __table_args__ = (org_scope_index("agent_results"),)
    task_id: str = Field(foreign_key="agent_tasks.id", ondelete="CASCADE")
    attempt_id: str = Field(max_length=20, unique=True)
    goal_revision: int
    envelope: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class FileOperation(CubeplexBase, OrgScopedMixin, table=True):
    """Only committed mutations have a version. A deletion appends a tombstone."""

    _PREFIX: ClassVar[str] = PREFIX_FILE_OPERATION
    __tablename__ = "file_operations"
    __table_args__ = (
        org_scope_index("file_operations"),
        UniqueConstraint("root_task_id", "name", "version"),
        UniqueConstraint("attempt_id", "call_key"),
    )
    task_id: str = Field(foreign_key="agent_tasks.id", ondelete="CASCADE", index=True)
    root_task_id: str = Field(max_length=20)
    attempt_id: str = Field(max_length=20)
    instance_id: str = Field(max_length=20)
    actor_user_id: str = Field(max_length=20)
    call_key: str = Field(max_length=64)
    file_id: str = Field(max_length=20, index=True)
    name: str = Field(max_length=160)
    operation: str = Field(max_length=16)
    expected_version: int
    previous_version: int
    version: int | None = None
    object_key: str | None = None
    outcome: str = Field(max_length=16)
    recipient_id: str | None = Field(default=None, max_length=128)
