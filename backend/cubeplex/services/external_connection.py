from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from cubeplex.models.external_connection import Connection
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.repositories.external_connection import Connections
from cubeplex.services.agent_adapters.checks import check_connection
from cubeplex.services.agent_adapters.network import checked_url, connection_tls
from cubeplex.services.credential import CredentialService

Kind = Literal["workflow", "chatflow", "agent", "hermes", "a2a"]
Access = Literal["none", "all", "selected"]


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
    enabled: bool = False
    allow_attachment: bool = False
    member_access: Access = "none"
    allowed_user_ids: list[str] = []
    ca_pem: str | None = Field(default=None, max_length=65536)


class CreateConnection(Settings):
    api_key: SecretStr = SecretStr("")


class ChangeConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str | None = None
    kind: Kind | None = None
    endpoint: str | None = None
    timeout_seconds: int | None = None
    description: str | None = None
    input_mapping: dict[str, str] | None = None
    field_descriptions: FieldDescriptions | None = None
    remote_profile: str | None = None
    enabled: bool | None = None
    allow_attachment: bool | None = None
    member_access: Access | None = None
    allowed_user_ids: list[str] | None = None
    ca_pem: str | None = None
    api_key: SecretStr | None = None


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


def present(row: Connection) -> dict[str, Any]:
    return {
        **row.settings,
        "id": row.id,
        "revision": row.revision,
        "last_check": row.last_check,
        "api_key_mask": "" if row.settings.get("anonymous") else "********",
        "plaintext_http": httpx.URL(row.settings["endpoint"]).scheme == "http",
    }


class ExternalConnections:
    def __init__(self, repo: Connections, vault: CredentialService):
        self.repo = repo
        self.vault = vault
        self.db = repo.db

    async def list_all(self) -> list[dict[str, Any]]:
        return [present(row) for row in await self.db.scalars(self.repo.query())]

    async def create(self, body: CreateConnection) -> dict[str, Any]:
        settings = validate(body.model_dump(exclude={"api_key"}), body.api_key)
        # Keep vault revision tracking for anonymous A2A and subsequent key rotation.
        settings["anonymous"] = not body.api_key.get_secret_value()
        row = self.repo.new(settings)
        row.credential_id = await self.vault.stage_create(
            kind="agent_adapter", name=row.id, plaintext=body.api_key.get_secret_value()
        )
        self.db.add(row)
        await self.db.commit()
        return present(row)

    async def update(self, key: str, body: ChangeConnection) -> dict[str, Any]:
        row = await self.repo.get(key, lock=True)
        patch = body.model_dump(exclude={"api_key"}, exclude_unset=True)
        merged = {**row.settings, **patch}
        anonymous = merged.pop("anonymous", False)
        settings = validate(merged, body.api_key)
        if body.api_key is not None:
            anonymous = not body.api_key.get_secret_value()
        if anonymous and settings["kind"] != "a2a":
            raise HTTPException(422, "Supply a key for this protocol")
        settings["anonymous"] = anonymous
        if body.api_key is not None:
            await self.vault.stage_update(
                credential_id=row.credential_id, plaintext=body.api_key.get_secret_value()
            )
        elif not anonymous and any(settings[k] != row.settings[k] for k in ("endpoint", "ca_pem")):
            raise HTTPException(422, "Supply a new key when changing destination or trust")
        row.settings = settings
        row.revision += 1
        row.last_check = None
        row.updated_at = datetime.now(UTC)
        await self.db.commit()
        return present(row)

    async def check(self, key: str) -> dict[str, Any]:
        row = await self.repo.get(key, lock=True)
        credential = await CredentialRepository(self.db, org_id=self.repo.org_id).get(
            row.credential_id
        )
        if not credential or credential.name != row.id:
            raise HTTPException(409, "Credential unavailable")
        token = await self.vault.get_decrypted(
            credential_id=row.credential_id, requesting_kind="agent_adapter"
        )
        revision = row.revision
        await self.db.commit()
        result = await check_connection(row.settings, token, revision, credential.value_revision)
        current = await self.repo.get(key, lock=True)
        if current.revision != revision:
            raise HTTPException(409, "Connection changed")
        previous = (current.last_check or {}).get("capabilities", {}).get("user_input_form")
        fields = result["capabilities"].get("user_input_form")
        if previous is not None and fields is not None:
            before = {next(iter(f.values()))["variable"]: f for f in previous}
            after = {next(iter(f.values()))["variable"]: f for f in fields}
            result["capabilities"]["form_changes"] = {
                name: "added"
                if name not in before
                else "removed"
                if name not in after
                else "changed"
                for name in sorted(before.keys() | after.keys())
                if before.get(name) != after.get(name)
            }
        current.last_check = result
        await self.db.commit()
        return result

    async def delete(self, key: str) -> None:
        row = await self.repo.get(key, lock=True)
        references = await self.repo.references(key)
        if any(references.values()):
            raise HTTPException(409, references)
        await self.db.delete(row)
        await self.db.flush()
        await self.vault.stage_delete(credential_id=row.credential_id)
        await self.db.commit()
