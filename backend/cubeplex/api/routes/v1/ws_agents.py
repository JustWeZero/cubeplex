"""Workspace-managed professional roles and isolated previews."""

import asyncio
from collections.abc import Coroutine
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Any, Literal

from cubeloop.errors import ProviderError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.api.schemas.orchestration import READ_ERRORS, ErrorDetail, InputError
from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import require_admin, require_member
from cubeplex.db import get_session
from cubeplex.llm.resolver import resolve_model_preset
from cubeplex.llm.snapshot import load_llm_snapshot
from cubeplex.models import ExecutionAttempt, Role
from cubeplex.models.agent_role import AgentDefinition, AgentPolicy, AgentRevision
from cubeplex.prompts.system import BASE_SYSTEM_PROMPT
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.services.agent_capabilities import role_prompt
from cubeplex.services.agent_distribution import AgentDistribution
from cubeplex.services.conversation_execution import ConversationExecutionService
from cubeplex.services.llm_oneshot import OneshotProviderError, run_oneshot_llm
from cubeplex.streams.conversation_events import append_event
from cubeplex.workers.model import WorkerModelError, build_worker_model, load_snapshot_and_release

router = APIRouter(prefix="/ws/{workspace_id}/agents", tags=["workspace-agents"])
Admin = Annotated[RequestContext, Depends(require_admin)]
Member = Annotated[RequestContext, Depends(require_member)]
Session = Annotated[AsyncSession, Depends(get_session)]
Name = Annotated[str, Field(min_length=1, max_length=128)]


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: Name
    description: str = Field(default="", max_length=2000)
    system_prompt: str = Field(min_length=1, max_length=64000)
    model_id: Name
    tools: list[Name] = []
    skills: list[Name] = []
    env_ids: list[Name] = []
    input_schema: dict[str, Any] = {}
    output_schema: dict[str, Any] = {}


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    allowed_user_ids: list[Name]
    allowed_tools: list[Name]


class Publication(BaseModel):
    name: Name
    notes: str = Field(default="", max_length=4000)


class Preview(BaseModel):
    message: str = Field(min_length=1, max_length=32000)


class PreviewAnswer(BaseModel):
    answer: str


class AgentMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    name: str
    description: str


class PublishedAgent(AgentMetadata):
    """Members see only enabled, published roles."""

    enabled: Literal[True]
    active_revision_id: str


class RevisionOut(BaseModel):
    id: str
    name: str
    notes: str
    version: int
    created_at: AwareDatetime


class ManagedAgent(AgentMetadata):
    """Only workspace admins receive drafts, policy details and revision history."""

    enabled: bool
    active_revision_id: str | None
    draft: Draft
    allowed_user_ids: list[str]
    allowed_tools: list[str]
    revisions: list[RevisionOut]


def repo(ctx: Member, session: Session) -> RoleRepository:
    return RoleRepository(session, org_id=ctx.org_id, workspace_id=ctx.workspace_id)


Roles = Annotated[RoleRepository, Depends(repo)]


async def present(
    ctx: RequestContext, roles: RoleRepository, role: AgentDefinition
) -> dict[str, Any] | None:
    if role.kind != "native":
        return None
    policy = await roles.policy(role.id)
    admin = ctx.role == Role.ADMIN and role.source_agent_id is None
    if not admin and (not role.active_revision_id or not policy.permits(ctx.user.id)):
        return None
    revisions = await roles.revisions(role.id)
    data = role.draft if admin else revisions[0].snapshot
    result: dict[str, Any] = {
        "id": role.id,
        "name": data["name"],
        "description": data.get("description", ""),
        "enabled": policy.enabled,
        "active_revision_id": role.active_revision_id,
    }
    if admin:
        result.update(
            draft=role.draft,
            allowed_user_ids=policy.allowed_user_ids,
            allowed_tools=policy.allowed_tools,
            revisions=[
                {
                    "id": r.id,
                    "name": r.name,
                    "notes": r.notes,
                    "version": r.version,
                    "created_at": r.created_at,
                }
                for r in revisions
            ],
        )
    return result


@router.get("", response_model=list[ManagedAgent | PublishedAgent], responses=READ_ERRORS)
async def list_agents(ctx: Member, roles: Roles) -> list[dict[str, Any]]:
    await AgentDistribution(roles.session, ctx.org_id, ctx.workspace_id).refresh_catalog(
        ctx.user.id
    )
    await roles.session.commit()
    return [
        item for role in await roles.list(limit=10000) if (item := await present(ctx, roles, role))
    ]


