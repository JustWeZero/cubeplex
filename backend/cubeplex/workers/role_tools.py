"""Apply the same live capability check to eager and deferred tools."""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from typing import Any

import httpx
from cubeloop.agent.types import AgentTool, AgentToolResult
from cubeloop.deferred import DeferredToolGroup
from cubeloop.hitl import CheckpointedChannel
from cubeloop.providers.base import TextContent
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.agents.actions.capabilities.conversation_history import (
    InstancePage,
    authorized_instance,
    instance_page,
)
from cubeplex.config import config
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db.engine import async_session_maker
from cubeplex.mcp.dependencies import build_user_token_signer, effective_connector_service
from cubeplex.mcp.disclosure import (
    build_deferred_groups,
    disclosure_active,
    load_disclosure_settings,
)
from cubeplex.mcp.effective import MCPRuntimeConnectorSpec
from cubeplex.mcp.oauth.metadata import OAuthMetadataDiscovery
from cubeplex.models import AgentTask, ConversationExecutionAdmission
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.repositories.memory import MemoryRepository
from cubeplex.services.agent_capabilities import (
    INSTANCE_SANDBOX_TOOLS,
    role_prompt,
    skill_catalog,
    tool_identities,
)
from cubeplex.services.agent_config import is_memory_enabled
from cubeplex.services.memory import MemoryService
from cubeplex.tools.builtin.load_skill import LoadSkillInput
from cubeplex.tools.builtin.memory import create_memory_tools
from cubeplex.tools.registry import list_builtin_tools
from cubeplex.utils.tokens import approx_tokens_of
from cubeplex.workers.files import file_tools


def grant_bindings(specs: list[MCPRuntimeConnectorSpec]) -> dict[str, tuple[str | None, ...]]:
    from cubeplex.mcp.disclosure import _compute_namespaced_tool_names

    return {
        name: (
            spec.grant_scope,
            spec.grant.id if spec.grant else None,
            spec.credential_id,
            spec.refresh_credential_id,
            spec.auth_method,
        )
        for spec in specs
        for name in _compute_namespaced_tool_names(spec, specs)
    }


async def live_tools(db: AsyncSession, attempt: ExecutionAttempt, user_id: str) -> set[str]:
    repo = RoleRepository(db, org_id=attempt.org_id, workspace_id=attempt.workspace_id)
    policy = await repo.policy(attempt.definition_id)
    if not policy.permits(user_id):
        raise PermissionError("Role access revoked")
    if attempt.is_supervisor and attempt.intent.get("trial_id"):
        revision = await repo.revision(attempt.definition_id, attempt.intent["revision_id"])
        return set(revision.snapshot.get("tools", []))
    return set(policy.allowed_tools)


Consent = Callable[[str, BaseModel], Awaitable[None]]


def guarded(
    tool: AgentTool[Any], check: Callable[[str], Awaitable[None]], consent: Consent | None = None
) -> AgentTool[Any]:
    async def execute(*args: Any, **kwargs: Any) -> AgentToolResult:
        await check(tool.name)
        if consent:
            await consent(tool.name, args[1] if len(args) > 1 else kwargs["args"])
            await check(tool.name)
        return await tool.execute(*args, **kwargs)

    if consent:
        return replace(tool, execute=execute, execution_mode="sequential")
    return replace(tool, execute=execute)


def restrict_group(
    group: DeferredToolGroup,
    allowed: set[str],
    check: Callable[[str], Awaitable[None]],
    consent: Consent | None = None,
    capture: Callable[[AgentTool[Any]], AgentTool[Any]] | None = None,
) -> DeferredToolGroup:
    names = sorted(n for n in group.tool_names if n in allowed)

    async def load() -> list[AgentTool[Any]]:
        for name in names:
            await check(name)
        loaded = sorted(await group.loader(), key=lambda t: t.name)
        return [
            guarded(capture(t) if capture else t, check, consent) for t in loaded if t.name in names
        ]

    return replace(group, tool_names=names, loader=load)


