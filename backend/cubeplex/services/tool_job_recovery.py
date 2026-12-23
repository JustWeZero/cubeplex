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
from cubeloop.session.types import HostWait, ResumeExecutionRequest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.models import ExecutionAttempt, ToolJob, ToolJobEvent
from cubeplex.models.steering_message import SteeringMessage, SteeringMessageState
from cubeplex.repositories.steering_message import SteeringMessageRepository
from cubeplex.repositories.tool_job import ToolJobRepository, job_changed
from cubeplex.services.agent_adapters.registry import fingerprint
from cubeplex.services.tool_job_protocol import JobRequest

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
    encrypted = attempt.intent.get("pending_job_batch")
    if encrypted and not attempt.intent.get(_KIND):
        from cubeplex.workers.context import _saved_call

        run, message_id, batch = json.loads(await backend.decrypt(encrypted.encode("ascii")))
        turn = next((m for m in reversed(messages) if isinstance(m, AssistantMessage)), None)
        if not turn or turn.id != message_id or run != turn.run_id or run != attempt.run_id:
            raise PermissionError("Approval batch changed")
        calls = [part for part in turn.content if isinstance(part, ToolCall)]
        completed = {
            m.tool_call_id
            for m in messages[messages.index(turn) + 1 :]
            if isinstance(m, ToolResultMessage)
        }
        for call, raw in zip(calls, batch, strict=True):
            original = ToolCall.model_validate(raw)
            if _saved_call(original) != call:
                raise PermissionError("Approval call changed")
            if call.id not in completed:
                call.arguments = original.arguments
        return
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
        binding = json.loads(await backend.decrypt(job.binding_ciphertext))
        descriptor = binding.get("request", binding["descriptor"])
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
            await job_changed(db, row, attempt)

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
                    call.id, JobRequest.model_validate(call.arguments), repair=True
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


async def recover_boundary(
    db: AsyncSession, attempt: ExecutionAttempt, actor: str
) -> tuple[HostWait, datetime] | None:
    """The attempt lock fences all checkpoint writes until recovery commits."""
    jobs = ToolJobRepository(db, attempt, actor).family
    if not attempt.lease_until or not await db.scalar(jobs.limit(1)):
        return None
    thread, run = attempt.session_id, attempt.run_id
    async with shared_checkpointer() as cp:
        wait = await cp.load_host_wait(thread, run)
        if wait and attempt.resume_pending:
            # The parent wait is still intact if we died after a child
            # completed but before committing its answer as a parent input.
            for key, call in attempt.intent.get("child_calls", {}).items():
                if not call.get("delivered") and not await cp.load_host_wait(key, key):
                    attempt.intent = {**attempt.intent, "resume_children": True}
                    break
    # A wait is written with updated_at in the same transaction. Stop charging
    # there, even if the dispatcher was offline until after the old deadline.
    head = (
        await db.execute(
            text("""
        SELECT t.updated_at, m.seq, m.run_id
        FROM cubepi_threads t JOIN cubepi_runs r USING (thread_id)
        JOIN cubepi_messages m USING (thread_id)
        WHERE thread_id=:thread AND r.run_id=:run AND r.completed_at IS NULL
          AND t.pending_request IS NULL
        ORDER BY m.seq DESC LIMIT 1
    """),
            {"thread": thread, "run": run},
        )
    ).first()
    if not head or head.run_id != run:
        return None
    if wait and (wait.kind != "tool_jobs" or wait.boundary_seq != head.seq):
        return None
    if not attempt.resume_pending:
        if (
            not wait
            or wait.wait_version <= (attempt.wait_version or 0)
            or wait.boundary_seq <= (attempt.boundary_seq or 0)
        ):
            return None
        return wait, head.updated_at
    if (
        attempt.wait_kind != "tool_jobs"
        or not attempt.wait_version
        or not attempt.checkpoint_token
        or not attempt.boundary_seq
    ):
        return None
    expected = HostWait(
        "tool_jobs", attempt.wait_version, attempt.checkpoint_token, attempt.boundary_seq
    )
    if wait and wait != expected:
        return None

    # Before the first new decision, only the atomic resume batch may
    # follow the saved boundary. Anything else needs manual reconciliation.
    ids: list[str] = []
    if not wait:
        tail = await db.execute(
            text("""
            SELECT seq, role, run_id, metadata->>'input_id' AS input_id
            FROM cubepi_messages WHERE thread_id=:thread AND seq >= :seq ORDER BY seq
        """),
            {"thread": thread, "seq": attempt.boundary_seq},
        )
        for index, row in enumerate(tail):
            if row.run_id != run or row.seq != attempt.boundary_seq + index:
                return None
            if index:
                if row.role != "user" or not row.input_id:
                    return None
                ids.append(row.input_id)
        if not ids or len(set(ids)) != len(ids):
            return None
        events = (
            await db.scalars(
                select(ToolJobEvent)
                .filter_by(
                    org_id=attempt.org_id, workspace_id=attempt.workspace_id, attempt_id=attempt.id
                )
                .where(col(ToolJobEvent.id).in_(ids))
                .with_for_update()
            )
        ).all()
        steering = (
            await db.scalars(
                select(SteeringMessage)
                .filter_by(
                    org_id=attempt.org_id,
                    workspace_id=attempt.workspace_id,
                    run_id=run,
                    conversation_id=attempt.conversation_id,
                )
                .where(col(SteeringMessage.id).in_(ids))
                .with_for_update()
            )
        ).all()
        children = set(ids).intersection(attempt.intent.get("child_calls", {}))
        if len(events) + len(steering) + len(children) != len(ids):
            return None
        if any(e.delivery_state not in {"pending", "delivered"} for e in events):
            return None
        if any(
            m.state != SteeringMessageState.injected
            and m.delivery_owner != f"{attempt.id}:{attempt.lease_epoch}"
            for m in steering
        ):
            return None
        for event in events:
            event.delivery_state = "delivered"
            event.checkpoint_message_id = event.id
            event.updated_at = datetime.now(UTC)
            event.injected_at = event.injected_at or event.updated_at
        attempt.intent = {**attempt.intent, "resumed_inputs": ids}

    repo = SteeringMessageRepository(db, org_id=attempt.org_id, workspace_id=attempt.workspace_id)
    owner = f"{attempt.id}:{attempt.lease_epoch}"
    for claim in await repo.list_owned_claims(run_id=run, owner=owner):
        if claim.id in ids:
            await repo.mark_owned_injected(row_id=claim.id, owner=owner)
        elif claim.state == SteeringMessageState.cancel_requested:
            await repo.mark_owned_cancelled(row_id=claim.id, owner=owner)
        else:
            await repo.return_claim_to_queue(row_id=claim.id, owner=owner)
    return expected, attempt.lease_until
