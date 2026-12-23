"""Resolve published job operations against the actor's current MCP grants."""

import asyncio
import json
from dataclasses import dataclass
from typing import cast

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.agents.actions.capabilities.conversation_history import authorized_instance
from cubeplex.credentials.dependencies import build_credential_service
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db.engine import async_session_maker
from cubeplex.mcp import client
from cubeplex.mcp.cubeloop_runtime import _resolve_auth_from_spec
from cubeplex.mcp.dependencies import build_user_token_signer, effective_connector_service
from cubeplex.mcp.disclosure import _compute_namespaced_tool_names
from cubeplex.mcp.effective import MCPRuntimeConnectorSpec
from cubeplex.mcp.oauth.metadata import OAuthMetadataDiscovery
from cubeplex.mcp.oauth.token_manager import OAuthTokenManager
from cubeplex.mcp.outbound import validate_mcp_outbound_url
from cubeplex.models import AgentTask, ExecutionAttempt, ToolJob
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.repositories.mcp import MCPCredentialGrantRepository
from cubeplex.services.agent_capabilities import tool_identities
from cubeplex.services.tool_job_protocol import (
    Data,
    Operation,
    StartToolJob,
    preflight,
    validate_data,
)
from cubeplex.workers.role_tools import grant_bindings, live_tools


@dataclass
class Catalog:
    tools: dict[str, Data]
    schemas: dict[str, Data]
    connectors: dict[str, MCPRuntimeConnectorSpec]
    goal_revision: int | None


async def authorize(
    db: AsyncSession, attempt: ExecutionAttempt, actor: str, job: StartToolJob
) -> Catalog:
    await authorized_instance(db, attempt, actor)
    org, ws = attempt.org_id, attempt.workspace_id
    roles = RoleRepository(db, org_id=org, workspace_id=ws)
    worker = await roles.revision(attempt.definition_id, attempt.intent["revision_id"])
    published = worker.snapshot.get("mcp_identities", {})
    allowed = set(worker.snapshot["tools"]) & await live_tools(db, attempt, actor)
    names = {op.tool for op in job.operations()}
    if not names <= allowed or not names <= published.keys():
        raise PermissionError("Unpublished tool or revoked access")
    profile = attempt.intent.get("superagent_id")
    pinned = attempt.intent.get("profile_revision_id")
    live = await roles.for_use(profile, actor, attempt.conversation_id) if profile else None
    if not profile or not live or not live.active_revision_id or not pinned:
        raise PermissionError("Missing published risk policy")
    reads = {job.observe.tool}
    if isinstance(job.result, Operation):
        reads.add(job.result.tool)
    for revision in {pinned, live.active_revision_id}:
        rules = (await roles.revision(profile, revision)).snapshot.get("risk_rules", {})
        for name in names:
            rule = rules.get(f"{attempt.agent_id}/{name}")
            if rule == "deny":
                raise PermissionError("Denied by tool policy")
            if name in reads and rule != "read":
                raise ValueError("Missing verified read permission for " + name)
    task = await db.get(AgentTask, attempt.task_id) if attempt.task_id else None
    if attempt.task_id and (
        not task or task.cancelled or task.attempt_id != attempt.id or task.actor_user_id != actor
    ):
        raise PermissionError("Goal no longer active")
    specs = await effective_connector_service(db, org).list_runtime_specs(ws, actor)
    current = tool_identities(specs)
    grants = grant_bindings(specs)
    catalog = Catalog({}, {}, {}, task.goal_revision if task else None)
    for spec in specs:
        cached = [item for item in spec.tools_cache if item.get("name")]
        for name, item in zip(_compute_namespaced_tool_names(spec, specs), cached, strict=True):
            if name not in names:
                continue
            if current[name] != published[name]:
                raise PermissionError("Connector or tool changed")
            catalog.tools[name] = {
                "connector_id": spec.connector_id,
                "name": item["name"],
                "identity": current[name],
                "grant": list(grants[name]),
                "transport": spec.transport,
            }
            catalog.schemas[name] = item
            catalog.connectors[name] = spec
    if names != catalog.tools.keys():
        raise PermissionError("Missing connector or grant")
    preflight(job, catalog.schemas)
    return catalog


async def bound_catalog(
    db: AsyncSession, attempt: ExecutionAttempt, row: ToolJob, backend: EncryptionBackend
) -> tuple[StartToolJob, Catalog]:
    binding = json.loads(await backend.decrypt(row.binding_ciphertext))
    job = StartToolJob.model_validate(binding["descriptor"])
    catalog = await authorize(db, attempt, row.actor_user_id, job)
    if catalog.tools != binding["tools"] or row.goal_revision != catalog.goal_revision:
        raise PermissionError("Binding changed")
    return job, catalog


async def call_once(
    catalog: Catalog,
    name: str,
    args: Data,
    actor: str,
    backend: EncryptionBackend,
    http: httpx.AsyncClient,
    redis: Redis,
) -> Data:
    """Use the original tool name and fresh credentials. Never retry a write on 401."""
    spec = catalog.connectors[name]
    validate_data(args, catalog.schemas[name].get("input_schema"))
    await validate_mcp_outbound_url(spec.server_url)
    async with async_session_maker() as db:
        auth = await _resolve_auth_from_spec(
            spec=spec,
            org_id=spec.org_id,
            workspace_id=spec.workspace_id,
            user_id=actor,
            signer=build_user_token_signer(),
            cred_service=build_credential_service(
                db, backend, org_id=spec.org_id, actor_user_id=actor
            ),
            token_manager=OAuthTokenManager(
                http_client=http,
                redis=redis,
                encryption_backend=backend,
                credential_repo=CredentialRepository(db, org_id=spec.org_id),
                metadata=OAuthMetadataDiscovery(http),
            ),
            grant_repo=MCPCredentialGrantRepository(db, org_id=spec.org_id),
        )
    if not auth:
        raise PermissionError("Missing connector credential")
    headers, url = auth
    async with asyncio.timeout(min(30, spec.timeout)):
        async with client.open_mcp_http_client(
            url,
            headers=headers,
            timeout=spec.timeout,
            transport=cast(client.MCPTransport, spec.transport),
        ) as remote:
            response = await remote.call_tool(catalog.tools[name]["name"], args)
            return client.serialize_mcp_call_tool_response(response)
