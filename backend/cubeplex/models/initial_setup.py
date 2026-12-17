"""Durable receipt. Deliberately survives deletion of the original owner and org."""

from typing import ClassVar

from sqlmodel import Field

from cubeplex.models.mixins import CubeplexBase
from cubeplex.models.public_id import PREFIX_INITIAL_SETUP


class InitialSetup(CubeplexBase, table=True):
    _PREFIX: ClassVar[str] = PREFIX_INITIAL_SETUP
    __tablename__ = "initial_setup"

    singleton: bool = Field(default=True, unique=True)
    org_id: str = Field(max_length=20)
    workspace_id: str = Field(max_length=20)
    user_id: str = Field(max_length=20)
    consumed_key_sha256: str | None = Field(default=None, max_length=64)
    defaults_pending: bool = Field(default=True)