@router.get("/{agent_id}", response_model=ManagedAgent | PublishedAgent, responses=READ_ERRORS)
async def get_agent(agent_id: str, ctx: Member, roles: Roles) -> dict[str, Any]:
    role = await roles.get(agent_id)
    if role and role.source_agent_id:
        role = await roles.for_use(role.id, ctx.user.id)
        await roles.session.commit()
    if role and (result := await present(ctx, roles, role)):
        return result
    raise HTTPException(404, "Agent unavailable")


async def locked(agent_id: str, roles: Roles, ctx: Admin) -> AgentDefinition:
    role = await roles.locked(agent_id)
    if not role or role.kind != "native" or role.source_agent_id:
        raise HTTPException(404, "Agent unavailable")
    return role


Locked = Annotated[AgentDefinition, Depends(locked)]


async def save(ctx: RequestContext, roles: RoleRepository, role: AgentDefinition) -> dict[str, Any]:
    await roles.session.commit()
    return await get_agent(role.id, ctx, roles)


@router.post("", response_model=ManagedAgent, responses=READ_ERRORS)
async def create_agent(body: Draft, ctx: Admin, roles: Roles) -> dict[str, Any]:
    role = AgentDefinition(
        org_id=ctx.org_id, workspace_id=ctx.workspace_id, draft=body.model_dump()
    )
    roles.session.add(role)
    await roles.session.flush()
    roles.session.add(
        AgentPolicy(org_id=ctx.org_id, workspace_id=ctx.workspace_id, agent_id=role.id)
    )
    return await save(ctx, roles, role)


@router.put("/{agent_id}/draft", response_model=ManagedAgent, responses=READ_ERRORS)
async def edit_draft(body: Draft, ctx: Admin, role: Locked, roles: Roles) -> dict[str, Any]:
    role.draft = body.model_dump()
    return await save(ctx, roles, role)


class InboundAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_ids: list[Name]


@router.put("/{agent_id}/a2a-inbound", responses=READ_ERRORS)
async def set_inbound(body: InboundAccess, role: Locked, roles: Roles) -> InboundAccess:
    policy = await roles.local_policy(role.id)
    policy.a2a_inbound_users = body.user_ids
    await roles.session.commit()
    return body


@router.put("/{agent_id}/policy", response_model=ManagedAgent, responses=READ_ERRORS)
async def update_policy(body: Policy, ctx: Admin, role: Locked, roles: Roles) -> dict[str, Any]:
    policy = await roles.policy(role.id)
    changed = policy.enabled != body.enabled or policy.allowed_user_ids != body.allowed_user_ids
    lost_read = (
        "read_task_inbox" in policy.allowed_tools and "read_task_inbox" not in body.allowed_tools
    )
    policy.enabled = body.enabled
    policy.allowed_user_ids = body.allowed_user_ids
    policy.allowed_tools = body.allowed_tools
    if changed or lost_read:
        execution = ConversationExecutionService(
            roles.session, org_id=ctx.org_id, workspace_id=ctx.workspace_id
        )
        conversations = await roles.session.scalars(
            select(ExecutionAttempt.conversation_id)
            .where(
                ExecutionAttempt.agent_id == role.id,
                ExecutionAttempt.org_id == ctx.org_id,
                ExecutionAttempt.workspace_id == ctx.workspace_id,
            )
            .distinct()
            .order_by(col(ExecutionAttempt.conversation_id))
        )
        for cid in conversations:
            await append_event(roles.session, cid, event_type="visibility_changed", data={})
            await execution.stop_ineligible_readers(cid, datetime.now(UTC))
    return await save(ctx, roles, role)


