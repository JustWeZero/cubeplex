"""Organization model — top-level tenant container."""

from typing import ClassVar

from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase


class Organization(CubeplexBase, table=True):
    """Organization is the top-level tenant. All other data hangs under it."""

    _PREFIX: ClassVar[str] = "org"
    __tablename__ = "organizations"

    name: str = Field(max_length=255)
    slug: str = Field(max_length=32, unique=True, index=True)
    public_workspace_id: str | None = Field(default=None, max_length=20)
    registration_policy: str = Field(
        default="open", max_length=16, sa_column_kwargs={"server_default": "open"}
    )
