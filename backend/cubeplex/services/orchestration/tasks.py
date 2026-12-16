"""Task ownership and transitions share the admission conversation lock."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.auth.context import RequestContext
from cubeplex.models import (
    AgentTask,
    Conversation,
    ConversationExecutionAdmission,
    ExecutionAttempt,
)
from cubeplex.services.conversation_execution import ConversationExecutionService
from cubeplex.streams.conversation_view import ConversationView


def describe(task: AgentTask, attempt: ExecutionAttempt) -> dict[str, Any]:
    return {
        "task_id": task.id,
        "root_task_id": task.root_task_id,
        "parent_task_id": task.parent_task_id,
        "follows": task.follows,
        "goal_revision": task.goal_revision,
        "attempt_id": attempt.id,
        "run_id": attempt.run_id,
        "instance_id": attempt.instance_id,
        "session_id": attempt.session_id,
        "agent_id": attempt.agent_id,
        "status": "cancelled" if task.cancelled else attempt.status,
        "goal": attempt.intent["content"],
        "result_ref": task.result_ref if attempt.status == "completed" else None,
        "result": (
            task.result
            if attempt.status == "completed" and len((task.result or "").encode()) <= 4096
            else None
        ),
        "start_after": list(task.start_after),
        "submit_after": list(task.submit_after),
    }


async def task_views(
    db: AsyncSession, attempts: Sequence[ExecutionAttempt]
) -> list[dict[str, Any]]:
    if not attempts:
        return []
    tasks = {
        task.attempt_id: task
        for task in await db.scalars(
            select(AgentTask).where(col(AgentTask.attempt_id).in_([a.id for a in attempts]))
        )
    }
    return [describe(tasks[a.id], a) for a in attempts if a.id in tasks]


class TaskScope:
    def __init__(self, db: AsyncSession, ctx: RequestContext):
        self.db = db
        self.ctx = ctx
        self.execution = ConversationExecutionService(
            db, org_id=ctx.org_id, workspace_id=ctx.workspace_id
        )

    async def load(self, task_id: str) -> tuple[AgentTask, ExecutionAttempt]:
        query = select(AgentTask).where(
            AgentTask.id == task_id,
            AgentTask.actor_user_id == self.ctx.user.id,
            AgentTask.org_id == self.ctx.org_id,
            AgentTask.workspace_id == self.ctx.workspace_id,
        )
        cid = await self.db.scalar(query.with_only_columns(col(AgentTask.conversation_id)))
        if not cid:
            raise HTTPException(404)
        view = ConversationView(cid, self.ctx)
        conv = await self.db.get(Conversation, cid, with_for_update=True, populate_existing=True)
        await view.authorize(self.db)
        task = await self.db.scalar(query.execution_options(populate_existing=True))
        if not task or not conv or conv.execution_closed_at:
            raise HTTPException(404)
        attempt = await self.db.scalar(
            view.attempts()
            .where(
                ExecutionAttempt.id == task.attempt_id,
                ConversationExecutionAdmission.execution_generation == conv.execution_generation,
                col(ConversationExecutionAdmission.revoked_at).is_(None),
            )
            .execution_options(populate_existing=True)
        )
        if not attempt:
            raise HTTPException(404)
        return task, attempt

    async def cancel(self, task: AgentTask, attempt: ExecutionAttempt) -> None:
        if task.cancelled:
            return
        if attempt.status not in {"completed", "failed", "cancelled"}:
            await self.execution.stop_run(
                conversation_id=task.conversation_id,
                run_id=attempt.run_id,
                actor_user_id=self.ctx.user.id,
                now=datetime.now(UTC),
            )
            task.cancelled = True
        children = await self.db.scalars(
            select(AgentTask.id).where(
                AgentTask.parent_task_id == task.id,
                AgentTask.conversation_id == task.conversation_id,
            )
        )
        for child in children:
            await self.cancel(*await self.load(child))

    async def retry(
        self, task: AgentTask, old: ExecutionAttempt, expected: str
    ) -> ExecutionAttempt:
        from datetime import timedelta
        from uuid import uuid4

        from cubeplex.config import multi_agent_enabled
        from cubeplex.models import ExecutionDispatch
        from cubeplex.services.orchestration.dependencies import changed

        if expected != old.id:
            if old.intent.get("retry_of") == expected:
                return old
            raise HTTPException(409)
        if not multi_agent_enabled(task.workspace_id) or old.status != "failed" or task.cancelled:
            raise HTTPException(409)
        retries = int(old.intent.get("retries", 0))
        if retries >= 3:
            raise HTTPException(409)
        previous = await self.db.get(ConversationExecutionAdmission, old.admission_id)
        if not previous or previous.run_stop_requested_at:
            raise HTTPException(409)
        run_id = str(uuid4())
        admission = ConversationExecutionAdmission(
            org_id=task.org_id,
            workspace_id=task.workspace_id,
            conversation_id=task.conversation_id,
            actor_user_id=task.actor_user_id,
            source_kind="task_retry",
            source_id=old.id,
            run_id=run_id,
            execution_generation=previous.execution_generation,
            resolved_execution=previous.resolved_execution,
        )
        self.db.add(admission)
        await self.db.flush()
        now = datetime.now(UTC)
        attempt = ExecutionAttempt(
            org_id=task.org_id,
            workspace_id=task.workspace_id,
            conversation_id=task.conversation_id,
            admission_id=admission.id,
            run_id=run_id,
            agent_id=old.agent_id,
            agent_version=old.agent_version,
            task_id=task.id,
            session_id=old.session_id,
            instance_id=old.instance_id,
            queue=old.queue,
            intent={**old.intent, "retry_of": old.id, "retries": retries + 1},
            deadline=now + timedelta(minutes=15),
        )
        self.db.add(attempt)
        task.attempt_id = attempt.id
        task.result_ref = None
        task.result = None
        await self.db.flush()
        self.db.add(
            ExecutionDispatch(
                org_id=task.org_id,
                workspace_id=task.workspace_id,
                attempt_id=attempt.id,
                expected_generation=admission.execution_generation,
                available_at=now,
            )
        )
        await changed(self.db, task, attempt)
        return attempt
