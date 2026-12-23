"""Native Worker host tools. Only the short submission runs inside this lease."""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from cubeloop.agent.types import AgentTool, AgentToolResult
from cubeloop.providers.base import TextContent
from pydantic import BaseModel, RootModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.config import config
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db.engine import async_session_maker
from cubeplex.models import ExecutionAttempt, ToolJob
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.repositories.tool_job import ToolJobRepository
from cubeplex.services.agent_adapters.registry import fingerprint
from cubeplex.services.tool_job_access import Catalog, authorize, call_once
from cubeplex.services.tool_job_protocol import (
    Data,
    InlineResult,
    StartToolJob,
    Strict,
    mcp_data,
    pointer,
    resolve_args,
    validate_data,
)


class ReadToolJob(Strict):
    job_id: str


def response(data: Data) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=json.dumps(data))], is_error="error" in data)


def snapshot(row: ToolJob) -> AgentToolResult:
    return response(
        {
            "job_id": row.id,
            "state": row.state,
            "accepted": row.state in {"tracking", "ready"},
            "result_pending": row.state == "tracking",
        }
    )


def job_tools(
    lease: ExecutionLease,
    attempt: ExecutionAttempt,
    actor: str,
    backend: EncryptionBackend,
    http: httpx.AsyncClient,
    redis: Redis,
    approve: Callable[[str, BaseModel, str], Awaitable[None]],
    grants: dict[str, tuple[str | None, ...]],
) -> list[AgentTool[Any]]:
    async def access(db: AsyncSession, job: StartToolJob) -> Catalog:
        current = await ExecutionAttemptRepository(db).lock_owned(lease)
        if not current or current.id != attempt.id:
            raise PermissionError("Worker lease lost")
        catalog = await authorize(db, current, actor, job)
        for name, tool in catalog.tools.items():
            if tuple(tool["grant"]) != grants.get(name):
                raise PermissionError("Grant changed")
        return catalog

    async def start(tool_call_id: str, args: StartToolJob, **kwargs: Any) -> AgentToolResult:
        if config.get("tool_jobs.enabled") is not True:
            return response({"error": "submissions_disabled"})
        if not tool_call_id or len(tool_call_id) > 256:
            return response({"error": "invalid_call_id"})
        descriptor = args.model_dump(mode="json", by_alias=True)
        digest = fingerprint(descriptor)
        submit = args.submit
        try:
            async with async_session_maker.begin() as db:
                catalog = await access(db, args)
                repo = ToolJobRepository(db, attempt, actor)
                row = await repo.by_call(tool_call_id)
                binding = {"descriptor": descriptor, "tools": catalog.tools}
                if row:
                    if row.descriptor_hash != digest:
                        return response({"error": "call_conflict"})
                    if (
                        row.goal_revision != catalog.goal_revision
                        or json.loads(await backend.decrypt(row.binding_ciphertext)) != binding
                    ):
                        raise PermissionError("Binding changed")
                    if row.state != "prepared":
                        return snapshot(row)
                else:
                    row = ToolJob(
                        org_id=attempt.org_id,
                        workspace_id=attempt.workspace_id,
                        actor_user_id=actor,
                        agent_id=attempt.agent_id,
                        conversation_id=attempt.conversation_id,
                        session_id=attempt.session_id,
                        admission_id=attempt.admission_id,
                        attempt_id=attempt.id,
                        run_id=attempt.run_id,
                        task_id=attempt.task_id,
                        goal_revision=catalog.goal_revision,
                        tool_call_id=tool_call_id,
                        descriptor_hash=digest,
                        binding_ciphertext=await backend.encrypt(json.dumps(binding).encode()),
                        deadline_at=datetime.now(UTC) + timedelta(days=7),
                    )
                    db.add(row)
            await approve(submit.tool, RootModel[Data](submit.args), tool_call_id)
            async with async_session_maker.begin() as db:
                latest = await access(db, args)
                row = await ToolJobRepository(db, attempt, actor).by_call(tool_call_id)
                if (
                    not row
                    or row.goal_revision != latest.goal_revision
                    or latest.tools != catalog.tools
                ):
                    raise PermissionError("Binding changed")
                if row.state != "prepared":
                    return snapshot(row)
                if config.get("tool_jobs.enabled") is not True:
                    return response({"error": "submissions_disabled"})
                row.state = "submitting"
                row.updated_at = datetime.now(UTC)
        except PermissionError:
            return response({"error": "permission_denied"})
        except ValueError as exc:
            return response({"error": "contract_incomplete", "reason": str(exc)})

        receipt = None
        try:
            raw = await call_once(latest, submit.tool, submit.args, actor, backend, http, redis)
            data = mcp_data(raw)
            receipt = await backend.encrypt(json.dumps(data).encode())
            validate_data(data, latest.schemas[submit.tool].get("output_schema"))
            remote_id = pointer(data, submit.remote_id)
            if type(remote_id) not in (str, int) or not str(remote_id).strip():
                raise ValueError("Invalid remote ID")
            query = resolve_args(args.observe.args, data)
            validate_data(query, latest.schemas[args.observe.tool].get("input_schema"))
            state = "tracking"
        except Exception:
            # Once dispatch starts a lost reply can never authorize a second write.
            state = "needs_review"
        async with async_session_maker.begin() as db:
            row = await ToolJobRepository(db, attempt, actor).by_call(tool_call_id)
            if not row:
                raise PermissionError("Missing submission")
            if row.state == "submitting":
                row.receipt_ciphertext = receipt
                row.state = state
                row.updated_at = datetime.now(UTC)
                row.revision += 1
                if state == "tracking":
                    row.next_check_at = row.updated_at + timedelta(seconds=2)
            return snapshot(row)

    async def read(tool_call_id: str, args: ReadToolJob, **kwargs: Any) -> AgentToolResult:
        async with async_session_maker() as db:
            row = await ToolJobRepository(db, attempt, actor).owned(args.job_id)
            if row:
                binding = json.loads(await backend.decrypt(row.binding_ciphertext))
                catalog = await access(db, StartToolJob.model_validate(binding["descriptor"]))
                if catalog.tools == binding["tools"] and row.goal_revision == catalog.goal_revision:
                    info: Data = {"job_id": row.id, "revision": row.revision, "state": row.state}
                    if row.state == "needs_review":
                        return response(
                            {**info, "reason": "Unrecognized response. Check provider records."}
                        )
                    if row.state in ("expired", "cancelled"):
                        return response({**info, "reason": row.state})
                    if row.observation_ciphertext:
                        data = json.loads(await backend.decrypt(row.observation_ciphertext))
                        job = StartToolJob.model_validate(binding["descriptor"])
                        if row.state == "failed":
                            reason = data.get("reason") or pointer(data, job.observe.state)
                            return response({**info, "reason": reason})
                        if row.state == "ready" and isinstance(job.result, InlineResult):
                            result = response({**info, "result": pointer(data, job.result.pointer)})
                            result.details = {"job_id": row.id, "revision": row.revision}
                            return result
                    return snapshot(row)
        raise PermissionError("Job unavailable")

    return [
        AgentTool(
            name="start_tool_job",
            description=(
                "Submit once when an MCP tool returns a job ticket. Use published tool names. "
                "remote_id and state are JSON Pointers. Bind the read-only observe tool's "
                'ticket argument as {"from":"submit","pointer":"/path/to/id"}. '
                "Declare disjoint status groups and an inline observe result or result tool. "
                "An accepted job is pending. Continue independent work and do not poll."
            ),
            parameters=StartToolJob,
            execute=start,
            execution_mode="sequential",
        ),
        AgentTool(
            name="read_tool_job",
            description="Read a local snapshot or inline result before concluding.",
            parameters=ReadToolJob,
            execute=read,
        ),
    ]
