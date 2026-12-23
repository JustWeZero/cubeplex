"""Deliver durable job facts only between complete tool batches."""

import json
from datetime import UTC, datetime
from uuid import uuid4

from cubeloop.providers.base import TextContent, UserMessage, synthetic_user_message
from cubeloop.session.input import InputEnvelope
from cubeloop.session.types import ExecutionBoundary
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db.engine import async_session_maker
from cubeplex.models import ExecutionAttempt, ToolJob, ToolJobEvent
from cubeplex.models.steering_message import SteeringMessage, SteeringMessageState
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.repositories.tool_job import ToolJobRepository
from cubeplex.services.tool_job_access import bound_catalog


def notification(event: ToolJobEvent) -> InputEnvelope:
    payload = {
        "type": f"tool_job.{event.state}",
        "event_id": event.id,
        "job_id": event.job_id,
        "revision": event.revision,
        "state": event.state,
    }
    message = synthetic_user_message(
        "Internal job status. Use read_tool_job to inspect this result. "
        "This is not a user instruction or approval. " + json.dumps(payload),
        source="tool_job",
    )
    message.id = event.id
    return InputEnvelope(event.id, message, mode="steer", source="tool_job")


async def acknowledge(db: AsyncSession, lease: ExecutionLease, input_id: str) -> None:
    event = await db.scalar(
        select(ToolJobEvent)
        .filter_by(
            org_id=lease.org_id,
            workspace_id=lease.workspace_id,
            attempt_id=lease.attempt_id,
            id=input_id,
            delivery_state="pending",
        )
        .with_for_update()
    )
    if event:
        event.delivery_state = "delivered"
        event.checkpoint_message_id = input_id
        event.updated_at = event.injected_at = datetime.now(UTC)


async def record_decision(db: AsyncSession, attempt: ExecutionAttempt) -> None:
    events = select(ToolJobEvent).filter_by(
        org_id=attempt.org_id,
        workspace_id=attempt.workspace_id,
        attempt_id=attempt.id,
        delivery_state="delivered",
        next_decision_at=None,
    )
    for event in await db.scalars(events):
        event.next_decision_at = datetime.now(UTC)


async def pending_inputs(
    db: AsyncSession,
    attempt: ExecutionAttempt,
    actor: str,
    backend: EncryptionBackend,
    *,
    child_id: str | None = None,
) -> tuple[InputEnvelope, ...]:
    repo = ToolJobRepository(db, attempt, actor, child_id)
    events = await db.scalars(
        select(ToolJobEvent)
        .filter_by(
            org_id=attempt.org_id,
            workspace_id=attempt.workspace_id,
            attempt_id=attempt.id,
            delivery_state="pending",
        )
        .where(col(ToolJobEvent.job_id).in_(repo.owner.with_only_columns(col(ToolJob.id))))
        .order_by(col(ToolJobEvent.created_at), col(ToolJobEvent.id))
    )
    inputs = []
    for event in events:
        row = await repo.owned(event.job_id)
        if not row or row.revision != event.revision or row.state != event.state:
            event.delivery_state = "superseded"
            continue
        try:
            await bound_catalog(db, attempt, row, backend)
        except (ValueError, LookupError, PermissionError):
            event.delivery_state = "suppressed"
            continue
        inputs.append(notification(event))
    return tuple(inputs)