async def role_inputs(
    stack: AsyncExitStack,
    lease: ExecutionLease,
    attempt: ExecutionAttempt,
    backend: EncryptionBackend,
    ask: AgentTool[Any],
    context_window: int,
    channel: CheckpointedChannel | None = None,
    *,
    subagent: AgentTool[Any] | None = None,
    child_id: str | None = None,
) -> tuple[str, list[AgentTool[Any]], list[DeferredToolGroup]]:
    org, ws = attempt.org_id, attempt.workspace_id
    async with async_session_maker() as db:
        admission = await db.get(ConversationExecutionAdmission, attempt.admission_id)
        assert admission
        user_id = admission.actor_user_id
        repo = RoleRepository(db, org_id=org, workspace_id=ws)
        revision = await repo.revision(attempt.definition_id, attempt.intent["revision_id"])
        snapshot = revision.snapshot
        allowed = set(snapshot.get("tools", [])) & await live_tools(db, attempt, user_id)
        if attempt.is_supervisor:
            allowed.add("ask_user")
        prompt = role_prompt(snapshot)
        if attempt.autonomous:
            prompt += (
                "\nUse ask_user before taking action when missing details or ambiguity "
                "about the intended goal would affect the outcome. Never guess the target."
            )
        skills = snapshot.get("skill_versions", {})
        identities = snapshot.get("mcp_identities", {})
        specs = (
            await effective_connector_service(db, org).list_runtime_specs(ws, user_id)
            if identities
            else []
        )

    bindings = grant_bindings(specs)

    async def check(name: str) -> None:
        if name not in allowed:
            raise PermissionError("Unpublished tool")
        async with async_session_maker() as session:
            if not await ExecutionAttemptRepository(session).lock_owned(lease, check_jobs=True):
                raise PermissionError("Worker lease lost")
            await authorized_instance(session, attempt, user_id)
            live = await live_tools(session, attempt, user_id)
            if name not in live and not (attempt.is_supervisor and name == "ask_user"):
                raise PermissionError("Tool access revoked")
            if name in identities:
                current = await effective_connector_service(session, org).list_runtime_specs(
                    ws, user_id
                )
                if tool_identities(current).get(name) != identities[name] or grant_bindings(
                    current
                ).get(name) != bindings.get(name):
                    raise PermissionError("Connector or tool changed")

    async def approve(name: str, params: BaseModel, call_id: str | None = None) -> None:
        from cubeplex.services.agent_adapters.registry import fingerprint
        from cubeplex.services.write_approval import consent_policy, question

        action = f"{attempt.agent_id}/{name}"
        values = params.model_dump(mode="json")

        async def identity(db: AsyncSession) -> list[Any]:
            grant = bindings.get(name)
            revisions = []
            if grant:
                for credential_id in grant[2:4]:
                    if credential_id:
                        credential = await CredentialRepository(db, org_id=org).get(credential_id)
                        if not credential:
                            raise PermissionError("Missing credential")
                        revisions.append(credential.value_revision)
            binding = [identities.get(name), grant, revisions, values]
            if call_id:
                binding.append([child_id, call_id] if child_id else call_id)
            return binding

        async with async_session_maker.begin() as db:
            current = await ExecutionAttemptRepository(db).lock_owned(lease)
            if not current:
                raise PermissionError
            binding = await identity(db)
            key, writes = await consent_policy(db, current, user_id, action, binding)
            if not writes:
                return
            token = fingerprint([action, binding, key] if call_id else [action, binding])
            if call_id and call_id in current.intent.get("submission_repair", ()):
                if token in current.intent.get("consumed_actions", ()):
                    # This exact, approved call never advanced beyond prepared.
                    return
                if key:
                    raise PermissionError("Cannot repair an unapproved write")
        if key:
            if not channel:
                raise PermissionError
            answer = await channel.ask([question(key, action, values)])
            if answer != {key: "approve"}:
                raise PermissionError("Action declined")
        async with async_session_maker.begin() as db:
            current = await ExecutionAttemptRepository(db).lock_owned(lease)
            if (
                not current
                or binding != await identity(db)
                or (key, writes) != await consent_policy(db, current, user_id, action, binding)
            ):
                raise PermissionError("Action changed")
            consumed = current.intent.get("consumed_actions", [])
            if token in consumed:
                raise PermissionError("Action already attempted")
            current.intent = {**current.intent, "consumed_actions": [*consumed, token]}

    consent = approve if attempt.enforce_write_policy else None

    @asynccontextmanager
    async def memory() -> AsyncIterator[MemoryService]:
        async with async_session_maker.begin() as db:
            if not await ExecutionAttemptRepository(db).lock_owned(lease):
                raise PermissionError("Worker lease lost")
            await authorized_instance(db, attempt, user_id)
            if not await is_memory_enabled(db, org, ws):
                raise PermissionError("Workspace memory disabled")
            memory_repo = MemoryRepository(
                db,
                user_id=user_id,
                org_id=org,
                workspace_id=ws,
                agent_id=attempt.definition_id,
                auto_commit=False,
            )
            yield MemoryService(memory_repo, user_id=user_id, org_id=org, workspace_id=ws)

    async def read_page(tool_call_id: str, args: InstancePage, **kwargs: Any) -> AgentToolResult:
        async with async_session_maker() as db:
            result = await instance_page(db, attempt, user_id, args)
        return AgentToolResult(content=[TextContent(text=json.dumps(result, ensure_ascii=False))])

    async def load_skill(tool_call_id: str, args: LoadSkillInput, **kwargs: Any) -> AgentToolResult:
        name = args.skill_name
        if name not in skills:
            raise PermissionError("Unpublished skill")
        async with async_session_maker() as db:
            catalog = skill_catalog(db)
            current = await catalog.find_enabled_by_name(ws, org_id=org, name=name)
            if not current or current.skill_version_id != skills[name]:
                raise PermissionError("Skill disabled or changed")
            content = await catalog.fetch_skill_md(current.skill_version_id)
        return AgentToolResult(content=[TextContent(text=content)])

    history = AgentTool(
        name="read_instance_history",
        description="Read older original messages in this instance using next_before_seq.",
        parameters=InstancePage,
        execute=read_page,
    )
    memories = (
        []
        if attempt.intent.get("trial_id")
        else create_memory_tools(
            service_factory=memory, conversation_id=attempt.conversation_id, run_id=attempt.run_id
        )
    )
    from cubeplex.workers.collaboration import inbox_tool

    local = [ask, inbox_tool(lease), *file_tools(lease), *list_builtin_tools(), history, *memories]
    if attempt.is_supervisor:
        # Collaboration tools are supplied once by the supervisor session.
        local = [t for t in local if t.name != "read_task_inbox"]
    if skills:
        local.append(
            AgentTool(
                name="load_skill",
                description="Load instructions for one published skill: "
                + ", ".join(sorted(skills)),
                parameters=LoadSkillInput,
                execute=load_skill,
            )
        )
    if INSTANCE_SANDBOX_TOOLS & allowed:
        from cubeplex.workers.instance_sandbox import instance_tools

        local.extend(await instance_tools(stack, attempt, user_id, backend))
    tools = [
        guarded(t, check, consent if t.name in {"execute", "delete_file"} else None)
        for t in local
        if t.name in allowed and t.name not in identities
    ]
    tools.sort(key=lambda t: t.name)
    current = tool_identities(specs)
    permitted = {n for n in allowed if n in identities and current.get(n) == identities[n]}
    if not permitted:
        return prompt, tools, []
    http = await stack.enter_async_context(httpx.AsyncClient(timeout=30))
    redis = await stack.enter_async_context(Redis.from_url(config.redis.url, decode_responses=True))
    capture = None
    if not attempt.is_supervisor and (
        config.get("tool_jobs.enabled") is True or attempt.intent.get("has_tool_jobs")
    ):
        from cubeplex.mcp.disclosure import _compute_namespaced_tool_names
        from cubeplex.services.tool_job_access import operation_identity
        from cubeplex.workers.tool_jobs import capture_receipt, job_tools

        pinned = {}
        async with async_session_maker() as db:
            task = await db.get(AgentTask, attempt.task_id) if attempt.task_id else None
            for spec in specs:
                cached = [item for item in spec.tools_cache if item.get("name")]
                names = _compute_namespaced_tool_names(spec, specs)
                for name, item in zip(names, cached, strict=True):
                    if name in permitted:
                        pinned[name] = await operation_identity(
                            db, spec, item, current[name], bindings[name]
                        )

        def capture(tool: AgentTool[Any]) -> AgentTool[Any]:
            return capture_receipt(
                tool,
                pinned[tool.name],
                lease,
                user_id,
                task.goal_revision if task else None,
                backend,
                child_id,
            )

        if child_id and "subagent" not in allowed:
            raise PermissionError("Subagent unavailable")
        jobs = job_tools(
            lease, attempt, user_id, backend, http, redis, approve, bindings, channel, child_id
        )
        if child_id:
            # No inherited parent HITL binding or unguarded recursive delegation.
            tools = [t for t in jobs if t.name != "cancel_tool_job"]
        else:
            tools.extend(jobs)
        if subagent and "subagent" in allowed:
            tools.append(guarded(subagent, check))
    groups, _ = build_deferred_groups(
        specs=specs,
        all_specs=specs,
        loader_kwargs={
            "workspace_id": ws,
            "org_id": org,
            "user_id": user_id,
            "encryption_backend": backend,
            "http_client": http,
            "metadata_discovery": OAuthMetadataDiscovery(http),
            "redis": redis,
            "signer": build_user_token_signer(),
        },
    )
    restricted = [
        restrict_group(g, permitted, check, consent, capture)
        for g in groups
        if permitted.intersection(g.tool_names)
    ]
    restricted.sort(key=lambda g: g.group_id)
    if disclosure_active(
        load_disclosure_settings(),
        server_count=len(restricted),
        total_tool_tokens=sum(approx_tokens_of(s.tools_cache) for s in specs),
        context_window=context_window,
    ):
        return prompt, tools, restricted
    for group in restricted:
        tools.extend(await group.loader())
    return prompt, tools, []
