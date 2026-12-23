"""Resolve published job operations against the actor's current MCP grants."""

import asyncio
import json
from dataclasses import dataclass
from typing import cast

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.agents.actions.capabilities.conversation_history import authorized_instance
from cubeplex.config import config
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
from cubeplex.services.agent_adapters.registry import fingerprint
from cubeplex.services.agent_capabilities import tool_identities
from cubeplex.services.tool_job_protocol import (
    Data,
    Idempotency,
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
    recovery: Idempotency | None = None

    def submit_args(self, job: StartToolJob, key: str) -> Data:
        if not self.recovery:
            return job.submit.args
        return {**job.submit.args, self.recovery.argument: key}


async def operation_identity(
    db: AsyncSession,
    spec: MCPRuntimeConnectorSpec,
    item: Data,
    identity: str,
    grant: tuple[str | None, ...],
) -> Data:
    revisions = []
    for credential_id in grant[2:4]:
        if credential_id:
            credential = await CredentialRepository(db, org_id=spec.org_id).get(credential_id)
            if not credential:
                raise PermissionError("Missing credential")
            revisions.append(credential.value_revision)
    return {
        "credential_revisions": revisions,
        "headers_digest": fingerprint(spec.headers),
        "connector_id": spec.connector_id,
        "name": item["name"],
        "identity": identity,
        "grant": list(grant),
        "transport": spec.transport,
    }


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
        by_name = dict(zip(_compute_namespaced_tool_names(spec, specs), cached, strict=True))
        if job.mode == "submit" and job.submit.tool in by_name:
            schema = by_name[job.submit.tool].get("input_schema") or {}
            if "x-cubeplex-idempotency" in schema:
                contract = Idempotency.model_validate(schema["x-cubeplex-idempotency"])
                lookup = next((n for n, t in by_name.items() if t["name"] == contract.lookup), None)
                if not lookup or lookup not in allowed or lookup not in published:
                    raise PermissionError("Lookup unavailable")
                if (
                    lookup == job.submit.tool
                    or contract.argument in job.submit.args
                    or contract.argument not in schema.get("properties", {})
                ):
                    raise ValueError("Invalid idempotency binding")
                catalog.recovery = contract.model_copy(update={"lookup": lookup})
                reads.add(lookup)
                names.add(lookup)
        for name, item in by_name.items():
            if name not in names:
                continue
            if current[name] != published[name]:
                raise PermissionError("Connector or tool changed")
            catalog.tools[name] = await operation_identity(
                db, spec, item, current[name], grants[name]
            )
            catalog.schemas[name] = item
            catalog.connectors[name] = spec
    if names != catalog.tools.keys():
        raise PermissionError("Missing connector or grant")
    for revision in {pinned, live.active_revision_id}:
        rules = (await roles.revision(profile, revision)).snapshot.get("risk_rules", {})
        for name in names:
            rule = rules.get(f"{attempt.agent_id}/{name}")
            if job.cancel and name == job.cancel.tool and rule in {"read", "draft"}:
                raise PermissionError("Cancellation requires write authority")
            if rule == "deny":
                raise PermissionError("Denied by tool policy")
            if name in reads and rule != "read":
                raise ValueError("Missing verified read permission for " + name)
    # The concrete key is checked before consent, and again by call_once.
    example = "tjob-00000000000000"
    if catalog.recovery:
        check = catalog.recovery
        schema = catalog.schemas[check.lookup].get("input_schema") or {}
        if check.lookup_argument not in schema.get("properties", {}):
            raise ValueError("Invalid idempotency lookup")
        validate_data({check.lookup_argument: example}, schema)
    preflight(job, catalog.schemas, submit_args=catalog.submit_args(job, example))
    return catalog


async def bound_catalog(
    db: AsyncSession,
    attempt: ExecutionAttempt,
    row: ToolJob,
    backend: EncryptionBackend,
    *,
    batch: dict[tuple[str, ...], Catalog] | None = None,
) -> tuple[StartToolJob, Catalog]:
    if row.run_id != attempt.run_id and (
        row.run_id not in attempt.intent.get("child_calls", {})
        or "subagent" not in await live_tools(db, attempt, row.actor_user_id)
    ):
        raise PermissionError("Child authority revoked")
    binding = json.loads(await backend.decrypt(row.binding_ciphertext))
    job = StartToolJob.model_validate(binding["descriptor"])
    # A single decision may depend on many jobs using the same published operations.
    # Share the live grant lookup only within that decision, never across transactions.
    key = (
        job.mode,
        job.submit.tool,
        job.observe.tool,
        job.result.tool if isinstance(job.result, Operation) else "",
        job.cancel.tool if job.cancel else "",
    )
    if batch is not None and key in batch:
        catalog = batch[key]
        preflight(job, catalog.schemas, submit_args=catalog.submit_args(job, row.id))
    else:
        catalog = await authorize(db, attempt, row.actor_user_id, job)
        if batch is not None:
            batch[key] = catalog
    if catalog.tools != binding["tools"] or row.goal_revision != catalog.goal_revision:
        raise PermissionError("Binding changed")
    return job, catalog


def callback_policy(connector: str) -> Data | None:
    for policy in config.get("tool_jobs.callbacks", []):
        if isinstance(policy, dict) and policy.get("connector_id") == connector:
            secret = policy.get("secret")
            if isinstance(secret, str) and len(secret) >= 32:
                return policy
    return None


def callback_connector(job: StartToolJob, catalog: Catalog) -> str | None:
    if job.mode == "attach":
        return None
    connector = catalog.connectors[job.submit.tool].connector_id
    if connector == catalog.connectors[job.observe.tool].connector_id and callback_policy(
        connector
    ):
        return connector
    return None


async def call_once(
    catalog: Catalog,
    name: str,
    args: Data,
    actor: str,
    backend: EncryptionBackend,
    http: httpx.AsyncClient,
    redis: Redis,
    *,
    callback_job: str | None = None,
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
    if callback_job:
        headers = {**headers, "X-Cubeplex-Job-Id": callback_job}
    async with asyncio.timeout(min(30, spec.timeout)):
        async with client.open_mcp_http_client(
            url,
            headers=headers,
            timeout=spec.timeout,
            transport=cast(client.MCPTransport, spec.transport),
        ) as remote:
            response = await remote.call_tool(catalog.tools[name]["name"], args)
            return client.serialize_mcp_call_tool_response(response)
