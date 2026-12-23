"""Task ownership and transitions share the admission conversation lock."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.auth.context import RequestContext
from cubeplex.config import worker_timeout_seconds
from cubeplex.models import (
    AgentTask,
    ConversationExecutionAdmission,
    ExecutionAttempt,
    ExecutionDispatch,
)
from cubeplex.models.agent_role import AgentDefinition
from cubeplex.models.conversation_event import ConversationEvent
from cubeplex.services.conversation_execution import ConversationExecutionService
from cubeplex.services.orchestration import limits
from cubeplex.streams.conversation_view import ConversationView, project_links


def describe(task: AgentTask, attempt: ExecutionAttempt) -> dict[str, Any]:
    step = attempt.intent.get("supervisor_step", {})
    delivery = attempt.intent.get("delivery", {})
    business = attempt.status
    if task.cancelled:
        business = "cancelled"
    elif attempt.autonomous and attempt.awaiting_result and attempt.status == "completed":
        business = "executing"
    return {
        "business_status": delivery.get("business_status", business),
        "unmet_requirements": delivery.get("unmet_requirements", []),
        "final_result_ref": task.result_ref if delivery else None,
        "reason": step.get("reason"),
        "pause_reason": attempt.intent.get("pause_reason"),
        "required": step.get("required"),
        "step_id": step.get("step_id"),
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
        "external": "external_operation" in attempt.intent,
        "protocol": attempt.intent.get("agent_revisions", {})
        .get(attempt.agent_id, {})
        .get("protocol"),
        "status": "cancelled"
        if task.cancelled
        else (
            "running"
            if attempt.awaiting_result and attempt.status == "completed"
            else attempt.status
        ),
        "wait_kind": attempt.wait_kind if business == "waiting" else None,
        "jobs": [],
        "active_job_count": 0,
        "ready_job_count": 0,
        "queue_wait": None,
        "autonomous": attempt.autonomous,
        "inbox_summary": bool(attempt.intent.get("inbox_for")),
        "goal": "" if attempt.intent.get("inbox_for") else attempt.intent["content"],
        "result_ref": task.result_ref if attempt.status == "completed" else None,
        "result": (
            task.result
            if attempt.status == "completed" and len((task.result or "").encode()) <= 4096
            else None
        ),
        "start_after": list(task.start_after),
        "submit_after": list(task.submit_after),
    }


async def explain_queue(db: AsyncSession, items: list[dict[str, Any]]) -> None:
    queued = {item["attempt_id"]: item for item in items if item["status"] == "queued"}
    if not queued:
        return
    # The durable outbox remains readable even when the broker is down.
    stages = {"pending": "dispatcher", "sending": "broker", "sent": "worker"}
    deliveries = await db.execute(
        select(ExecutionDispatch.attempt_id, ExecutionDispatch.status).where(
            col(ExecutionDispatch.attempt_id).in_(list(queued)),
            col(ExecutionDispatch.status).in_(list(stages)),
        )
    )
    for attempt_id, status in deliveries:
        queued[attempt_id]["queue_wait"] = stages[status]


def pending_actions(
    item: dict[str, Any], root: ExecutionAttempt, branches: Sequence[ExecutionAttempt]
) -> None:
    if not root.awaiting_result or item["status"] == "cancelled":
        return
    awaited = root.intent["awaited_task_ids"]
    children = [a for a in branches if a.task_id in awaited]
    actions = [
        {
            "task_id": a.task_id,
            "kind": "reconcile"
            if a.status == "reconciling"
            else "limit"
            if a.intent.get("pause_reason")
            else "approval",
        }
        for a in children
        if a.status in {"waiting", "reconciling"} and a.wait_kind != "tool_jobs"
    ]
    item["pending_actions"] = actions
    if (
        children
        and not actions
        and root.status == "completed"
        and any(a.status == "waiting" and a.wait_kind == "tool_jobs" for a in children)
        and not any(a.status in {"queued", "running"} for a in children)
    ):
        item.update(status="waiting", wait_kind="tool_jobs", business_status="waiting")
    if (
        not actions
        or root.status != "completed"
        or any(a.status in {"queued", "running"} for a in children)
    ):
        return
    if any(a.status == "waiting" and a.wait_kind != "tool_jobs" for a in children):
        item.update(business_status="waiting_confirmation", status="waiting")
    else:
        item.update(business_status="reconciling", status="reconciling")


async def job_summary(db: AsyncSession, attempt: ExecutionAttempt, actor: str) -> dict[str, Any]:
    from cubeplex.config import config
    from cubeplex.credentials.encryption import FernetBackend
    from cubeplex.credentials.keys import parse_vault_keys
    from cubeplex.models import ToolJob
    from cubeplex.repositories.tool_job import ToolJobRepository
    from cubeplex.services.tool_job_access import Catalog, bound_catalog
    from cubeplex.utils.time import utc_isoformat

    jobs: list[dict[str, Any]] = []
    if attempt.intent.get("has_tool_jobs"):
        backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
        batch: dict[tuple[str, ...], Catalog] = {}
        rows = ToolJobRepository(db, attempt, actor).owner.order_by(
            col(ToolJob.created_at), col(ToolJob.id)
        )
        for row in await db.scalars(rows):
            if not row.revision:
                continue
            try:
                await bound_catalog(db, attempt, row, backend, batch=batch)
            except (ValueError, LookupError, PermissionError):
                continue
            jobs.append(
                {
                    "job_id": row.id,
                    "state": row.state,
                    "revision": row.revision,
                    "accepted_at": utc_isoformat(row.accepted_at) if row.accepted_at else None,
                    "remote_cancel": row.remote_cancel,
                }
            )
    return {
        "wait_kind": attempt.wait_kind if attempt.status == "waiting" else None,
        "jobs": jobs,
        "active_job_count": sum(j["state"] == "tracking" for j in jobs),
        "ready_job_count": sum(j["state"] == "ready" for j in jobs),
    }


async def add_tool_calls(
    db: AsyncSession, attempt: ExecutionAttempt, items: list[dict[str, Any]]
) -> None:
    agents = {i["attempt_id"]: i for i in items if i["protocol"] == "agent"}
    if not agents:
        return
    updates = await db.execute(
        select(ConversationEvent.attempt_id, ConversationEvent.data)
        .where(
            ConversationEvent.org_id == attempt.org_id,
            ConversationEvent.workspace_id == attempt.workspace_id,
            ConversationEvent.conversation_id == attempt.conversation_id,
            col(ConversationEvent.attempt_id).in_(list(agents)),
            ConversationEvent.event_type == "tool_activity",
        )
        .order_by(col(ConversationEvent.durable_seq))
    )
    for attempt_id, update in updates:
        item = agents[attempt_id]
        calls = item.setdefault("tool_calls", [])
        if item["status"] != "running" and update["status"] in {"started", "running"}:
            update = {**update, "status": "unknown"}
        index = update["position"] - 1
        calls[index : index + 1] = [update]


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
    items = [describe(tasks[a.id], a) for a in attempts if a.id in tasks]
    now = datetime.now(UTC)
    by_id = {a.id: a for a in attempts}
    budgets: dict[str, float] = {}
    for item in items:
        attempt = by_id[item["attempt_id"]]
        if not tasks[attempt.id].cancelled:
            item.update(await job_summary(db, attempt, tasks[attempt.id].actor_user_id))
        if attempt.intent.get("autonomous"):
            pending_actions(item, attempt, [a for a in attempts if a.id in tasks])
            root = item["root_task_id"]
            if root not in budgets:
                budgets[root] = await limits.remaining(db, attempt, now)
            item.update(limits.project(attempt, now, budgets[root]))
    await add_tool_calls(db, attempts[0], items)
    await explain_queue(db, items)
    return items


class TaskScope:
    def __init__(self, db: AsyncSession, ctx: RequestContext):
        self.db = db
        self.ctx = ctx
        self.execution = ConversationExecutionService(
            db, org_id=ctx.org_id, workspace_id=ctx.workspace_id
        )

    async def workers(self, attempt: ExecutionAttempt) -> list[AgentDefinition]:
        from cubeplex.config import config
        from cubeplex.credentials.encryption import FernetBackend
        from cubeplex.credentials.keys import parse_vault_keys
        from cubeplex.services.agent_profiles import Profiles

        service = Profiles(
            self.db,
            FernetBackend(parse_vault_keys(config.get("auth.vault_key"))),
            self.ctx.org_id,
            self.ctx.user.id,
            self.ctx.workspace_id,
        )
        return await service.task_workers(attempt)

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
        # Take authority locks before the conversation, as in worker lease renewal.
        try:
            conv = await self.execution.lock_authorized_conversation(cid, self.ctx.user.id)
        except LookupError as exc:
            raise HTTPException(404) from exc
        await view.authorize(self.db)
        task = await self.db.scalar(query.execution_options(populate_existing=True))
        if not task or conv.execution_closed_at:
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

    async def project(self, task: AgentTask, attempt: ExecutionAttempt) -> dict[str, Any]:
        item = describe(task, attempt)
        if not task.cancelled:
            item.update(await job_summary(self.db, attempt, self.ctx.user.id))
        if attempt.intent.get("autonomous"):
            now = datetime.now(UTC)
            item.update(limits.project(attempt, now, await limits.remaining(self.db, attempt, now)))
        await add_tool_calls(self.db, attempt, [item])
        await explain_queue(self.db, [item])
        view = ConversationView(task.conversation_id, self.ctx)
        if attempt.awaiting_result:
            branches = await self.db.scalars(
                view.attempts()
                .join(AgentTask, col(ExecutionAttempt.id) == AgentTask.attempt_id)
                .where(AgentTask.root_task_id == task.id)
            )
            pending_actions(item, attempt, branches.all())
        ids = await self.db.scalars(
            view.attempts()
            .join(AgentTask, col(ExecutionAttempt.id) == AgentTask.attempt_id)
            .with_only_columns(col(AgentTask.id))
        )
        project_links(item, set(ids))
        return item

    async def cancel(self, task: AgentTask, attempt: ExecutionAttempt) -> None:
        cancelled: list[AgentTask] = []
        await self._cancel(task, attempt, cancelled)
        await self._invalidate_cancelled(cancelled)

    async def cancel_children(self, task: AgentTask) -> None:
        cancelled: list[AgentTask] = []
        await self._cancel_children(task, cancelled)
        await self._invalidate_cancelled(cancelled)

    async def _invalidate_cancelled(self, cancelled: list[AgentTask]) -> None:
        from cubeplex.services.orchestration.dependencies import invalidate_waiters

        # Cancel the whole branch before failing waiters outside it, regardless of sibling order.
        for source in cancelled:
            await invalidate_waiters(self.db, source)
        if cancelled:
            await self.execution.stop_ineligible_readers(
                cancelled[0].conversation_id, datetime.now(UTC)
            )

    async def _cancel(
        self, task: AgentTask, attempt: ExecutionAttempt, cancelled: list[AgentTask]
    ) -> None:
        if task.cancelled:
            return
        if attempt.awaiting_result or attempt.status not in {"completed", "failed", "cancelled"}:
            await self.execution.stop_run(
                conversation_id=task.conversation_id,
                run_id=attempt.run_id,
                actor_user_id=self.ctx.user.id,
                now=datetime.now(UTC),
            )
            task.cancelled = True
            if attempt.autonomous:
                from cubeplex.services.orchestration.dependencies import finish_root

                await finish_root(self.db, attempt)
            cancelled.append(task)
            if attempt.status == "completed":
                from cubeplex.services.orchestration.dependencies import changed

                await changed(self.db, task, attempt, status="cancelled")
        elif attempt.status == "completed":
            # Preserve delivered evidence while fencing deferred inbox deliveries.
            attempt.intent = {**attempt.intent, "inbox_closed": True}
        await self._cancel_children(task, cancelled)

    async def _cancel_children(self, task: AgentTask, cancelled: list[AgentTask]) -> None:
        # Stopping a descendant needs ownership, never permission to read its role.
        children = await self.db.execute(
            select(AgentTask, ExecutionAttempt)
            .join(ExecutionAttempt, col(ExecutionAttempt.id) == AgentTask.attempt_id)
            .where(
                AgentTask.org_id == self.ctx.org_id,
                AgentTask.workspace_id == self.ctx.workspace_id,
                AgentTask.actor_user_id == self.ctx.user.id,
                ExecutionAttempt.org_id == self.ctx.org_id,
                ExecutionAttempt.workspace_id == self.ctx.workspace_id,
                ExecutionAttempt.conversation_id == task.conversation_id,
                AgentTask.root_task_id == task.root_task_id,
                (col(AgentTask.parent_task_id) == task.id) | (col(AgentTask.follows) == task.id),
                AgentTask.conversation_id == task.conversation_id,
            )
        )
        for child, run in children:
            await self._cancel(child, run, cancelled)

    async def restart(
        self,
        task: AgentTask,
        old: ExecutionAttempt,
        expected: str,
        revision: int,
        content: str | None = None,
    ) -> ExecutionAttempt:
        if old.intent.get("role_kind") not in ("native", "supervisor"):
            raise HTTPException(409, "Start a new task with a published role")
        if "external_operation" in old.intent or old.intent.get("a2a"):
            raise HTTPException(409, "Adapter tasks require a new explicit delegation")
        if expected != old.id:
            if (
                content is None
                and old.intent.get("retry_of") == expected
                and revision == task.goal_revision
            ) or (
                content is not None
                and old.intent.get("revision_of") == expected
                and revision + 1 == task.goal_revision
                and old.intent["content"] == content
            ):
                return old
            raise HTTPException(409)
        if task.cancelled or revision != task.goal_revision:
            raise HTTPException(409)
        if content is None and old.status != "failed":
            raise HTTPException(409)
        if content is not None and (
            not content.strip()
            or old.status not in {"queued", "waiting", "running", "preparing", "blocked", "failed"}
        ):
            raise HTTPException(409)
        if (
            old.intent.get("autonomous")
            and await limits.remaining(self.db, old, datetime.now(UTC)) <= 0
        ):
            raise HTTPException(409, "Execution budget exhausted")
        retries = int(old.intent.get("retries", 0))
        if retries >= 3 and content is None:
            raise HTTPException(409)
        previous = await self.db.get(ConversationExecutionAdmission, old.admission_id)
        if not previous or previous.run_stop_requested_at:
            raise HTTPException(409)
        intent = old.intent.copy()
        intent.pop("retry_of", None)
        intent.pop("revision_of", None)
        if content is not None:
            from cubeplex.services.orchestration.dependencies import invalidate_waiters

            await invalidate_waiters(self.db, task)
            if old.status != "failed":
                await self.execution.stop_run(
                    conversation_id=task.conversation_id,
                    run_id=old.run_id,
                    actor_user_id=task.actor_user_id,
                    now=datetime.now(UTC),
                )
            task.goal_revision += 1
            await self.execution.stop_ineligible_readers(task.conversation_id, datetime.now(UTC))
            intent.update(content=content, revision_of=old.id, retries=0)
            for name in ("start_after", "submit_after"):
                refreshed = {}
                for key in getattr(task, name):
                    source, _ = await self.load(key)
                    refreshed[key] = source.goal_revision
                setattr(task, name, refreshed)
        else:
            intent.update(retry_of=old.id, retries=retries + 1)
        from cubeplex.services.conversation_execution import WorkerQueueFullError

        try:
            await self.execution.check_worker_capacity()
        except WorkerQueueFullError as exc:
            raise HTTPException(429) from exc

        return await enqueue_attempt(
            self.db,
            task,
            old,
            previous,
            intent,
            "task_revision" if content is not None else "task_retry",
            old.id,
        )


async def enqueue_attempt(
    db: AsyncSession,
    task: AgentTask,
    old: ExecutionAttempt,
    previous: ConversationExecutionAdmission,
    intent: dict[str, Any],
    kind: str,
    source_id: str,
    delay: int = 0,
    fingerprint: str | None = None,
) -> ExecutionAttempt:
    from datetime import timedelta
    from uuid import uuid4

    from cubeplex.models import ExecutionDispatch
    from cubeplex.services.orchestration.dependencies import changed

    run_id = str(uuid4())
    if kind != "inbox":
        intent.pop("idle_decisions", None)
    for field in (
        "read_messages",
        "since",
        "intervals",
        "pause_reason",
        "approval_remaining",
        "child_calls",
        "resumed_inputs",
        "resume_children",
        "submission_repair",
        "pending_job_batch",
        "has_tool_jobs",
        "job_read_reminders",
        "consumed_actions",
    ):
        intent.pop(field, None)
    admission = ConversationExecutionAdmission(
        org_id=task.org_id,
        workspace_id=task.workspace_id,
        conversation_id=task.conversation_id,
        actor_user_id=task.actor_user_id,
        source_kind=kind,
        request_fingerprint=fingerprint,
        source_id=source_id,
        run_id=run_id,
        execution_generation=previous.execution_generation,
        resolved_execution=previous.resolved_execution,
    )
    db.add(admission)
    await db.flush()
    now = datetime.now(UTC)
    intent.pop("delivery", None)
    intent.pop("deliver_original", None)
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
        queue=old.dispatch_queue("agent") if kind == "inbox" else old.queue,
        intent=intent,
        deadline=now + timedelta(seconds=worker_timeout_seconds("attempt")),
    )
    from cubeplex.services.orchestration.dependencies import ready

    if not await ready(db, task, task.start_after):
        attempt.status = "blocked"
    db.add(attempt)
    task.attempt_id = attempt.id
    db.add(task)
    task.result_ref = None
    task.result = None
    await db.flush()
    db.add(
        ExecutionDispatch(
            org_id=task.org_id,
            workspace_id=task.workspace_id,
            attempt_id=attempt.id,
            expected_generation=admission.execution_generation,
            available_at=now + timedelta(seconds=delay),
        )
    )
    await changed(db, task, attempt)
    return attempt