@router.post(
    "/{agent_id}/publish",
    response_model=ManagedAgent,
    responses={**READ_ERRORS, 422: {"model": InputError}},
)
async def publish(
    body: Publication, ctx: Admin, role: Locked, roles: Roles, request: Request
) -> dict[str, Any]:
    snap = await load_llm_snapshot(roles.session, ctx.org_id, request.app.state.encryption_backend)
    preset = resolve_model_preset(snap, role.draft["model_id"])
    from cubeplex.services.agent_capabilities import pin_capabilities

    try:
        from cubeplex.services.agent_env import validate_agent_env

        await validate_agent_env(
            roles.session, ctx.org_id, ctx.workspace_id, role.id, role.draft.get("env_ids", [])
        )
        pinned = await pin_capabilities(
            roles.session, ctx.org_id, ctx.workspace_id, ctx.user.id, role.draft
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    previous = await roles.revisions(role.id)
    revision = AgentRevision(
        org_id=ctx.org_id,
        workspace_id=ctx.workspace_id,
        agent_id=role.id,
        name=body.name,
        notes=body.notes,
        version=previous[0].version + 1 if previous else 1,
        snapshot={**role.draft, **pinned, "chain": list(preset.chain)},
    )
    roles.session.add(revision)
    role.active_revision_id = revision.id
    return await save(ctx, roles, role)


@router.post(
    "/{agent_id}/revisions/{revision_id}/restore",
    response_model=ManagedAgent,
    responses=READ_ERRORS,
)
async def restore(revision_id: str, ctx: Admin, role: Locked, roles: Roles) -> dict[str, Any]:
    for revision in await roles.revisions(role.id):
        if revision.id == revision_id:
            role.draft = {k: v for k, v in revision.snapshot.items() if k in Draft.model_fields}
            return await save(ctx, roles, role)
    raise HTTPException(404, "Revision unavailable")


async def _while_connected(request: Request, inference: Coroutine[Any, Any, str]) -> str:
    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            continue

    model = asyncio.create_task(inference)
    watcher = asyncio.create_task(disconnected())
    try:
        await asyncio.wait((model, watcher), return_when=asyncio.FIRST_COMPLETED)
        if model.done():
            return model.result()
        raise HTTPException(499, "Preview client disconnected")
    finally:
        watcher.cancel()
        model.cancel()
        await asyncio.gather(watcher, model, return_exceptions=True)


@router.post(
    "/{agent_id}/test",
    response_model=PreviewAnswer,
    responses={
        **READ_ERRORS,
        422: {"model": InputError},
        499: {"model": ErrorDetail, "description": "Preview client disconnected."},
        502: {
            "model": ErrorDetail,
            "description": "Preview model did not return a complete answer.",
        },
    },
)
async def preview(
    agent_id: str, body: Preview, ctx: Admin, roles: Roles, request: Request
) -> dict[str, str]:
    role = await roles.get(agent_id)
    if not role or role.kind != "native" or role.source_agent_id:
        raise HTTPException(404, "Agent unavailable")
    try:
        async with AsyncExitStack() as stack:
            inference = run_oneshot_llm(
                roles.session,
                ctx.org_id,
                request.app.state.encryption_backend,
                load_llm_snapshot=load_snapshot_and_release,
                resolve_preset=resolve_model_preset,
                build_chain_model=partial(build_worker_model, stack=stack),
                preset=role.draft["model_id"],
                system_prompt=BASE_SYSTEM_PROMPT + "\n\n" + role_prompt(role.draft),
                user_prompt=body.message,
                max_output_tokens=4096,
                operation="agent_preview",
            )
            answer = await _while_connected(request, inference)
    except WorkerModelError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OneshotProviderError, ProviderError) as exc:
        raise HTTPException(502, "The preview model did not return a complete answer") from exc
    return {"answer": answer}


@router.post("/{agent_id}/copy", response_model=ManagedAgent)
async def copy_worker(
    agent_id: str, model_id: Name, ctx: Admin, roles: Roles, request: Request
) -> dict[str, Any]:
    role = await roles.get(agent_id)
    if not role or role.kind != "native" or not role.source_agent_id:
        raise HTTPException(404, "Agent unavailable")
    snapshot = await load_llm_snapshot(
        roles.session, ctx.org_id, request.app.state.encryption_backend
    )
    resolve_model_preset(snapshot, model_id)
    try:
        private = await AgentDistribution(roles.session, ctx.org_id, ctx.workspace_id).copy_private(
            role.source_agent_id, ctx.user.id
        )
    except LookupError as exc:
        raise HTTPException(404, "Agent unavailable") from exc
    private.draft = Draft(
        name=private.draft["name"],
        description=private.draft.get("description", ""),
        system_prompt=private.draft["system_prompt"],
        model_id=model_id,
    ).model_dump()
    return await save(ctx, roles, private)
