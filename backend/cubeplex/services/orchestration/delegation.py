"""Commit a child admission before the parent loses its right to hand off."""

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import col, func, select

from cubeplex.llm.snapshot import LLMSnapshot
from cubeplex.models import AgentTask, ExecutionAttempt
from cubeplex.services.conversation_execution import (
    MessageRoute,
    UserMessageIntent,
    WorkerQueueFullError,
)
from cubeplex.services.orchestration.tasks import TaskScope


class FileVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: str = Field(max_length=20)
    version: int = Field(ge=1)


class Assignment(BaseModel):
    attachment: FileVersion | None = None
    model_config = ConfigDict(extra="forbid")
    inputs: dict[str, Any] | None = None
    start_after: list[str] = Field(default_factory=list, max_length=32)
    submit_after: list[str] = Field(default_factory=list, max_length=32)
    agent_id: str = Field(min_length=1, max_length=20)
    content: str = Field(min_length=1, max_length=32000)


class Delegate(Assignment):
    client_message_id: str = Field(min_length=1, max_length=128)


async def handoff(
    scope: TaskScope,
    task_id: str,
    body: Delegate,
    snapshot: LLMSnapshot,
    *,
    channel: Literal["delegate", "external", "a2a"] = "delegate",
) -> dict[str, Any]:
    session = scope.db
    ctx = scope.ctx
    parent, source = await scope.load(task_id)
    if (
        "external_operation" in source.intent
        or source.intent.get("a2a")
        or source.intent.get("inbox_for")
        or parent.depth >= 3
        or parent.cancelled
        or source.status not in {"queued", "running", "waiting"}
    ):
        raise HTTPException(409)
    if body.agent_id == "supervisor":
        raise HTTPException(404)
    try:
        admitted = await scope.execution.admit_user_message(
            conversation_id=parent.conversation_id,
            actor_user_id=ctx.user.id,
            namespace="web",
            source_id=f"{channel}:{task_id}:{body.client_message_id}",
            intent=UserMessageIntent(content=body.content),
            snapshot=snapshot,
            in_flight=source.requires_flow,
            external=channel == "external",
            trial_id=source.intent.get("trial_id"),
            profile_revision_id=source.intent.get("profile_revision_id"),
            worker_revisions=source.intent.get("worker_revisions"),
            connection_revisions=source.intent.get("connection_revisions"),
            route=MessageRoute(agent_id=body.agent_id, inputs=body.inputs, instance_policy="new"),
            now=datetime.now(UTC),
        )
    except WorkerQueueFullError as exc:
        raise HTTPException(429) from exc
    except LookupError as exc:
        raise HTTPException(404) from exc
    except ValueError as exc:
        raise HTTPException(409) from exc
    attempt = admitted.attempt
    assert attempt and attempt.task_id
    remote = channel == "external" or attempt.intent.get("role_kind") == "external"
    if remote and body.attachment and channel != "external":
        raise HTTPException(409, "Use the external attachment endpoint")
    if remote and channel == "a2a":
        raise HTTPException(404)
    if not admitted.created and (
        ("external_operation" in attempt.intent) != remote
        or bool(attempt.intent.get("a2a")) != (channel == "a2a")
    ):
        raise HTTPException(409)
    task, _ = await scope.load(attempt.task_id)
    if admitted.created:
        if source.intent.get("autonomous"):
            # Count stable children across all levels, revisions and attempts of this root.
            used = await session.scalar(
                select(func.count())
                .select_from(AgentTask)
                .join(ExecutionAttempt, col(AgentTask.attempt_id) == ExecutionAttempt.id)
                .where(
                    AgentTask.org_id == parent.org_id,
                    AgentTask.workspace_id == parent.workspace_id,
                    AgentTask.root_task_id == parent.root_task_id,
                    col(AgentTask.parent_task_id).is_not(None),
                    ExecutionAttempt.agent_id == body.agent_id,
                )
            )
            if used and used >= 8:
                raise HTTPException(409, "At most eight delegations per worker and goal")
        task.parent_task_id = parent.id
        task.root_task_id = parent.root_task_id
        task.depth = parent.depth + 1
        if body.attachment and not remote:
            from cubeplex.services.orchestration.files import authorized_version

            ref = body.attachment
            await authorized_version(scope, ref.file_id, ref.version, task)
            attempt.intent = {**attempt.intent, "managed_inputs": [ref.model_dump()]}
        if channel == "a2a":
            attempt.intent = {**attempt.intent, "a2a": True}
        attempt.queue = attempt.dispatch_queue("external" if remote else "agent")
        from cubeplex.services.orchestration.dependencies import changed, ready

        for keys, gates in (
            (body.start_after, task.start_after),
            (body.submit_after, task.submit_after),
        ):
            for key in keys:
                dep, _ = await scope.load(key)
                if dep.root_task_id != parent.root_task_id or dep.id == task.id:
                    raise HTTPException(409)
                gates[key] = dep.goal_revision
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(task, "start_after")
        flag_modified(task, "submit_after")
        if not await ready(session, task, task.start_after):
            attempt.status = "blocked"
        await changed(session, task, attempt)
    elif (
        (
            not remote
            and attempt.intent.get("managed_inputs", [])
            != ([body.attachment.model_dump()] if body.attachment else [])
        )
        or task.parent_task_id != parent.id
        or set(body.start_after) != set(task.start_after)
        or set(body.submit_after) != set(task.submit_after)
    ):
        raise HTTPException(409)
    return await scope.project(task, attempt)