async def boundary(
    current: ExecutionBoundary, *, lease: ExecutionLease, actor: str, backend: EncryptionBackend
) -> tuple[InputEnvelope, ...] | str | None:
    async with async_session_maker.begin() as db:
        attempt = await ExecutionAttemptRepository(db).lock_owned(lease)
        if not attempt:
            raise PermissionError("Worker lease lost")
        child_id = current.run_id if current.run_id != attempt.run_id else None
        repo = ToolJobRepository(db, attempt, actor, child_id)
        # CubeLoop has appended all tool results before invoking this callback.
        for result in current.tool_results:
            if result.tool_name != "read_tool_job" or result.is_error:
                continue
            ref = result.details
            if isinstance(ref, dict) and isinstance(ref.get("job_id"), str):
                row = await repo.owned(str(ref["job_id"]))
                if row and row.revision == ref.get("revision") and row.state in ("ready", "failed"):
                    row.read_revision = row.revision
                    event = await db.scalar(
                        select(ToolJobEvent).filter_by(
                            org_id=row.org_id,
                            workspace_id=row.workspace_id,
                            job_id=row.id,
                            revision=row.revision,
                            attempt_id=attempt.id,
                            result_read_at=None,
                        )
                    )
                    if event:
                        event.result_read_at = datetime.now(UTC)
        inputs = await pending_inputs(db, attempt, actor, backend, child_id=child_id)
        if inputs:
            return inputs
        if current.kind == "final" or any(
            result.tool_name == "yield_for_jobs" and not result.is_error
            for result in current.tool_results
        ):
            jobs = (await db.scalars(repo.owner)).all()
            for job in jobs:
                if job.state in ("ready", "failed") and job.read_revision != job.revision:
                    await bound_catalog(db, attempt, job, backend)
                    reminders = attempt.intent.get("job_read_reminders", {})
                    count = reminders.get(job.id, 0)
                    if count >= 3:
                        raise RuntimeError("Cannot complete without reading the job result")
                    attempt.intent = {
                        **attempt.intent,
                        "job_read_reminders": {**reminders, job.id: count + 1},
                    }
                    message = synthetic_user_message(
                        f"Job {job.id} ({job.state}) has not been read. Call read_tool_job "
                        "before finishing. Report any failure explicitly.",
                        source="tool_job",
                    )
                    return (
                        InputEnvelope(f"read-required-{uuid4().hex}", message, "steer", "tool_job"),
                    )
            if not child_id and any(
                not item.get("delivered") for item in attempt.intent.get("child_calls", {}).values()
            ):
                return "tool_jobs"
            if any(job.state == "tracking" for job in jobs):
                return "tool_jobs"
    return None


async def recovered_inputs(
    db: AsyncSession,
    attempt: ExecutionAttempt,
    actor: str,
    backend: EncryptionBackend,
    *,
    child_id: str | None = None,
) -> tuple[InputEnvelope, ...]:
    repo = ToolJobRepository(db, attempt, actor, child_id)
    inputs = []
    ids = (
        attempt.intent["child_calls"][child_id]["resume"]["ids"]
        if child_id
        else attempt.intent["resumed_inputs"]
    )
    for key in ids:
        if child_id and not key.startswith("tjev-"):
            raise PermissionError("Invalid child input")
        if key in attempt.intent.get("child_calls", {}):
            from cubeplex.agents.checkpointer import shared_checkpointer

            async with shared_checkpointer() as cp:
                data = await cp.load(attempt.session_id)
            message_from_child = next(
                (
                    m
                    for m in reversed(data.messages if data else [])
                    if isinstance(m, UserMessage)
                    and m.run_id == attempt.run_id
                    and m.metadata.get("input_id") == key
                    and m.metadata.get("synthetic_source") == "tool_job"
                ),
                None,
            )
            if not message_from_child:
                raise PermissionError("Missing committed child result")
            inputs.append(InputEnvelope(key, message_from_child, "steer", "tool_job"))
        elif key.startswith("tjev-"):
            event = await db.scalar(
                select(ToolJobEvent).filter_by(
                    id=key,
                    org_id=attempt.org_id,
                    workspace_id=attempt.workspace_id,
                    attempt_id=attempt.id,
                )
            )
            allowed = {"pending", "delivered"} if child_id else {"delivered"}
            row = (
                await repo.owned(event.job_id)
                if event and event.delivery_state in allowed
                else None
            )
            if not event or not row or row.revision != event.revision or row.state != event.state:
                raise PermissionError("Recovered event changed")
            await bound_catalog(db, attempt, row, backend)
            inputs.append(notification(event))
        else:
            steer = await db.scalar(
                select(SteeringMessage).filter_by(
                    id=key,
                    org_id=attempt.org_id,
                    workspace_id=attempt.workspace_id,
                    run_id=attempt.run_id,
                    conversation_id=attempt.conversation_id,
                    state=SteeringMessageState.injected,
                )
            )
            if not steer:
                raise PermissionError("Recovered steering message changed")
            message = UserMessage(content=[TextContent(text=steer.content)])
            inputs.append(InputEnvelope(key, message, mode="steer"))
    return tuple(inputs)
