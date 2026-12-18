"""Resumable, actor-scoped execution views for a multi-agent conversation."""

import asyncio
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, or_, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select
from sqlmodel.sql.expression import SelectOfScalar

from cubeplex import db
from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import request_context, require_member
from cubeplex.models import ApiKey, Conversation, User
from cubeplex.models.agent_task import AgentTask
from cubeplex.models.conversation_event import ConversationEvent
from cubeplex.models.conversation_execution import ConversationExecutionAdmission
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.repositories import ConversationRepository
from cubeplex.repositories.agent_access import attempt_permits
from cubeplex.services.history_window import load_history_window
from cubeplex.streams import worker_fragments
from cubeplex.utils.time import utc_isoformat


@dataclass(frozen=True)
class ConversationView:
    conversation_id: str
    ctx: RequestContext
    task_id: str | None = None
    instance_id: str | None = None
    api_key_id: str | None = None

    async def authorize(self, session: AsyncSession) -> Conversation:
        user = await session.get(User, self.ctx.user.id)
        if user is None or not user.is_active:
            raise HTTPException(403)
        if self.api_key_id:
            key = await session.get(ApiKey, self.api_key_id)
            if key is None or key.user_id != user.id or key.expired:
                raise HTTPException(403)
        current = await request_context(self.ctx.workspace_id, user, session)
        await require_member(current, session)
        if current.org_id != self.ctx.org_id or current.role != self.ctx.role:
            raise HTTPException(403)
        repo = ConversationRepository(
            session,
            org_id=current.org_id,
            workspace_id=current.workspace_id,
            user_id=user.id,
            execution=True,
        )
        conv = await repo.get_by_id(self.conversation_id)
        if not conv or not conv.multi_agent:
            raise HTTPException(404)
        return conv

    def _scope(self, model: type[ExecutionAttempt] | type[ConversationEvent]) -> list[Any]:
        conditions = [
            col(model.org_id) == self.ctx.org_id,
            col(model.workspace_id) == self.ctx.workspace_id,
            col(model.conversation_id) == self.conversation_id,
        ]
        if self.task_id is not None:
            conditions.append(col(model.task_id) == self.task_id)
        if self.instance_id is not None:
            conditions.append(col(model.instance_id) == self.instance_id)
        permitted = attempt_permits(self.ctx.org_id, self.ctx.workspace_id, self.ctx.user.id)
        if model is ExecutionAttempt:
            conditions.append(permitted)
        else:
            conditions.append(
                or_(
                    # Conversation-level events have no role-bound instance.
                    col(ConversationEvent.instance_id).is_(None),
                    select(ExecutionAttempt.id)
                    .where(ExecutionAttempt.id == ConversationEvent.attempt_id, permitted)
                    .exists(),
                )
            )
        return conditions

    def attempts(self) -> SelectOfScalar[ExecutionAttempt]:
        return (
            select(ExecutionAttempt)
            .join(ConversationExecutionAdmission)
            .where(
                *self._scope(ExecutionAttempt),
                ConversationExecutionAdmission.actor_user_id == self.ctx.user.id,
            )
        )

    async def authorize_run(self, session: AsyncSession, run_id: str) -> None:
        if not await session.scalar(self.attempts().where(ExecutionAttempt.run_id == run_id)):
            raise HTTPException(404, "Run not found")

    async def snapshot(
        self,
        history_limit: int = 300,
        *,
        graph: bool = False,
        trial_details: bool = False,
        root_task_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        async with db.async_session_maker() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            conversation = await self.authorize(session)
            attempts = (
                await session.scalars(
                    self.attempts().order_by(
                        col(ExecutionAttempt.created_at), col(ExecutionAttempt.id)
                    )
                )
            ).all()
            from cubeplex.services.orchestration.inbox import links
            from cubeplex.services.orchestration.tasks import task_views

            tasks = await task_views(session, attempts)
            children = {t["task_id"] for t in tasks if t["parent_task_id"]}

            if run_id is not None:
                run_task = next((a.task_id for a in attempts if a.run_id == run_id), None)
                root_task_id = next(
                    (t["root_task_id"] for t in tasks if t["task_id"] == run_task), None
                )
                if root_task_id is None:
                    raise HTTPException(404, "Run not found")
            if root_task_id is not None:
                tasks = [task for task in tasks if task["root_task_id"] == root_task_id]
            visible = {task["task_id"] for task in tasks}
            for task in tasks:
                project_links(task, visible)
            relations = await links(session, tasks)
            roots = [
                {
                    "conversation_id": row.conversation_id,
                    "session_id": row.session_id,
                    "attempt_id": row.id,
                    "task_id": row.task_id,
                    "run_id": row.run_id,
                    "instance_id": row.instance_id,
                    "agent_id": row.agent_id,
                    "status": row.status,
                    "created_at": utc_isoformat(row.created_at),
                }
                for row in attempts
                if root_task_id is None or row.task_id in visible
            ]
            if graph:
                return {
                    "cursor": str(conversation.event_cursor),
                    "tasks": tasks,
                    "attempts": roots,
                    "links": relations,
                    "instances": [
                        {"instance_id": key, "agent_id": agent}
                        for key, agent in {
                            row["instance_id"]: row["agent_id"] for row in roots
                        }.items()
                    ],
                }
            current = {t["attempt_id"]: t for t in tasks}
            autonomous_ids = {a.id for a in attempts if a.autonomous}
            roots = [
                {**root, "status": current[root["attempt_id"]]["status"]}
                if root["attempt_id"] in autonomous_ids
                else root
                for root in roots
                if root["attempt_id"] not in autonomous_ids or root["attempt_id"] in current
            ]
            trial: dict[str, Any] = {}
            if trial_details:
                from cubeplex.streams.task_history import add_candidates

                # Resolve worker names from the revisions admitted in this conversation,
                # including private organization bindings that have no catalog entry.
                revisions: dict[str, str] = {}
                by_attempt = {a.id: a for a in attempts}
                for row in attempts:
                    if row.is_supervisor:
                        revisions.update(row.intent.get("worker_revisions", {}))
                workers: list[dict[str, Any]] = []
                await add_candidates(session, self.ctx, workers, revisions)
                trial["workers"] = workers
                ends = {
                    admission.id: admission.run_terminal_at or admission.run_finished_at
                    for admission in await session.scalars(
                        select(ConversationExecutionAdmission).where(
                            col(ConversationExecutionAdmission.id).in_(
                                [a.admission_id for a in attempts]
                            )
                        )
                    )
                }
                now = datetime.now(UTC)
                for task in tasks:
                    attempt = by_attempt[task["attempt_id"]]
                    end = ends.get(attempt.admission_id)
                    if task["status"] not in ("completed", "failed", "cancelled"):
                        end = now
                    if end:
                        elapsed = (end - attempt.created_at).total_seconds()
                        task["elapsed_ms"] = max(0, round(elapsed * 1000))
            history = await load_history_window(
                session,
                self.conversation_id,
                limit=history_limit,
                visible_run_ids=[row.run_id for row in attempts],
            )
            # The worker may not have checkpointed the accepted turn yet. Check the
            # full thread so pagination never brings an older turn back into the tail.
            # Delegated assignments belong in the task list, never as user-authored turns.
            uncommitted = [
                row
                for row in attempts
                if row.status in {"queued", "running"}
                and row.task_id not in children
                and not row.intent.get("inbox_for")
                and not row.intent.get("receipt")
            ]
            if uncommitted:
                recorded = set(
                    await session.scalars(
                        text(
                            "SELECT DISTINCT run_id FROM cubepi_messages "
                            "WHERE thread_id = ANY(CAST(:threads AS text[])) "
                            "AND run_id = ANY(CAST(:runs AS text[]))"
                        ),
                        {
                            "threads": [row.session_id for row in uncommitted],
                            "runs": [row.run_id for row in uncommitted],
                        },
                    )
                )
                for row in uncommitted:
                    if row.run_id not in recorded and isinstance(row.intent.get("content"), str):
                        history.messages.append(
                            {
                                "id": f"pending-{row.run_id}",
                                "run_id": row.run_id,
                                "role": "user",
                                "timestamp": row.created_at.timestamp(),
                                "content": [{"type": "text", "text": row.intent["content"]}],
                            }
                        )
            approvals = await session.scalars(
                select(ConversationEvent)
                .where(
                    *self._scope(ConversationEvent),
                    ConversationEvent.actor_user_id == self.ctx.user.id,
                    col(ConversationEvent.event_type).in_(
                        ("approval_requested", "approval_resolved")
                    ),
                )
                .order_by(col(ConversationEvent.durable_seq))
            )
            pending: dict[tuple[str | None, str], dict[str, Any]] = {}
            for event in approvals:
                key = event.attempt_id, event.data["approval_id"]
                if event.event_type == "approval_resolved":
                    pending.pop(key, None)
                else:
                    pending[key] = {**event.data, **_identity(event)}
            return {
                **trial,
                "messages": history.messages,
                "oldest_seq": history.oldest_seq,
                "has_more": history.has_more,
                "execution_generation": conversation.execution_generation,
                "cursor": str(conversation.event_cursor),
                "roots": roots,
                "tasks": tasks,
                "links": relations,
                "active_runs": [
                    root
                    for root in roots
                    if root["status"] in {"queued", "running", "reconciling", "waiting"}
                ],
                "pending_approvals": list(pending.values()),
            }

    async def validate(self, session: AsyncSession, cursor: int) -> int:
        conv = await self.authorize(session)
        if cursor > conv.event_cursor:
            raise HTTPException(409, "snapshot_required")
        if cursor < conv.event_cursor:
            oldest = await session.scalar(
                select(func.min(ConversationEvent.durable_seq)).where(
                    ConversationEvent.conversation_id == self.conversation_id
                )
            )
            changed = await session.scalar(
                select(ConversationEvent.id)
                .where(
                    ConversationEvent.conversation_id == self.conversation_id,
                    ConversationEvent.event_type == "visibility_changed",
                    ConversationEvent.durable_seq > cursor,
                )
                .limit(1)
            )
            if changed or oldest is None or oldest > cursor + 1:
                raise HTTPException(409, "snapshot_required")
        return conv.event_cursor

    async def stream(self, cursor: int) -> AsyncGenerator[str]:
        from cubeplex.streams.task_history import live_fields

        offsets: dict[str, int] = {}
        while True:
            attempts: list[ExecutionAttempt] = []
            # Never keep a connection open while waiting for a slow consumer.
            async with db.async_session_maker() as session:
                try:
                    watermark = await self.validate(session, cursor)
                except HTTPException as error:
                    frame = _reset_frame(error)
                    event = None
                else:
                    event = (
                        await session.scalar(
                            select(ConversationEvent)
                            .where(
                                *self._scope(ConversationEvent),
                                ConversationEvent.actor_user_id == self.ctx.user.id,
                                ConversationEvent.durable_seq > cursor,
                                ConversationEvent.durable_seq <= watermark,
                            )
                            .order_by(col(ConversationEvent.durable_seq))
                            .limit(1)
                        )
                        if watermark > cursor
                        else None
                    )
                    frame = ""
                    root_id = None
                    if event and event.task_id:
                        # Resolve after admission. Delegation can reparent a new task
                        # in the same transaction that emitted its first event.
                        root_id = await session.scalar(
                            select(AgentTask.root_task_id).where(
                                AgentTask.id == event.task_id,
                                col(AgentTask.root_task_id).in_(
                                    self.attempts().with_only_columns(col(ExecutionAttempt.task_id))
                                ),
                            )
                        )
                    data = await live_fields(session, self, event) if event else {}
                    # Flush cached text before the durable terminal event. While caught up,
                    # only poll attempts still running and visible to this subscriber.
                    if event is None:
                        attempts = list(
                            await session.scalars(
                                self.attempts().where(ExecutionAttempt.status == "running")
                            )
                        )
                    elif (
                        event.attempt_id
                        and event.event_type.startswith("run_")
                        and event.event_type not in {"run_running", "run_queued"}
                    ):
                        attempt = await session.scalar(
                            self.attempts().where(ExecutionAttempt.id == event.attempt_id)
                        )
                        if attempt:
                            attempts = [attempt]
            if frame:
                yield frame
                return
            emitted = False
            for row in attempts:
                offset = offsets.get(row.id, 0)
                chunks = await worker_fragments.read(row.id, offset)
                for index, chunk in enumerate(chunks, offset + 1):
                    # A slow consumer may have paused across a policy change mid-batch.
                    async with db.async_session_maker() as session:
                        try:
                            await self.validate(session, cursor)
                        except HTTPException as error:
                            frame = _reset_frame(error)
                    if frame:
                        yield frame
                        return
                    emitted = True
                    offsets[row.id] = index
                    fragment = {
                        "conversation_id": self.conversation_id,
                        "session_id": row.session_id,
                        "run_id": row.run_id,
                        "attempt_id": row.id,
                        "type": "text_delta",
                        "data": {"fragment_no": index, "text": chunk},
                    }
                    yield f"data: {json.dumps(fragment, ensure_ascii=False)}\n\n"
            if emitted and event is not None:
                # Re-read the terminal event under current authorization after flushing text.
                continue
            if event is None:
                cursor = watermark
                yield ": heartbeat\n\n"
                await asyncio.sleep(1)
                continue
            cursor = event.durable_seq
            payload = {
                **_identity(event),
                "sequence": str(cursor),
                "event_id": event.id,
                "schema_version": 1,
                "occurred_at": utc_isoformat(event.created_at),
                "root_task_id": root_id,
                "type": event.event_type,
                "data": data,
            }
            yield f"id: {cursor}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _reset_frame(error: HTTPException) -> str:
    reason = "snapshot_required" if error.status_code == 409 else "access_revoked"
    return f"data: {json.dumps({'type': reason})}\n\n"


def _identity(event: ConversationEvent) -> dict[str, str | None]:
    return {
        "conversation_id": event.conversation_id,
        "session_id": event.session_id,
        "run_id": event.run_id,
        "attempt_id": event.attempt_id,
        "task_id": event.task_id,
        "instance_id": event.instance_id,
    }


def project_links(task: dict[str, Any], visible: set[str]) -> None:
    for field in ("start_after", "submit_after"):
        task[field] = [key for key in task[field] if key in visible]
    for field in ("parent_task_id", "follows", "root_task_id"):
        if task[field] not in visible:
            task[field] = None
