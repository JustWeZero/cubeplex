"""Shared authoring and live access checks for supervisors and registered workers."""

import json
from hmac import compare_digest
from typing import Annotated, Any, Literal, Self

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.credentials.dependencies import build_credential_service
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.credentials.exceptions import CredentialInUseError
from cubeplex.llm.direct import DirectModel, resolve_direct_model
from cubeplex.models import ExecutionAttempt, ExternalOperation, Membership, Workspace
from cubeplex.models.agent_role import (
    AgentDefinition,
    AgentInstance,
    AgentPolicy,
    AgentRevision,
    OrganizationAgent,
    OrganizationAgentRevision,
)
from cubeplex.models.provider import Provider
from cubeplex.repositories.agent_role import RoleRepository, single_run
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.services.agent_adapters.checks import check_connection
from cubeplex.services.agent_capabilities import pin_capabilities
from cubeplex.services.agent_distribution import (
    Access,
    AgentDistribution,
    AgentKind,
    OrganizationAgents,
    invalidate_visibility,
)
from cubeplex.services.agent_env import validate_agent_env
from cubeplex.services.profile_resources import Resources
from cubeplex.services.specialist_settings import FieldDescriptions, Kind, validate

Id = Annotated[str, Field(min_length=1, max_length=20)]
Data = dict[str, Any]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Policy(Strict):
    enabled: bool = True
    member_access: Access = "all"
    allowed_user_ids: list[Id] = []

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.member_access != "selected" and self.allowed_user_ids:
            raise ValueError("Choose selected access to specify members")
        return self


class Tool(Strict):
    connector_id: Id
    name: str = Field(min_length=1, max_length=128)


class Description(Strict):
    name: str = Field(min_length=1, max_length=128)
    avatar: str = Field(default="", max_length=2048)
    description: str = Field(default="", max_length=2000)
    policy: Policy = Policy()
    input_schema: Data = {}
    output_schema: Data = {}


class Specialist(Description):
    protocol: Kind
    endpoint: str
    timeout_seconds: int = 20
    ca_pem: str | None = None
    input_mapping: dict[str, str] = {}
    field_descriptions: FieldDescriptions = {}
    remote_profile: str | None = None
    allow_attachment: bool = False
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)

    def settings(self) -> Data:
        if self.protocol == "agent" and (self.input_mapping or self.field_descriptions):
            raise HTTPException(422, "Agent inputs are defined by Dify")
        return validate(
            {
                "kind": self.protocol,
                "name": self.name,
                "description": self.description,
                **self.model_dump(exclude=set(Description.model_fields) | {"protocol"}),
            },
            self.api_key,
        )


class Profile(Description):
    risk_rules: dict[str, Literal["read", "draft", "allow", "confirm", "deny"]] = {}
    dispatch_mode: Literal["autonomous", "summary_only"] = "summary_only"
    system_prompt: str = Field(min_length=1, max_length=64000)
    model: DirectModel | None = None
    worker_ids: list[Id] = []
    tools: list[str] = []
    mcp_tools: list[Tool] = []
    skill_version_ids: list[Id] = []
    env_ids: list[Id] = []


Definition = AgentDefinition | OrganizationAgent
Draft = Specialist | Profile


def draft_of(data: Data) -> Draft:
    schema: type[Draft] = Specialist if "protocol" in data else Profile
    fields = {k: v for k, v in data.items() if k in schema.model_fields}
    if "mcp_identities" in data:
        fields["tools"] = [name for name in data["tools"] if name not in data["mcp_identities"]]
    return schema.model_validate(fields)


