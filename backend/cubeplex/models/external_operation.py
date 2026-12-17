"""A single authorized dispatch, including evidence for manual reconciliation."""

from typing import Any, ClassVar

from sqlalchemy import JSON, Column
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import PREFIX_EXTERNAL_OPERATION


class ExternalOperation(CubeplexBase, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_EXTERNAL_OPERATION
    __tablename__ = "external_operations"
    __table_args__ = (org_scope_index("external_operations"),)

    task_id: str = Field(foreign_key="agent_tasks.id", ondelete="CASCADE", unique=True)
    attempt_id: str = Field(max_length=20, unique=True)
    target: str = Field(max_length=64)
    delivery: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    binding_hash: str = Field(max_length=64)
    state: str = Field(default="pending", max_length=20)
    previous_id: str | None = Field(default=None, max_length=20)
    file_id: str | None = Field(default=None, max_length=20)
    version: int | None = None
    remote_id: str | None = Field(default=None, max_length=200)
    remote_session: str | None = Field(default=None, max_length=200)
    remote_user: str = Field(max_length=20)
    output: str | None = None
