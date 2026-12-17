from typing import Any, ClassVar

from sqlalchemy import JSON
from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase, OrgScopedMixin, org_scope_index
from cubeplex.models.public_id import PREFIX_EXTERNAL_CONNECTION, PREFIX_ORG_EXTERNAL_CONNECTION


class Connection(CubeplexBase):
    settings: dict[str, Any] = Field(sa_type=JSON)
    credential_id: str = Field(foreign_key="credentials.id", unique=True)
    revision: int = 1
    last_check: dict[str, Any] | None = Field(default=None, sa_type=JSON)


class WorkspaceConnection(Connection, OrgScopedMixin, table=True):
    _PREFIX: ClassVar[str] = PREFIX_EXTERNAL_CONNECTION
    __tablename__ = "workspace_connections"
    __table_args__ = (org_scope_index("workspace_connections"),)


class OrganizationConnection(Connection, table=True):
    _PREFIX: ClassVar[str] = PREFIX_ORG_EXTERNAL_CONNECTION
    __tablename__ = "organization_connections"
    org_id: str = Field(foreign_key="organizations.id", index=True, ondelete="CASCADE")