class Profiles:
    def __init__(
        self,
        db: AsyncSession,
        backend: EncryptionBackend,
        org: str,
        actor: str,
        ws: str | None = None,
    ):
        self.db, self.backend, self.org, self.actor, self.ws = db, backend, org, actor, ws
        self.sources = OrganizationAgents(db, org, actor)
        self.roles = RoleRepository(db, org_id=org, workspace_id=ws or "")
        self.dist = AgentDistribution(db, org, ws or "")

    async def definition(self, key: str, kinds: tuple[str, ...]) -> Definition:
        if self.ws:
            row: Definition | None = await self.roles.get(key)
            if isinstance(row, AgentDefinition) and not row.source_agent_id:
                row = await self.roles.locked(key)
        else:
            try:
                row = await self.sources.locked(key)
            except LookupError:
                row = None
        if not row or row.kind not in kinds:
            raise HTTPException(404, "Agent unavailable")
        return row

    async def create(self, kind: AgentKind, draft: Draft) -> Data:
        if kind == "supervisor" and isinstance(draft, Profile):
            if "dispatch_mode" not in draft.model_fields_set:
                draft.dispatch_mode = "autonomous"
        if self.ws:
            row: Definition = AgentDefinition(
                org_id=self.org, workspace_id=self.ws, kind=kind, draft=draft.model_dump()
            )
            self.db.add(row)
            await self.db.flush()
            self.db.add(AgentPolicy(org_id=self.org, workspace_id=self.ws, agent_id=row.id))
        else:
            row = await self.sources.create(kind, draft.model_dump())
        if isinstance(draft, Specialist):
            await self.save_access(row, draft)
        return await self.save(row)

    async def delete_specialist(self, row: Definition) -> None:
        if isinstance(row, AgentDefinition):
            for model in (AgentInstance, ExternalOperation):
                target = (
                    AgentInstance.agent_id if model is AgentInstance else ExternalOperation.target
                )
                used = select(model.id).where(
                    model.org_id == self.org,
                    model.workspace_id == row.workspace_id,
                    target == row.id,
                )
                if await self.db.scalar(used.limit(1)):
                    raise HTTPException(409, "Specialist has task history")
            for child in (AgentPolicy, AgentRevision):
                await self.db.execute(
                    delete(child).where(
                        col(child.org_id) == self.org,
                        col(child.workspace_id) == row.workspace_id,
                        col(child.agent_id) == row.id,
                    )
                )
        elif await self.db.scalar(
            select(AgentDefinition.id)
            .where(AgentDefinition.org_id == self.org, AgentDefinition.source_agent_id == row.id)
            .limit(1)
        ):
            raise HTTPException(409, "Specialist has workspace references")

        await self.db.delete(row)
        await self.db.flush()
        vault = build_credential_service(
            self.db, self.backend, org_id=self.org, actor_user_id=self.actor
        )
        try:
            await vault.stage_delete_specialist_keys(row.id)
        except CredentialInUseError:
            raise HTTPException(409, "Specialist credentials are in use") from None
        await self.db.commit()

    async def save_access(self, row: Definition, draft: Specialist) -> None:
        settings = draft.settings()
        if draft.api_key is None and row.credential_id:
            if any(settings[k] != row.draft[k] for k in ("endpoint", "ca_pem")):
                raise HTTPException(422, "Supply a key when changing destination or trust")
            return
        token = draft.api_key.get_secret_value() if draft.api_key else ""
        if not token and draft.protocol != "a2a":
            raise HTTPException(422, "Supply a key for this protocol")
        vault = build_credential_service(
            self.db, self.backend, org_id=self.org, actor_user_id=self.actor
        )
        # Published revisions can still depend on the previous credential.
        row.credential_id = await vault.stage_create(
            kind="agent_adapter", name=f"{row.id}:{row.draft_version}", plaintext=token
        )

    async def _access(self, row: Definition, key: str | None) -> tuple[str, int]:
        owner = (row.source_agent_id if isinstance(row, AgentDefinition) else None) or row.id
        cred = await CredentialRepository(self.db, org_id=self.org).get(key) if key else None
        if not cred or cred.kind != "agent_adapter" or not cred.name.startswith(owner + ":"):
            raise ValueError("Specialist credential unavailable")
        vault = build_credential_service(
            self.db, self.backend, org_id=self.org, actor_user_id=self.actor
        )
        try:
            token = await vault.get_decrypted(
                credential_id=cred.id, requesting_kind="agent_adapter"
            )
        except InvalidToken as exc:
            raise ValueError("Specialist credential unavailable") from exc
        return token, cred.value_revision

    async def specialist_token(self, row: Definition, data: Data) -> str:
        check = data.get("last_check") or {}
        if not check.get("reachable") or check.get("error"):
            raise ValueError("Verify the specialist before publishing")
        token, version = await self._access(row, data.get("credential_id"))
        if version != data.get("credential_revision") or version != check.get("value_revision"):
            raise ValueError("Specialist credential changed")
        return token

    async def direct_agent_form(self, revision: AgentRevision) -> Data:
        row = await self.roles.for_use(revision.agent_id, self.actor)
        if not row or row.active_revision_id != revision.id:
            raise HTTPException(404)
        data = revision.snapshot
        try:
            token = await self.specialist_token(row, data)
        except ValueError as exc:
            raise HTTPException(409, "Specialist credential changed") from exc
        result = await check_connection(
            {**data, "kind": "agent"}, token, revision.version, data["credential_revision"]
        )
        if result["error"]:
            raise HTTPException(409, "Cannot load the published Agent form")
        caps = result["capabilities"]
        return {
            "name": data["name"],
            "avatar": data.get("avatar", ""),
            "description": data.get("description", ""),
            "opening_statement": caps.get("opening_statement"),
            "suggested_questions": caps.get("suggested_questions"),
            "user_input_form": caps["user_input_form"],
            "file_upload": caps.get("file_upload"),
            "system_parameters": caps.get("system_parameters"),
        }

    async def check_specialist(self, row: Definition, expected: str | None = None) -> Data:
        self.check_version(row, expected)
        draft = draft_of(row.draft)
        if not isinstance(draft, Specialist) or (
            isinstance(row, AgentDefinition) and row.source_agent_id
        ):
            raise HTTPException(404)
        try:
            token, version = await self._access(row, row.credential_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        revision, key = row.draft_version, row.id
        settings = draft.settings()
        await self.db.commit()
        result = await check_connection(settings, token, revision, version)
        current = await self.definition(key, ("external",))
        self.check_version(current, str(revision))
        previous = (current.draft.get("last_check") or {}).get("capabilities", {})
        fields = result["capabilities"].get("user_input_form")
        if fields is not None and "user_input_form" in previous:
            before = {next(iter(f.values()))["variable"]: f for f in previous["user_input_form"]}
            after = {next(iter(f.values()))["variable"]: f for f in fields}
            result["capabilities"]["form_changes"] = {
                name: "added"
                if name not in before
                else "removed"
                if name not in after
                else "changed"
                for name in sorted(before.keys() | after.keys())
                if json.dumps(before.get(name), sort_keys=True)
                != json.dumps(after.get(name), sort_keys=True)
            }
        current.draft = {**current.draft, "last_check": result}
        current.draft_version += 1
        return await self.save(current)

    async def duplicate(self, row: Definition) -> bool:
        if row.draft["protocol"] not in ("workflow", "agent", "chatflow"):
            return False
        rows: list[Definition]
        if isinstance(row, AgentDefinition):
            rows = list(
                await self.db.scalars(
                    select(AgentDefinition).where(
                        AgentDefinition.org_id == self.org,
                        AgentDefinition.workspace_id == self.ws,
                        col(AgentDefinition.source_agent_id).is_(None),
                        AgentDefinition.kind == "external",
                        AgentDefinition.id != row.id,
                    )
                )
            )
        else:
            rows = list(
                await self.db.scalars(
                    select(OrganizationAgent).where(
                        OrganizationAgent.org_id == self.org,
                        OrganizationAgent.kind == "external",
                        OrganizationAgent.id != row.id,
                    )
                )
            )
        token, _ = await self._access(row, row.credential_id)
        for peer in rows:
            if peer.draft.get("protocol") not in ("workflow", "agent", "chatflow"):
                continue
            if peer.draft["endpoint"].rstrip("/") != row.draft["endpoint"].rstrip("/"):
                continue
            try:
                other, _ = await self._access(peer, peer.credential_id)
            except ValueError:
                continue
            if compare_digest(token, other):
                return True
        return False

    async def history(
        self, row: Definition
    ) -> list[AgentRevision] | list[OrganizationAgentRevision]:
        if isinstance(row, AgentDefinition):
            return await self.roles.revisions(row.id)
        return list(
            await self.db.scalars(
                select(OrganizationAgentRevision)
                .where(OrganizationAgentRevision.agent_id == row.id)
                .order_by(col(OrganizationAgentRevision.version).desc())
            )
        )

    @staticmethod
    def a2a_details(data: Data) -> Data:
        details: Data = {}
        if data.get("protocol") in ("workflow", "a2a", "hermes"):
            details["single_run_available"] = single_run(data) is not None
        if data.get("protocol") == "a2a":
            details["a2a"] = data["last_check"]["capabilities"]["a2a"]
        return details

    async def managed(self, row: Definition) -> Data:
        history = await self.history(row)
        draft = row.draft.copy()
        if row.kind == "supervisor":
            draft.setdefault("dispatch_mode", "summary_only")
        info: Data = {
            "draft_version": row.draft_version,
            "id": row.id,
            "kind": row.kind,
            "name": row.draft["name"],
            "draft": draft,
            "active_revision_id": row.active_revision_id,
            "revisions": [
                {
                    **r.model_dump(include={"id", "name", "version", "created_at", "notes"}),
                    "version_name": r.snapshot.get("version_name", ""),
                    "dispatch_mode": r.snapshot.get("dispatch_mode", "summary_only")
                    if row.kind == "supervisor"
                    else None,
                }
                for r in history
            ],
        }
        if "protocol" in draft:
            info["last_check"] = draft.pop("last_check", None)
        if row.kind == "external" and row.active_revision_id:
            active = next((r for r in history if r.id == row.active_revision_id), None)
            if active:
                info.update(self.a2a_details(active.snapshot))
        if isinstance(row, OrganizationAgent):
            info.update(
                scope=row.distribution,
                workspace_ids=row.workspace_ids,
                policy_revision=row.policy_revision,
            )
        return info

    @staticmethod
    def check_version(row: Definition, expected: str | None) -> None:
        # definition() locks and reloads the editable row before any mutation.
        if expected is not None and expected not in {
            str(row.draft_version),
            f'"{row.draft_version}"',
        }:
            raise HTTPException(412, {"draft_version": row.draft_version})

    async def edit(self, row: Definition, body: Draft, expected: str | None) -> Data:
        self.check_version(row, expected)
        if isinstance(body, Specialist) != (row.kind == "external"):
            raise HTTPException(422, "Wrong agent kind")
        if isinstance(body, Profile) and "dispatch_mode" not in body.model_fields_set:
            body.dispatch_mode = row.draft.get("dispatch_mode", "summary_only")
        if isinstance(body, Profile) and "risk_rules" not in body.model_fields_set:
            body.risk_rules = row.draft.get("risk_rules", {})
        if row.draft.get("protocol") != getattr(body, "protocol", None):
            raise HTTPException(422, "Protocol is fixed at creation")
        row.draft_version += 1
        if isinstance(body, Specialist):
            await self.save_access(row, body)
        next_draft = body.model_dump()
        if (
            isinstance(body, Specialist)
            and body.api_key is None
            and all(
                next_draft[k] == row.draft[k]
                for k in ("endpoint", "ca_pem", "remote_profile", "timeout_seconds")
            )
        ):
            next_draft["last_check"] = row.draft.get("last_check")
        row.draft = next_draft
        return await self.save(row)

    async def save(self, row: Definition) -> Data:
        await self.db.flush()
        result = await self.managed(row)
        if "protocol" in row.draft:
            result["duplicate"] = await self.duplicate(row)
        await self.db.commit()
        return result

    async def snapshot(self, row: Definition, draft: Draft, pinned: Data | None = None) -> Data:
        org_owned = isinstance(row, OrganizationAgent) or bool(row.source_agent_id)
        ws = None if org_owned else self.ws
        owner = (row.source_agent_id if isinstance(row, AgentDefinition) else None) or row.id
        data = draft.model_dump()
        if isinstance(draft, Specialist):
            if pinned is None:
                check = row.draft.get("last_check") or {}
                data.update(
                    last_check=check,
                    credential_id=row.credential_id,
                    credential_revision=check.get("value_revision"),
                )
            else:
                data = pinned
            await self.specialist_token(row, data)
            return data
        if not draft.model:
            raise ValueError("Select a verified model")
        model = await resolve_direct_model(self.db, self.org, self.backend, draft.model)
        slug = await self.db.scalar(
            select(Provider.slug).where(
                Provider.id == draft.model.provider_id,
                col(Provider.org_id).is_(None) | (col(Provider.org_id) == self.org),
            )
        )
        if not slug:
            raise ValueError("Model provider unavailable")
        data.update(model_id=draft.model.model_id, chain=[f"{slug}/{model.model.id}"])
        await validate_agent_env(self.db, self.org, ws, owner, draft.env_ids)
        if row.kind != "supervisor" and draft.worker_ids:
            raise ValueError("Workers cannot delegate")
        if len(set(draft.worker_ids)) != len(draft.worker_ids):
            raise ValueError("Duplicate worker")
        for key in sorted(draft.worker_ids):
            if self.ws:
                await self.worker(key, org_owned)
            else:
                worker = await self.definition(key, ("native", "external"))
                assert isinstance(worker, OrganizationAgent)
                if (
                    not worker.active_revision_id
                    or not worker.enabled
                    or worker.member_access == "none"
                ):
                    raise ValueError("Worker unavailable")
                revision = await self.db.get(OrganizationAgentRevision, worker.active_revision_id)
                if not revision or revision.agent_id != worker.id:
                    raise ValueError("Worker revision unavailable")
                current = await self.snapshot(
                    worker, draft_of(revision.snapshot), revision.snapshot
                )
                if current.get("mcp_identities") != revision.snapshot.get("mcp_identities"):
                    raise ValueError("Worker MCP tools changed")
        if draft.tools:
            pins = await pin_capabilities(
                self.db, self.org, ws or "", self.actor, {"tools": draft.tools, "skills": []}
            )
            if pins["mcp_identities"]:
                raise ValueError("Select MCP tools with connector IDs")
        resources = Resources(self.db, self.org)
        await resources.load(data, ws)
        await resources.validate(self.ws, self.actor)
        data.update(
            tools=sorted(
                set(draft.tools)
                | resources.identities.keys()
                | ({"load_skill"} if resources.versions else set())
            ),
            mcp_identities=resources.identities,
            skill_versions=resources.versions,
        )
        return data

    async def require_supervisor(self, role: AgentDefinition, revision: AgentRevision) -> None:
        if (
            not self.ws
            or role.kind != "supervisor"
            or role.org_id != self.org
            or role.workspace_id != self.ws
            or revision.agent_id != role.id
            or revision.workspace_id != self.ws
            or revision.org_id != self.org
            or not await self.db.get(Membership, (self.actor, self.ws), populate_existing=True)
            or not (await self.roles.policy(role.id)).permits(self.actor)
        ):
            raise ValueError("Assistant unavailable")

    async def task_workers(self, attempt: ExecutionAttempt) -> list[AgentDefinition]:
        key = attempt.intent.get("superagent_id")
        revision_id = attempt.intent.get("profile_revision_id")
        if not key or not revision_id:
            raise HTTPException(404)
        role = await self.roles.for_use(key, self.actor, attempt.conversation_id)
        if not role:
            raise HTTPException(404)
        revision = await self.roles.revision(key, revision_id)
        try:
            return await self.authorized_workers(
                role, revision, attempt.intent.get("worker_revisions")
            )
        except ValueError as exc:
            raise HTTPException(404) from exc

    async def new_conversation_workers(
        self, role: AgentDefinition, revision: AgentRevision
    ) -> list[AgentDefinition]:
        workers = await self.authorized_workers(role, revision)
        if not revision.snapshot.get("legacy_worker_pool") and len(workers) != len(
            revision.snapshot.get("worker_ids", [])
        ):
            raise ValueError("Required worker unavailable")
        return workers

    async def authorized_workers(
        self,
        role: AgentDefinition,
        revision: AgentRevision,
        revisions: dict[str, str] | None = None,
    ) -> list[AgentDefinition]:
        """Use the pinned supervisor selection with today's membership and policy."""
        await self.require_supervisor(role, revision)
        workers = []
        for key in sorted(revision.snapshot.get("worker_ids", [])):
            try:
                bindings = revision.snapshot.get("trial_workers")
                if bindings is not None:
                    workers.append(
                        await self.worker(
                            bindings[key], False, revisions, role.draft["conversation"]
                        )
                    )
                else:
                    workers.append(await self.worker(key, bool(role.source_agent_id), revisions))
            except (ValueError, HTTPException):
                continue
        return workers

    async def worker(
        self,
        key: str,
        source: bool,
        revisions: dict[str, str] | None = None,
        conversation: str | None = None,
    ) -> AgentDefinition:
        role = (
            await self.dist.resolve(key, self.actor)
            if source
            else await self.roles.for_use(key, self.actor, conversation)
        )
        if (
            not role
            or role.kind not in ("native", "external")
            or not role.active_revision_id
            or not (await self.roles.policy(role.id)).permits(self.actor)
        ):
            raise ValueError("Worker unavailable")
        revision_id = role.active_revision_id if revisions is None else revisions.get(role.id)
        if not revision_id:
            raise ValueError("Worker outside the original task")
        revision = await self.roles.revision(role.id, revision_id)
        if "model" in revision.snapshot or role.kind == "external":
            current = await self.snapshot(role, draft_of(revision.snapshot), revision.snapshot)
            if current.get("mcp_identities") != revision.snapshot.get("mcp_identities"):
                raise ValueError("Worker MCP tools changed")
        else:
            await validate_agent_env(
                self.db, self.org, self.ws, role.id, revision.snapshot.get("env_ids", [])
            )
        return role

    async def checked(self, row: Definition, draft: Draft) -> Data:
        try:
            return await self.snapshot(row, draft)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    async def preview(self, row: Definition) -> Data:
        data = await self.checked(row, draft_of(row.draft))
        data.pop("credential_id", None)
        data.pop("credential_revision", None)
        return data

    async def publish(
        self, row: Definition, notes: str = "", version_name: str = "", expected: str | None = None
    ) -> Data:
        self.check_version(row, expected)
        draft = draft_of(row.draft)
        data = await self.checked(row, draft)
        data["version_name"] = version_name.strip()
        policy = draft.policy
        if isinstance(row, OrganizationAgent):
            try:
                await self.sources.set_access(
                    row.id,
                    enabled=policy.enabled,
                    access=policy.member_access,
                    user_ids=policy.allowed_user_ids,
                )
            except LookupError as exc:
                raise HTTPException(422, "Unknown member") from exc
            await self.sources.publish(row.id, draft.name, data, notes)
        else:
            await self.apply_local(row, policy, data.get("tools", []))
            history = await self.history(row)
            revision = AgentRevision(
                org_id=self.org,
                workspace_id=row.workspace_id,
                agent_id=row.id,
                version=history[0].version + 1 if history else 1,
                name=draft.name,
                notes=notes,
                snapshot=data,
            )
            self.db.add(revision)
            row.active_revision_id = revision.id
        row.draft_version += 1
        return await self.save(row)

    async def apply_local(self, row: AgentDefinition, policy: Policy, tools: list[str]) -> None:
        ids = policy.allowed_user_ids
        found = await self.db.scalars(
            select(Membership.user_id).where(
                Membership.workspace_id == self.ws, col(Membership.user_id).in_(ids)
            )
        )
        if set(found) != set(ids):
            raise HTTPException(422, "Unknown workspace member")
        local = await self.roles.local_policy(row.id)
        changed = (
            local.enabled != policy.enabled
            or local.member_access != policy.member_access
            or local.allowed_user_ids != ids
            or set(local.allowed_tools) != set(tools)
        )
        local.enabled = policy.enabled
        local.member_access = policy.member_access
        local.allowed_user_ids = ids
        local.allowed_tools = tools
        if changed:
            await invalidate_visibility(self.db, local)
        await self.db.flush()

    async def restore(self, row: Definition, revision_id: str, expected: str | None = None) -> Data:
        self.check_version(row, expected)
        for rev in await self.history(row):
            if rev.id == revision_id:
                draft = draft_of(rev.snapshot)
                if isinstance(draft, Specialist):
                    try:
                        await self.specialist_token(row, rev.snapshot)
                    except ValueError as exc:
                        raise HTTPException(422, str(exc)) from exc
                    row.credential_id = rev.snapshot["credential_id"]
                    row.draft = {**draft.model_dump(), "last_check": rev.snapshot["last_check"]}
                else:
                    await self.checked(row, draft)
                    row.draft = draft.model_dump()
                row.draft_version += 1
                return await self.save(row)
        raise HTTPException(404, "Revision unavailable")

    async def workspace(self) -> Workspace:
        ws = await self.db.scalar(
            select(Workspace).where(Workspace.id == self.ws, Workspace.org_id == self.org)
        )
        if not ws:
            raise HTTPException(404)
        return ws

    async def public(self, row: AgentDefinition, admin: bool = False) -> Data | None:
        if not row.active_revision_id:
            return None
        policy = await self.roles.policy(row.id)
        if not policy.permits(self.actor) and not admin:
            return None
        rev = await self.roles.revision(row.id, row.active_revision_id)
        data = rev.snapshot
        info: Data = {
            "id": row.id,
            "kind": row.kind,
            "name": data["name"],
            "description": data.get("description", ""),
            "avatar": data.get("avatar", ""),
            "active_revision_id": rev.id,
            "available": policy.permits(self.actor),
            "is_default": False,
        }
        if row.kind == "supervisor":
            info["model"] = data.get("model")
        try:
            draft = draft_of(data)
            if isinstance(draft, Profile) and data.get("legacy_worker_pool"):
                # Historical workspaces offered different Workers to each member.
                draft.worker_ids = [w.id for w in await self.authorized_workers(row, rev)]
            checked = await self.snapshot(row, draft, data)
            if checked.get("mcp_identities") != data.get("mcp_identities"):
                raise ValueError("Review changed MCP tools")
        except (ValueError, HTTPException):
            info.update(available=False, repair="Review model, worker, credential and tool access")
        if info["available"]:
            info.update(self.a2a_details(data))
            info["is_default"] = (await self.workspace()).default_superagent_id == row.id
        if "protocol" in data:
            info["protocol"] = data["protocol"]
        if admin:
            if "protocol" in data:
                info["endpoint"] = data["endpoint"]
            info["source_agent_id"] = row.source_agent_id
            info["policy"] = (await self.roles.local_policy(row.id)).model_dump(
                include={"enabled", "allowed_user_ids", "member_access"}
            )
        return info
