from typing import Annotated, Any, Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from cubeplex.services.agent_adapters.network import checked_url, connection_tls

Kind = Literal["workflow", "chatflow", "agent", "hermes", "a2a"]


FieldDescriptions = dict[str, Annotated[str, Field(max_length=512)]]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=128)
    kind: Kind
    endpoint: str = Field(max_length=2048)
    timeout_seconds: int = Field(default=20, ge=1, le=900)
    description: str = Field(default="", max_length=4000)
    input_mapping: dict[str, str] = {}
    field_descriptions: FieldDescriptions = Field(default_factory=dict, max_length=128)
    remote_profile: str | None = None
    allow_attachment: bool = False
    ca_pem: str | None = Field(default=None, max_length=65536)


def validate(settings: dict[str, Any], secret: SecretStr | None) -> dict[str, Any]:
    try:
        data = Settings.model_validate(settings)
        url = checked_url(data.endpoint)
        if data.ca_pem is not None:
            if url.scheme != "https":
                raise ValueError
            connection_tls(data.ca_pem)
        if secret is not None:
            token = secret.get_secret_value()
            if (
                not token.isascii()
                or not token.isprintable()
                or len(token) > 8192
                or (not token and data.kind != "a2a")
                or " " in token
            ):
                raise ValueError
        return data.model_dump()
    except (ValidationError, ValueError, OSError, httpx.InvalidURL):
        raise HTTPException(422, "Invalid connection settings") from None
