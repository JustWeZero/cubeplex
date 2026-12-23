"""Repair a missing start receipt only at a provable, complete tool boundary."""

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from cubeloop.agent.types import AgentTool
from cubeloop.providers.base import (
    AssistantMessage,
    Message,
    ToolCall,
    ToolResultMessage,
    synthetic_user_message,
)
from cubeloop.session.input import InputEnvelope
from cubeloop.session.types import ResumeExecutionRequest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.models import ExecutionAttempt, ToolJob
from cubeplex.repositories.tool_job import ToolJobRepository
from cubeplex.services.agent_adapters.registry import fingerprint
from cubeplex.services.tool_job_protocol import StartToolJob

if TYPE_CHECKING:
    from cubeplex.workers.step import LeasedCheckpointer

_KIND = "submission_repair"


def missing_calls(messages: list[Message], run_id: str) -> list[ToolCall]:
    results: dict[str, str] = {}
    for message in reversed(messages):
        if message.run_id != run_id:
            return []
        if isinstance(message, ToolResultMessage):
            if message.tool_call_id in results:
                return []
            results[message.tool_call_id] = message.tool_name
            continue
        if not isinstance(message, AssistantMessage):
            return []
        calls = [c for c in message.content if isinstance(c, ToolCall)]
        names = {c.id: c.name for c in calls}
        if len(names) != len(calls) or any(names.get(k) != v for k, v in results.items()):
            return []
        missing = [c for c in calls if c.id not in results]
        return missing if all(c.name == "start_tool_job" for c in missing) else []
    return []


async def restore_pending_bindings(
    db: AsyncSession, attempt: ExecutionAttempt, messages: list[Message], backend: EncryptionBackend
) -> None:
    """Only the unfinished batch needs arguments for approval or receipt repair."""
    for call in missing_calls(messages, attempt.run_id):
        job = await db.scalar(
            select(ToolJob).filter_by(
                org_id=attempt.org_id,
                workspace_id=attempt.workspace_id,
                attempt_id=attempt.id,
                run_id=attempt.run_id,
                session_id=attempt.session_id,
                tool_call_id=call.id,
            )
        )
        if not job or call.arguments != {"descriptor_hash": job.descriptor_hash}:
            raise PermissionError("Submission changed")
        descriptor = json.loads(await backend.decrypt(job.binding_ciphertext))["descriptor"]
        if fingerprint(descriptor) != job.descriptor_hash:
            raise PermissionError("Submission changed")
        call.arguments = descriptor


async def plan_repair(db: AsyncSession, attempt: ExecutionAttempt, actor: str) -> bool:
    """Called under the expired attempt lock. No remote tool calls here."""
    jobs = {
        j.tool_call_id: j
        for j in await db.scalars(ToolJobRepository(db, attempt, actor).owner.with_for_update())
    }
    if not jobs:
        return False
    for row in jobs.values():
        if row.state == "submitting":
            row.state = "needs_review"
            row.updated_at = datetime.now(UTC)
            row.revision += 1

    thread, run = attempt.session_id, attempt.run_id
    async with shared_checkpointer() as cp:
        if await cp.load_pending_request(thread):
            return False
        wait = await cp.load_host_wait(thread, run)
        if wait:
            return wait.kind == _KIND and bool(attempt.intent.get(_KIND))
        data = await cp.load(thread)
    if not data or not data.messages:
        return False
    tail = data.messages[-1]
    if (
        isinstance(tail, ToolResultMessage)
        and tail.run_id == run
        and tail.metadata.get(_KIND)
        and tail.metadata[_KIND] == attempt.intent.get(_KIND)
    ):
        return True
    missing = missing_calls(data.messages, run)
    if not missing:
        return False
    ids = []
    for call in missing:
        job = jobs.get(call.id)
        if not job or job.deadline_at <= datetime.now(UTC):
            return False
        if call.arguments != {"descriptor_hash": job.descriptor_hash}:
            return False
        ids.append(call.id)
    attempt.intent = {**attempt.intent, _KIND: ids}
    return True


async def repair_receipts(
    cp: "LeasedCheckpointer", attempt: ExecutionAttempt, tools: list[AgentTool[Any]]
) -> ResumeExecutionRequest:
    """Recheck authority via the original host tool; never execute sibling calls."""
    thread, run = attempt.session_id, attempt.run_id
    ids = attempt.intent[_KIND]
    wait = await cp.load_host_wait(thread, run)
    if not wait:
        data = await cp.load(thread)
        if not data or not data.messages:
            raise PermissionError("Missing submission checkpoint")
        tail = data.messages[-1]
        if not (
            isinstance(tail, ToolResultMessage)
            and tail.run_id == run
            and tail.metadata.get(_KIND) == ids
        ):
            missing = missing_calls(data.messages, run)
            start = next((tool for tool in tools if tool.name == "start_tool_job"), None)
            if not start or [c.id for c in missing] != ids:
                raise PermissionError("Submission boundary changed")
            results: list[Message] = []
            for call in missing:
                reply = await start.execute(
                    call.id, StartToolJob.model_validate(call.arguments), repair=True
                )
                if reply.is_error:
                    raise PermissionError("Submission no longer authorized")
                results.append(
                    ToolResultMessage(
                        tool_name=call.name,
                        tool_call_id=call.id,
                        content=reply.content,
                        run_id=run,
                        id=f"receipt-{run}-{call.id}",
                        metadata={_KIND: ids},
                    )
                )
            await cp.append(thread, results)
        wait = await cp.save_host_wait(thread, run, _KIND, {})
    if wait.kind != _KIND:
        raise PermissionError("Different wait in progress")
    event = InputEnvelope(
        input_id=f"repair-{run}-{wait.wait_version}",
        message=synthetic_user_message(
            "Submission interrupted. Check the restored receipts. Never retry an unknown write.",
            source="tool_job",
        ),
        mode="steer",
        source="tool_job",
    )
    return ResumeExecutionRequest(
        run,
        f"{attempt.id}:{attempt.lease_epoch}",
        wait.wait_version,
        wait.checkpoint_token,
        (event,),
    )
