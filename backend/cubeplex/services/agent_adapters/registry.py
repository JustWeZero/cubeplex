"""Resolve external tasks against the authorized worker revision."""

import json
from hashlib import sha256
from typing import Any, Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.llm.snapshot import LLMSnapshot
from cubeplex.models import AgentTask, Conversation, ExecutionAttempt, ExternalOperation
from cubeplex.models.agent_role import AgentDefinition, AgentRevision
from cubeplex.repositories.agent_role import RoleRepository, single_run
from cubeplex.repositories.base import ScopedRepository
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.services.orchestration.delegation import Delegate, handoff
from cubeplex.services.orchestration.files import authorized_version
from cubeplex.services.orchestration.tasks import TaskScope


def fingerprint(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    org_id: str
    agent_id: str
    revision_id: str
    workspace_id: str
    user_ids: list[str]
    kind: Literal["workflow", "chatflow", "agent", "hermes", "a2a"]
    endpoint: str
    credential_id: str
    settings: dict[str, Any]
    timeout_seconds: int = Field(20, ge=1, le=900)
    allow_attachment: bool
    value_revision: int

    def revisions(self) -> dict[str, Any]:
        settings = self.settings or {}
        return {
            "destination": fingerprint([self.endpoint, settings.get("ca_pem")]),
            "protocol": self.kind,
            "identity": fingerprint([self.credential_id, settings.get("remote_profile")]),
            "credential": self.value_revision,
            "inputs": fingerprint(
                [
                    settings.get("input_mapping"),
                    settings.get("input_schema"),
                    settings.get("last_check", {}).get("capabilities", {}).get("user_input_form"),
                    self.allow_attachment,
                ]
            ),
        }

    def digest(self, revisions: dict[str, Any] | None = None) -> str:
        return fingerprint(
            [
                self.org_id,
                self.workspace_id,
                self.agent_id,
                self.revision_id,
                self.user_ids,
                revisions or self.revisions(),
            ]
        )

    def permits(self, url: httpx.URL) -> bool:
        base = httpx.URL(self.endpoint)
        prefix = base.path.rstrip("/")
        return (
            url.scheme == base.scheme
            and url.netloc == base.netloc
            and not url.userinfo
            and (url.path == prefix or url.path.startswith(prefix + "/"))
            and ".." not in url.path.split("/")
        )


class Operations(ScopedRepository[ExternalOperation]):
    model = ExternalOperation

    async def conversation(
        self, attempt: ExecutionAttempt, item: Binding, actor: str
    ) -> ExternalOperation | None:
        if item.kind not in ("chatflow", "agent", "a2a", "hermes"):
            return None
        query = (
            self._scoped_select()
            .join(AgentTask, col(AgentTask.id) == ExternalOperation.task_id)
            .join(ExecutionAttempt, col(ExecutionAttempt.id) == ExternalOperation.attempt_id)
            .where(
                AgentTask.actor_user_id == actor,
                AgentTask.conversation_id == attempt.conversation_id,
                col(AgentTask.cancelled).is_(False),
                AgentTask.attempt_id == ExecutionAttempt.id,
                ExecutionAttempt.instance_id == attempt.instance_id,
                ExecutionAttempt.status == "completed",
                ExternalOperation.state == "success",
                col(ExternalOperation.remote_session).is_not(None),
            )
        )
        source = attempt.intent["route"].get("task_id")
        if source:
            query = query.where(AgentTask.id == source)
        previous: ExternalOperation | None = await self.session.scalar(
            query.order_by(col(ExecutionAttempt.created_at).desc()).limit(1)
        )
        if previous and previous.binding_hash != item.digest():
            previous = None
        if source and not previous:
            raise HTTPException(409)
        return previous

    async def lookup(self, task_id: str) -> ExternalOperation | None:
        query = self._scoped_select().where(ExternalOperation.task_id == task_id)
        return (await self.session.execute(query)).scalar_one_or_none()


class ExternalRequest(Delegate):
    accept_extracted_text: bool = Field(
        default=False, strict=True, description="Opt in only when text alone meets the goal."
    )
    continue_task_id: str | None = None


async def admit(
    scope: TaskScope, parent_id: str, body: ExternalRequest, snapshot: LLMSnapshot
) -> dict[str, Any]:
    ctx = scope.ctx
    result = await handoff(scope, parent_id, body, snapshot, channel="external")
    task, attempt = await scope.load(result["task_id"])
    ops = Operations(scope.db, org_id=ctx.org_id, workspace_id=ctx.workspace_id)
    op = await ops.lookup(task.id)
    if not op or not op.delivery or attempt.intent.get("role_kind") != "external":
        raise HTTPException(404)
    request = fingerprint(body.model_dump())
    if "request" in op.delivery:
        if request != op.delivery["request"]:
            raise HTTPException(409)
        return result
    item = await resolve_operation(scope.db, attempt, ctx.user.id, op.target)
    if body.continue_task_id:
        source, prior = await scope.load(body.continue_task_id)
        previous = await ops.lookup(source.id)
        if (
            not previous
            or previous.state != "success"
            or prior.status != "completed"
            or previous.binding_hash != item.digest()
            or previous.target != op.target
            or not previous.remote_session
            or source.root_task_id != task.root_task_id
            or source.cancelled
        ):
            raise HTTPException(409)
        if item.kind == "agent":
            pinned = (previous.delivery or {}).get("agent_session")
            if not pinned or body.inputs:
                raise HTTPException(409, "Start a new Agent task")
            op.delivery = {**op.delivery, "agent_session": pinned}
        op.previous_id = previous.id
        op.remote_user = previous.remote_user
        op.remote_session = previous.remote_session
    if file := body.attachment:
        if item.kind not in ("agent", "a2a") or not item.allow_attachment:
            raise HTTPException(403)
        await authorized_version(scope, file.file_id, file.version, task)
        op.file_id = file.file_id
        op.version = file.version
        op.delivery = {**op.delivery, "accept_extracted_text": body.accept_extracted_text}
    op.delivery = {**op.delivery, "request": request}
    return result


def supports_direct_chat(revision: AgentRevision) -> bool:
    return revision.snapshot.get("protocol") in ("chatflow", "agent")


async def direct_revision(roles: RoleRepository, target: str, actor: str) -> AgentRevision:
    role = await roles.for_use(target, actor)
    if (
        not role
        or role.kind != "external"
        or not role.active_revision_id
        or not (await roles.policy(role.id)).permits(actor)
    ):
        raise HTTPException(404)
    revision = await roles.revision(role.id, role.active_revision_id)
    if not supports_direct_chat(revision) and not single_run(revision.snapshot):
        raise HTTPException(409, "Direct chat is unavailable for this protocol")
    return revision


async def resolve_operation(
    db: AsyncSession, attempt: ExecutionAttempt, actor: str, target: str
) -> Binding:
    ws, org = attempt.workspace_id, attempt.org_id
    if attempt.intent.get("role_kind") != "external" or attempt.intent.get(
        "worker_revisions", {}
    ).get(attempt.agent_id) != attempt.intent.get("revision_id"):
        raise HTTPException(404)
    roles = RoleRepository(db, org_id=org, workspace_id=ws)
    role = await roles.for_use(attempt.agent_id, actor, attempt.conversation_id)
    if not role or role.kind != "external" or not (await roles.policy(role.id)).permits(actor):
        raise HTTPException(404)
    rev = await roles.revision(role.id, attempt.intent["revision_id"])
    if attempt.agent_id != target:
        raise HTTPException(404)
    if not attempt.intent.get("superagent_id"):
        # A missing supervisor alone never grants permission to dispatch.
        conversation = await db.get(Conversation, attempt.conversation_id)
        if (
            not conversation
            or conversation.workspace_id != ws
            or conversation.org_id != org
            or conversation.superagent_id
            or conversation.attributes.get("direct_agent_id") != target
            or conversation.creator_user_id != actor
            or not (
                supports_direct_chat(rev)
                or (
                    conversation.attributes.get("single_revision") == rev.id
                    and single_run(rev.snapshot)
                )
            )
        ):
            raise HTTPException(404)
        if rev.snapshot["protocol"] == "agent":
            if (
                not role.active_revision_id
                or conversation.attributes.get("agent_revision") != rev.id
            ):
                raise HTTPException(409, "Start a new Agent conversation")
            if role.active_revision_id != rev.id:
                active = await roles.revision(role.id, role.active_revision_id)
                identity = (
                    "endpoint",
                    "protocol",
                    "ca_pem",
                    "credential_id",
                    "credential_revision",
                )
                if any(active.snapshot.get(k) != rev.snapshot.get(k) for k in identity):
                    raise HTTPException(409, "Agent destination changed. Start a new conversation")
        return await worker_binding(db, role, actor, rev)
    if not (await roles.policy(attempt.intent["superagent_id"])).permits(actor):
        raise HTTPException(404)
    supervisor = await roles.for_use(
        attempt.intent["superagent_id"], actor, attempt.conversation_id
    )
    if not supervisor or supervisor.kind != "supervisor":
        raise HTTPException(404)
    profile = await roles.revision(supervisor.id, attempt.intent["profile_revision_id"])
    worker_key = role.source_agent_id if supervisor.source_agent_id else role.id
    if worker_key not in profile.snapshot["worker_ids"]:
        raise HTTPException(404)
    return await worker_binding(db, role, actor, rev)


async def worker_binding(
    db: AsyncSession, role: AgentDefinition, actor: str, revision: AgentRevision
) -> Binding:
    org, ws = role.org_id, role.workspace_id
    data = revision.snapshot
    credential_id = data["credential_id"]
    owner = role.source_agent_id or role.id
    credential = await CredentialRepository(db, org_id=org).lock(credential_id)
    if (
        not credential
        or credential.kind != "agent_adapter"
        or not credential.name.startswith(f"{owner}:")
        or credential.value_revision != data["credential_revision"]
    ):
        raise HTTPException(404)
    kind = data["protocol"]
    return Binding(
        org_id=org,
        agent_id=role.id,
        revision_id=revision.id,
        workspace_id=ws,
        user_ids=[actor],
        kind=kind,
        endpoint=data["endpoint"],
        credential_id=credential_id,
        timeout_seconds=data["timeout_seconds"],
        allow_attachment=data["allow_attachment"],
        settings=data,
        value_revision=credential.value_revision,
    )


def register(
    db: AsyncSession,
    task: AgentTask,
    attempt: ExecutionAttempt,
    target: str,
    item: Binding,
    previous: ExternalOperation | None = None,
) -> None:
    revisions = attempt.intent.get("agent_revisions", {}).get(item.agent_id, item.revisions())
    op = ExternalOperation(
        org_id=task.org_id,
        workspace_id=task.workspace_id,
        task_id=task.id,
        attempt_id=attempt.id,
        target=target,
        binding_hash=item.digest(revisions),
        delivery={"revisions": revisions, "credential_id": item.credential_id},
        previous_id=previous.id if previous else None,
        remote_user=previous.remote_user if previous else attempt.id,
        remote_session=previous.remote_session if previous else None,
    )
    if previous and attempt.intent.get("agent_form") and previous.delivery:
        if refs := previous.delivery.get("agent_file_inputs"):
            op.delivery = {**(op.delivery or {}), "agent_file_inputs": refs}
    db.add(op)
    attempt.queue = "external"
    # Direct chats have no supervisor snapshot. Include the selected protocol in task views.
    attempt.intent = {
        **attempt.intent,
        "external_operation": op.id,
        "agent_revisions": {**attempt.intent.get("agent_revisions", {}), item.agent_id: revisions},
    }


async def require_inbound(db: AsyncSession, org: str, ws: str, actor: str, agent_id: str) -> None:
    roles = RoleRepository(db, org_id=org, workspace_id=ws)
    role = await roles.for_use(agent_id, actor)
    if not role or role.kind != "native":
        raise HTTPException(404)
    policy = await roles.policy(agent_id)
    if not policy.permits(actor) or actor not in (policy.a2a_inbound_users or []):
        raise HTTPException(404)
