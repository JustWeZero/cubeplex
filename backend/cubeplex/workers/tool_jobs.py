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


def snapshot(row: ToolJob, *, original: bool = False) -> AgentToolResult:
    # Only accepted jobs reach the monitor. Its later observations have their own events.
    state = "tracking" if original and row.monitor_epoch and row.receipt_ciphertext else row.state
    if state in {"submitting", "needs_review"}:
        return response(
            {
                "job_id": row.id,
                "state": state,
                "accepted": None,
                "result_pending": False,
                "action": "Verify the original request with the provider before submitting again.",
            }
        )
    return response(
        {
            "job_id": row.id,
            "state": state,
            "accepted": state in {"tracking", "ready"},
            "result_pending": state == "tracking",
        }
    )


def validate_receipt(args: StartToolJob, catalog: Catalog, data: Data) -> None:
    submit = args.submit
    validate_data(data, catalog.schemas[submit.tool].get("output_schema"))
    remote_id = pointer(data, submit.remote_id)
    if type(remote_id) not in (str, int) or not str(remote_id).strip():
        raise ValueError("Invalid remote ID")
    query = resolve_args(args.observe.args, data)
    validate_data(query, catalog.schemas[args.observe.tool].get("input_schema"))


def record(row: ToolJob, receipt: bytes | None, state: str) -> None:
    row.receipt_ciphertext = receipt
    row.state = state
    row.revision += 1
    row.updated_at = datetime.now(UTC)
    if state == "tracking":
        row.next_check_at = row.updated_at + timedelta(seconds=2)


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

    async def reconcile(job: ToolJob, args: StartToolJob, catalog: Catalog) -> AgentToolResult:
        check = catalog.recovery
        if not check or job.receipt_ciphertext:
            return snapshot(job)
        try:
            raw = await call_once(
                catalog, check.lookup, {check.lookup_argument: job.id}, actor, backend, http, redis
            )
            data = mcp_data(raw, catalog.schemas[check.lookup].get("output_schema"))
            if pointer(data, check.echo) != job.id:
                return snapshot(job)
            validate_receipt(args, catalog, data)
            receipt = await backend.encrypt(json.dumps(data).encode())
        except Exception:
            return snapshot(job)
        async with async_session_maker.begin() as db:
            latest = await access(db, args)
            row = await ToolJobRepository(db, attempt, actor).by_call(job.tool_call_id)
            if (
                not row
                or latest.tools != catalog.tools
                or row.goal_revision != latest.goal_revision
            ):
                raise PermissionError("Binding changed")
            if row.state == "needs_review" and row.revision == job.revision:
                record(row, receipt, "tracking")
            return snapshot(row)

    async def start(tool_call_id: str, args: StartToolJob, **kwargs: Any) -> AgentToolResult:
        if config.get("tool_jobs.enabled") is not True:
            return response({"error": "submissions_disabled"})
        if not tool_call_id or len(tool_call_id) > 256:
            return response({"error": "invalid_call_id"})
        descriptor = args.model_dump(mode="json", by_alias=True)
        digest = fingerprint(descriptor)
        submit = args.submit
        repair = kwargs.get("repair") is True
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
                    if row.state != "prepared" and not (
                        repair and row.state == "needs_review" and not row.receipt_ciphertext
                    ):
                        return snapshot(row, original=repair)
                elif repair:
                    raise PermissionError("Missing original submission")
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
                values = catalog.submit_args(args, row.id)
                validate_data(values, catalog.schemas[submit.tool].get("input_schema"))
            if row.state == "needs_review":
                return await reconcile(row, args, catalog)
            await approve(submit.tool, RootModel[Data](values), tool_call_id)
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
            raw = await call_once(latest, submit.tool, values, actor, backend, http, redis)
            data = mcp_data(raw)
            receipt = await backend.encrypt(json.dumps(data).encode())
            validate_receipt(args, latest, data)
            state = "tracking"
        except Exception:
            # Once dispatch starts a lost reply can never authorize a second write.
            state = "needs_review"
        async with async_session_maker.begin() as db:
            current = await access(db, args)
            row = await ToolJobRepository(db, attempt, actor).by_call(tool_call_id)
            if (
                not row
                or row.goal_revision != current.goal_revision
                or current.tools != latest.tools
            ):
                raise PermissionError("Binding changed")
            if row.state == "submitting":
                record(row, receipt, state)
        if row.state == "needs_review":
            return await reconcile(row, args, current)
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

    async def yield_jobs(tool_call_id: str, args: Strict, **kwargs: Any) -> AgentToolResult:
        async with async_session_maker() as db:
            active = await db.scalar(
                ToolJobRepository(db, attempt, actor).owner.filter_by(state="tracking").limit(1)
            )
            return response({"result_pending": active is not None})

    return [
        AgentTool(
            name="yield_for_jobs",
            description="Yield after this batch if jobs are pending and no independent work remains.",
            parameters=Strict,
            execute=yield_jobs,
        ),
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
