"""Worker intent and its durable delivery history."""

from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import JSON, Column, DateTime, Index, text
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import PREFIX_EXECUTION_ATTEMPT, PREFIX_EXECUTION_DISPATCH


class ExecutionAttempt(CubeplexBase, OrgScopedMixin, table=True):
    """The initial step owns the immutable route and request for a user run."""

    _PREFIX: ClassVar[str] = PREFIX_EXECUTION_ATTEMPT
    __tablename__ = "execution_attempts"
    __table_args__ = (
        org_scope_index("execution_attempts"),
        Index("ix_attempt_expiry", "status", "lease_until"),
        Index("ix_attempt_budget", "queue", "workspace_id", "status"),
        Index(
            "uq_running_session",
            "session_id",
            unique=True,
            postgresql_where=text("status IN ('running', 'reconciling')"),
        ),
    )

    admission_id: str = Field(foreign_key="conversation_execution_admissions.id", unique=True)
    conversation_id: str = Field(foreign_key="conversations.id", index=True)
    run_id: str = Field(max_length=64, unique=True)
    session_id: str = Field(max_length=20)
    instance_id: str = Field(max_length=20)
    agent_id: str = Field(max_length=20)
    agent_version: int = 1
    task_id: str | None = Field(default=None, max_length=20)
    fingerprint_version: int = 2
    intent: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    queue: str = Field(default="interactive", max_length=32)
    status: str = Field(default="queued", max_length=32)
    deadline: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    lease_epoch: int = 0
    wait_kind: str | None = Field(default=None, max_length=32)
    wait_version: int | None = None
    checkpoint_token: str | None = Field(default=None, max_length=128, repr=False)
    boundary_seq: int | None = None
    resume_pending: bool = Field(default=False, sa_column_kwargs={"server_default": text("false")})
    remaining_active_ms: int | None = None
    lease_until: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    def require_host_wait(self) -> None:
        # Persist before submission so recovery of a crashed Worker is isolated too.
        self.queue = "host." + self.queue.removeprefix("flow.").removeprefix("host.")

    def dispatch_queue(self, name: str) -> str:
        # Older dispatchers reserve by exact queue name and cannot interpret these intents.
        return f"flow.{name}" if self.requires_flow else name

    @property
    def requires_flow(self) -> bool:
        return bool(self.intent.get("autonomous") or self.intent.get("trial_id"))

    @property
    def enforce_write_policy(self) -> bool:
        return self.requires_flow

    @property
    def autonomous(self) -> bool:
        return bool(
            self.is_supervisor
            and self.intent.get("autonomous")
            and not self.intent.get("inbox_for")
        )

    @property
    def awaiting_result(self) -> bool:
        return self.autonomous and bool(self.intent.get("awaited_task_ids"))

    @property
    def definition_id(self) -> str:
        """Supervisor is a routing alias. Its capabilities belong to the bound profile."""
        if self.is_supervisor:
            return str(self.intent["superagent_id"])
        return self.agent_id

    @property
    def is_supervisor(self) -> bool:
        """Only the server-selected conversation profile can grant supervisor tools."""
        return bool(
            self.intent.get("role_kind") == "supervisor"
            and self.intent.get("superagent_id")
            and self.intent.get("profile_revision_id") == self.intent.get("revision_id")
            and self.intent.get("revision_id")
            and self.task_id
        )


class ExecutionDispatch(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_EXECUTION_DISPATCH
    __tablename__ = "execution_dispatches"
    __table_args__ = (
        org_scope_index("execution_dispatches"),
        Index("ix_dispatch_due", "status", "available_at"),
        Index(
            "uq_pending_dispatch",
            "attempt_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'sending', 'sent')"),
        ),
    )

    attempt_id: str = Field(foreign_key="execution_attempts.id", index=True)
    expected_generation: int
    status: str = Field(default="pending", max_length=32)
    available_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
