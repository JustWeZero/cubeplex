"""A single external submission owned by its original caller."""

from datetime import datetime
from typing import ClassVar

from sqlalchemy import Column, DateTime, ForeignKeyConstraint, Index, UniqueConstraint, text
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import PREFIX_TOOL_JOB, PREFIX_TOOL_JOB_EVENT, PREFIX_TOOL_RECEIPT


class ToolReceipt(CubeplexBase, OrgScopedMixin, table=True):
    """Verified output of a direct MCP call. The attempt owns its lifetime."""

    _PREFIX: ClassVar[str] = PREFIX_TOOL_RECEIPT
    __tablename__ = "tool_receipts"
    __table_args__ = (org_scope_index("tool_receipts"),)

    actor_user_id: str = Field(max_length=20)
    attempt_id: str = Field(foreign_key="execution_attempts.id", ondelete="CASCADE", index=True)
    run_id: str = Field(max_length=64)
    session_id: str = Field(max_length=20)
    goal_revision: int | None = None
    tool_call_id: str = Field(max_length=256)
    payload_ciphertext: bytes


class ToolJob(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_TOOL_JOB
    __tablename__ = "tool_jobs"
    __table_args__ = (
        org_scope_index("tool_jobs"),
        UniqueConstraint("receipt_id", name="uq_tool_job_receipt"),
        ForeignKeyConstraint(["receipt_id"], ["tool_receipts.id"], name="fk_tool_job_receipt"),
        UniqueConstraint(
            "org_id", "workspace_id", "run_id", "tool_call_id", name="uq_tool_job_call"
        ),
        Index(
            "ix_tool_jobs_due",
            "next_check_at",
            postgresql_where=text("state = 'tracking'"),
        ),
    )

    actor_user_id: str = Field(max_length=20)
    agent_id: str = Field(max_length=20)
    admission_id: str = Field(max_length=20)
    conversation_id: str = Field(foreign_key="conversations.id", ondelete="CASCADE")
    session_id: str = Field(max_length=20)
    attempt_id: str = Field(foreign_key="execution_attempts.id", ondelete="CASCADE", index=True)
    run_id: str = Field(max_length=64)
    task_id: str | None = Field(default=None, max_length=20)
    goal_revision: int | None = None
    tool_call_id: str = Field(max_length=256)
    version: int = 1
    receipt_id: str | None = Field(default=None, max_length=20)
    descriptor_hash: str = Field(max_length=64)
    binding_ciphertext: bytes
    accepted_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    receipt_ciphertext: bytes | None = None
    state: str = Field(default="prepared", max_length=32)
    revision: int = 0
    next_check_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    deadline_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    remote_cancel: str | None = Field(default=None, max_length=24)
    monitor_epoch: int = 0
    lease_until: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    failure_count: int = 0
    result_ref: str | None = None
    read_revision: int | None = None
    observation_ciphertext: bytes | None = None


class ToolJobEvent(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_TOOL_JOB_EVENT
    __tablename__ = "tool_job_events"
    __table_args__ = (
        org_scope_index("tool_job_events"),
        UniqueConstraint("job_id", "revision", name="uq_tool_job_event_revision"),
        Index("ix_tool_job_delivery", "attempt_id", "delivery_state"),
    )

    job_id: str = Field(foreign_key="tool_jobs.id", ondelete="CASCADE")
    attempt_id: str = Field(foreign_key="execution_attempts.id", ondelete="CASCADE")
    revision: int
    state: str = Field(max_length=32)
    delivery_state: str = Field(default="pending", max_length=16)
    checkpoint_message_id: str | None = Field(default=None, max_length=128)
    observed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    requeued_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    injected_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    next_decision_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    result_read_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
