"""Transactional worker ownership. Callers commit before doing external work."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from cubeloop.session.types import HostWait
from loguru import logger
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.models import (
    AgentTask,
    Conversation,
    ConversationExecutionAdmission,
    ExternalOperation,
    SteeringMessage,
    ToolJob,
    ToolJobEvent,
)
from cubeplex.models.execution_attempt import ExecutionAttempt, ExecutionDispatch
from cubeplex.repositories.tool_job import ToolJobRepository, settle_job
from cubeplex.services.conversation_execution import (
    ConversationExecutionService,
    ExecutionRevokedError,
)
from cubeplex.services.orchestration import limits
from cubeplex.services.orchestration.evidence import permitted
from cubeplex.services.worker_approval import clear_pending
from cubeplex.streams.conversation_events import append_event

LEASE = timedelta(seconds=60)
PICKUP = timedelta(seconds=30)


@dataclass(frozen=True)
class DispatchCommand:
    dispatch_id: str
    attempt_id: str
    expected_generation: int | str


def _wire_generation(queue: str, generation: int) -> int | str:
    # Legacy consumers compare the wire value directly with the integer in Postgres.
    # A version tag makes even a misrouted delivery fail that check.
    return f"host.v1:{generation}" if queue.startswith("host.") else generation


@dataclass(frozen=True)
class ExecutionLease:
    attempt_id: str
    epoch: int
    org_id: str
    workspace_id: str
    admission_id: str


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ExecutionAttemptRepository:
    def __init__(
        self,
        session: AsyncSession,
        *,
        clock: Callable[[], datetime] = _utcnow,
        queue_limit: int = 32,
        workspace_limit: int = 4,
    ) -> None:
        self.db = session
        self.clock = clock
        self.queue_limit = queue_limit
        self.workspace_limit = workspace_limit

    async def _serialize_budget(self, queue: str) -> None:
        await self.db.execute(select(func.pg_advisory_xact_lock(func.hashtext("worker:" + queue))))
        await self.db.flush()

    async def _event(self, attempt: ExecutionAttempt, actor: str) -> None:
        if (
            attempt.status in {"failed", "cancelled"}
            and attempt.task_id
            and attempt.intent.get("autonomous")
        ):
            from cubeplex.services.orchestration.wake import resume_failure

            await self.db.flush()
            await resume_failure(self.db, attempt.task_id)
        if attempt.status == "completed" and attempt.awaiting_result:
            from cubeplex.services.orchestration.wake import resume_pending

            await resume_pending(self.db, attempt)
            return
        if attempt.status == "completed":
            from cubeplex.services.orchestration.dependencies import complete

            await complete(self.db, attempt)
        await append_event(
            self.db,
            attempt.conversation_id,
            event_type=f"run_{attempt.status}",
            actor_user_id=actor,
            attempt_id=attempt.id,
            run_id=attempt.run_id,
            instance_id=attempt.instance_id,
            session_id=attempt.session_id,
            task_id=attempt.task_id,
            data={"status": attempt.status},
        )

        if attempt.autonomous and attempt.status in {"completed", "failed", "cancelled"}:
            from cubeplex.services.orchestration.dependencies import finish_root

            await finish_root(self.db, attempt)

    async def jobs_permitted(
        self, attempt: ExecutionAttempt, admission: ConversationExecutionAdmission
    ) -> bool:
        if not attempt.intent.get("has_tool_jobs"):
            return True
        from cubeplex.config import config
        from cubeplex.credentials.encryption import FernetBackend
        from cubeplex.credentials.keys import parse_vault_keys
        from cubeplex.services.tool_job_access import Catalog, bound_catalog

        backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
        jobs = ToolJobRepository(self.db, attempt, admission.actor_user_id).family
        batch: dict[tuple[str, ...], Catalog] = {}
        try:
            for job in await self.db.scalars(jobs):
                await bound_catalog(self.db, attempt, job, backend, batch=batch)
        except (PermissionError, LookupError, ValueError):
            await self._service(attempt).stop_unauthorized_worker(admission, self.clock())
            return False
        return True

    async def _register_wait(
        self,
        attempt: ExecutionAttempt,
        admission: ConversationExecutionAdmission,
        host_wait: HostWait,
        now: datetime,
    ) -> None:
        attempt.resume_pending = False
        attempt.wait_kind = host_wait.kind
        attempt.wait_version = host_wait.wait_version
        attempt.checkpoint_token = host_wait.checkpoint_token
        attempt.boundary_seq = host_wait.boundary_seq
        attempt.remaining_active_ms = max(0, int((attempt.deadline - now).total_seconds() * 1000))
        jobs = ToolJobRepository(self.db, attempt, admission.actor_user_id).family
        attempt.deadline = (
            await self.db.scalar(
                jobs.filter_by(state="tracking").with_only_columns(
                    func.min(col(ToolJob.deadline_at))
                )
            )
            or now
        )

    async def wake_jobs(
        self, attempt: ExecutionAttempt, admission: ConversationExecutionAdmission
    ) -> bool:
        """Caller holds live admission and attempt locks, in that order."""
        if (
            attempt.status != "waiting"
            or attempt.wait_kind != "tool_jobs"
            or not attempt.checkpoint_token
            or attempt.resume_pending
            or attempt.admission_id != admission.id
            or admission.run_finished_at
            or admission.run_start_token != attempt.id
        ):
            return False
        await self.db.flush()
        if not await self.jobs_permitted(attempt, admission):
            return False
        jobs = ToolJobRepository(self.db, attempt, admission.actor_user_id).family
        if attempt.task_id:
            task = await self.db.get(AgentTask, attempt.task_id)
            if not task or task.cancelled or task.attempt_id != attempt.id:
                return False
            jobs = jobs.filter_by(goal_revision=task.goal_revision)
        now = self.clock()
        if attempt.deadline <= now:
            due = jobs.filter_by(state="tracking").where(col(ToolJob.deadline_at) <= now)
            for row in await self.db.scalars(due.with_for_update()):
                settle_job(self.db, row, "expired", now)
            await self.db.flush()
        pending = jobs.join(ToolJobEvent, col(ToolJobEvent.job_id) == ToolJob.id).where(
            col(ToolJobEvent.org_id) == attempt.org_id,
            col(ToolJobEvent.workspace_id) == attempt.workspace_id,
            col(ToolJobEvent.attempt_id) == attempt.id,
            col(ToolJobEvent.delivery_state) == "pending",
            col(ToolJobEvent.revision) == ToolJob.revision,
        )
        steering = select(SteeringMessage).filter_by(
            org_id=attempt.org_id,
            workspace_id=attempt.workspace_id,
            conversation_id=attempt.conversation_id,
            run_id=attempt.run_id,
            execution_generation=admission.execution_generation,
            source_kind="user_message",
            sender_user_id=admission.actor_user_id,
            state="queued",
        )
        eligible = pending.exists() | (jobs.exists() & steering.exists())
        if (
            attempt.remaining_active_ms != 0
            and not attempt.intent.get("resumed_inputs")
            and not attempt.intent.get("resume_children")
            and not await self.db.scalar(select(eligible))
        ) or not await permitted(self.db, attempt, admission):
            return False
        delivery = await self.db.scalar(
            select(ExecutionDispatch)
            .filter_by(
                attempt_id=attempt.id,
                status="claimed",
                expected_generation=admission.execution_generation,
            )
            .with_for_update()
        )
        if not delivery:
            return False
        if (attempt.remaining_active_ms or 0) <= 0 or not await limits.requeue(
            self.db, attempt, now
        ):
            attempt.intent = {**attempt.intent, "pause_reason": "execution_timeout"}
            delivery.status = "expired"
            admission.run_finished_at = admission.run_terminal_at = now
            admission.run_terminal_status = attempt.status = "failed"
            await self._event(attempt, admission.actor_user_id)
            return False
        delivery.status = "settled"
        attempt.resume_pending = True
        for event in await self.db.scalars(
            select(ToolJobEvent).filter_by(
                attempt_id=attempt.id,
                delivery_state="pending",
                requeued_at=None,
                org_id=attempt.org_id,
                workspace_id=attempt.workspace_id,
            )
        ):
            event.requeued_at = max(now, datetime.now(UTC))
        attempt.deadline = now + timedelta(seconds=limits.ATTEMPT_SECONDS)
        self.db.add(
            ExecutionDispatch(
                org_id=attempt.org_id,
                workspace_id=attempt.workspace_id,
                attempt_id=attempt.id,
                expected_generation=admission.execution_generation,
                available_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        await self._event(attempt, admission.actor_user_id)
        return True

    async def _recover(self, queue: str, now: datetime) -> None:
        queue = queue.removeprefix("host.")
        rows = await self.db.execute(
            select(ExecutionAttempt, ExecutionDispatch, ConversationExecutionAdmission)
            .join(ExecutionDispatch, col(ExecutionDispatch.attempt_id) == col(ExecutionAttempt.id))
            .join(
                ConversationExecutionAdmission,
                col(ConversationExecutionAdmission.id) == col(ExecutionAttempt.admission_id),
            )
            .where(
                col(ExecutionAttempt.queue).in_((queue, f"flow.{queue}", f"host.{queue}")),
                col(ExecutionAttempt.status).in_(
                    ("running", "queued", "waiting", "blocked", "preparing")
                ),
                col(ExecutionDispatch.status).in_(("pending", "sending", "sent", "claimed")),
                (col(ExecutionAttempt.deadline) <= now)
                | (
                    (col(ExecutionAttempt.status) == "waiting")
                    & (col(ExecutionAttempt.wait_kind) == "tool_jobs")
                    & select(ToolJobEvent)
                    .where(
                        col(ToolJobEvent.org_id) == ExecutionAttempt.org_id,
                        col(ToolJobEvent.workspace_id) == ExecutionAttempt.workspace_id,
                        col(ToolJobEvent.attempt_id) == ExecutionAttempt.id,
                        col(ToolJobEvent.delivery_state) == "pending",
                    )
                    .exists()
                )
                | (
                    (col(ExecutionDispatch.status).in_(("sending", "sent")))
                    & (col(ExecutionDispatch.available_at) <= now)
                )
                | (col(ExecutionAttempt.lease_until) <= now),
            )
            .limit(32)
        )
        for attempt, delivery, admission in rows:
            if attempt.status == "waiting" and attempt.wait_kind == "tool_jobs":
                try:
                    live = await self._service(attempt).lock_live_admission(attempt.admission_id)
                except (ExecutionRevokedError, LookupError):
                    continue
                await self.db.refresh(attempt, with_for_update=True)
                await self.wake_jobs(attempt, live)
                continue
            # Conversation authority is locked before attempt rows on every writer path.
            conversation = await self.db.get(
                Conversation,
                attempt.conversation_id,
                with_for_update={"key_share": True},
                populate_existing=True,
            )
            await self.db.refresh(admission, with_for_update=True)
            await self.db.refresh(attempt, with_for_update=True)
            await self.db.refresh(delivery, with_for_update=True)
            if (
                delivery.status not in ("pending", "sending", "sent", "claimed")
                or (attempt.status == "waiting" and attempt.wait_kind == "tool_jobs")
                or (attempt.status in ("blocked", "preparing") and attempt.deadline > now)
                or attempt.status not in ("running", "queued", "waiting", "blocked", "preparing")
                or (attempt.lease_until is not None and attempt.lease_until > now)
            ):
                continue
            if (
                attempt.status == "running"
                and conversation
                and conversation.execution_generation == admission.execution_generation
                and not conversation.execution_closed_at
                and admission.run_started_at
                and not admission.run_finished_at
                and admission.run_start_token == attempt.id
                and delivery.status == "claimed"
                and delivery.expected_generation == admission.execution_generation
                and not admission.run_stop_requested_at
                and not admission.revoked_at
                and await permitted(self.db, attempt, admission)
            ):
                from cubeplex.services.tool_job_recovery import recover_boundary

                proof = await recover_boundary(self.db, attempt, admission.actor_user_id)
                if proof:
                    wait, stopped = proof
                    limits.close(attempt, stopped)
                    await self._register_wait(attempt, admission, wait, stopped)
                    attempt.status = "waiting"
                    attempt.lease_until = None
                    await self._event(attempt, admission.actor_user_id)
                    await self.wake_jobs(attempt, admission)
                    continue
            expired = attempt.deadline <= now
            if attempt.status == "running" or expired:
                limits.close(attempt, now)
            if expired and (attempt.intent.get("autonomous") or attempt.wait_version):
                reason = {
                    "waiting": "approval_timeout"
                    if "approval_remaining" in attempt.intent
                    else "input_timeout",
                    "running": "execution_timeout",
                }.get(attempt.status, "queue_timeout")
                attempt.intent = {**attempt.intent, "pause_reason": reason}
            delivery.status = "expired"
            attempt.lease_until = None
            if (
                admission.run_stop_requested_at
                or admission.revoked_at
                or not await permitted(self.db, attempt, admission)
            ):
                await clear_pending(self.db, attempt, admission.actor_user_id)
                attempt.status = "cancelled"
            elif attempt.status in ("blocked", "preparing"):
                attempt.status = "failed"
            elif (
                expired
                and attempt.status == "running"
                and attempt.intent.get("autonomous")
                and (key := attempt.intent.get("external_operation"))
                and (operation := await self.db.get(ExternalOperation, key))
                and operation.state == "unknown"
            ):
                attempt.status = "reconciling"
            elif expired and attempt.intent.get("autonomous"):
                await clear_pending(self.db, attempt, admission.actor_user_id)
                attempt.status = "failed"
            elif attempt.awaiting_result:
                attempt.status = "completed"
            elif admission.run_started_at and await self.db.scalar(
                text("""
                SELECT completed_at FROM cubepi_runs
                WHERE thread_id=:thread AND run_id=:run
            """),
                {"thread": attempt.session_id, "run": attempt.run_id},
            ):
                attempt.status = "completed"
            elif attempt.status == "running" and admission.run_started_at:
                from cubeplex.services.tool_job_recovery import plan_repair

                if not expired and await plan_repair(self.db, attempt, admission.actor_user_id):
                    attempt.status = "queued"
                else:
                    attempt.status = "reconciling"
            elif attempt.deadline <= now:
                await clear_pending(self.db, attempt, admission.actor_user_id)
                attempt.status = "failed"
            else:
                logger.warning(
                    "worker_redelivery queue={} previous_dispatch={}", queue, delivery.id
                )
                if attempt.status == "running" and attempt.intent.get("autonomous"):
                    attempt.deadline = now + timedelta(seconds=limits.ATTEMPT_SECONDS)
                attempt.status = "queued"
            if attempt.status == "queued":
                await self.db.flush()
                self.db.add(
                    ExecutionDispatch(
                        org_id=attempt.org_id,
                        workspace_id=attempt.workspace_id,
                        attempt_id=attempt.id,
                        expected_generation=delivery.expected_generation,
                        available_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                )
                continue
            if attempt.status != "reconciling":
                admission.run_finished_at = admission.run_terminal_at = now
                admission.run_terminal_status = attempt.status
            await self._event(attempt, admission.actor_user_id)
        await self.db.flush()

    async def reserve(self, queue: str) -> DispatchCommand | None:
        """Count in-flight publications too, so broker loss cannot bypass the limits."""
        queue = queue.removeprefix("host.")
        await self._serialize_budget(queue)
        now = self.clock()
        await self._recover(queue, now)
        if queue == "agent":
            from cubeplex.services.orchestration.wake import recover_inbox

            await recover_inbox(self.db)
            await self.db.flush()
        # Cross-queue reservations share the same four slots. Serialize the short
        # selection/update only after recovery has taken any conversation locks.
        await self.db.execute(select(func.pg_advisory_xact_lock(func.hashtext("root-slots"))))
        query = text("""
            WITH busy AS (
                SELECT a.workspace_id, count(*) AS slots
                FROM execution_attempts a
                JOIN execution_dispatches d ON d.attempt_id = a.id
                WHERE a.queue IN (:queue, :flow_queue, :host_queue) AND (
                    d.status IN ('sending','sent')
                    OR (d.status = 'claimed' AND a.status = 'running')
                )
                GROUP BY a.workspace_id
            ), full_roots AS (
                SELECT t.root_task_id
                FROM execution_attempts a
                JOIN execution_dispatches d ON d.attempt_id = a.id
                JOIN agent_tasks t ON t.attempt_id = a.id
                WHERE t.depth > 0 AND (
                    d.status IN ('sending','sent')
                    OR (d.status = 'claimed' AND a.status = 'running')
                )
                GROUP BY t.root_task_id HAVING count(*) >= 4
            )
            SELECT d.id FROM execution_dispatches d
            JOIN execution_attempts a ON a.id = d.attempt_id
            LEFT JOIN agent_tasks t ON t.attempt_id = a.id
            LEFT JOIN busy ON busy.workspace_id = a.workspace_id
            WHERE a.queue IN (:queue, :flow_queue, :host_queue) AND a.status = 'queued' AND a.deadline > :now
              AND d.status = 'pending' AND d.available_at <= :now
              AND NOT EXISTS (
                  SELECT 1 FROM full_roots f WHERE f.root_task_id = t.root_task_id
                    AND t.depth > 0 AND a.intent->>'autonomous' = 'true'
              )
              AND COALESCE(busy.slots, 0) < :workspace_limit
              AND COALESCE((SELECT SUM(slots) FROM busy), 0) < :queue_limit
              AND NOT EXISTS (
                  SELECT 1 FROM execution_attempts owner
                  WHERE owner.session_id = a.session_id
                    AND (owner.status IN ('running','reconciling','waiting')
                         OR (owner.id <> a.id AND owner.status = 'queued'
                             AND (owner.resume_pending
                                  OR owner.intent->'submission_repair' IS NOT NULL)))
              )
            ORDER BY COALESCE(busy.slots, 0), d.available_at, d.id
            LIMIT 1 FOR UPDATE OF d SKIP LOCKED
        """)
        key = await self.db.scalar(
            query,
            {
                "queue": queue,
                "flow_queue": f"flow.{queue}",
                "host_queue": f"host.{queue}",
                "now": now,
                "workspace_limit": self.workspace_limit,
                "queue_limit": self.queue_limit,
            },
        )
        if key is None:
            return None
        dispatch = await self.db.get(ExecutionDispatch, key)
        assert dispatch
        dispatch.updated_at = now
        dispatch.status = "sending"
        dispatch.available_at = now + PICKUP
        attempt = await self.db.get(ExecutionAttempt, dispatch.attempt_id)
        assert attempt
        return DispatchCommand(
            dispatch.id, attempt.id, _wire_generation(attempt.queue, dispatch.expected_generation)
        )

    async def mark_sent(self, command: DispatchCommand) -> bool:
        delivery = await self.db.get(
            ExecutionDispatch, command.dispatch_id, with_for_update=True, populate_existing=True
        )
        if (
            not delivery
            or delivery.status != "sending"
            or delivery.attempt_id != command.attempt_id
        ):
            return False
        delivery.status = "sent"
        return True

    def _service(self, attempt: ExecutionAttempt) -> ConversationExecutionService:
        return ConversationExecutionService(
            self.db, org_id=attempt.org_id, workspace_id=attempt.workspace_id
        )

    async def claim(self, command: DispatchCommand) -> ExecutionLease | None:
        attempt = await self.db.get(ExecutionAttempt, command.attempt_id)
        if not attempt:
            return None
        queue = attempt.queue.removeprefix("flow.").removeprefix("host.")
        await self._serialize_budget(queue)
        service = self._service(attempt)
        try:
            admission = await service.lock_live_admission(attempt.admission_id)
        except (ExecutionRevokedError, LookupError):
            return None
        await self.db.refresh(attempt, with_for_update=True)
        delivery = await self.db.get(
            ExecutionDispatch, command.dispatch_id, with_for_update=True, populate_existing=True
        )
        now = self.clock()
        if (
            not delivery
            or delivery.attempt_id != attempt.id
            or delivery.status not in ("sending", "sent")
            or delivery.available_at <= now
            or delivery.expected_generation != admission.execution_generation
            or _wire_generation(attempt.queue, delivery.expected_generation)
            != command.expected_generation
            or attempt.status != "queued"
            or attempt.deadline <= now
            or (admission.run_started_at and admission.run_start_token != attempt.id)
            or admission.run_finished_at
            or admission.run_start_token not in (None, attempt.id)
        ):
            return None
        if not await self.jobs_permitted(attempt, admission):
            return None
        busy = await self.db.scalar(
            select(col(ExecutionAttempt.id)).where(
                col(ExecutionAttempt.session_id) == attempt.session_id,
                (col(ExecutionAttempt.status).in_(("running", "reconciling", "waiting")))
                | (
                    (col(ExecutionAttempt.id) != attempt.id)
                    & (col(ExecutionAttempt.status) == "queued")
                    & (
                        col(ExecutionAttempt.resume_pending)
                        | text("intent->'submission_repair' IS NOT NULL")
                    )
                ),
            )
        )
        if busy:
            return None
        running = await self.db.execute(
            select(col(ExecutionAttempt.workspace_id)).where(
                col(ExecutionAttempt.queue).in_((queue, f"flow.{queue}", f"host.{queue}")),
                col(ExecutionAttempt.status) == "running",
            )
        )
        owners = running.scalars().all()
        if (
            len(owners) >= self.queue_limit
            or owners.count(attempt.workspace_id) >= self.workspace_limit
        ):
            return None
        if not admission.run_start_token and not await service.claim_run_start(
            admission_id=admission.id, attempt_id=attempt.id, now=now
        ):
            return None
        if attempt.resume_pending and not attempt.intent.get("autonomous"):
            attempt.deadline = now + timedelta(milliseconds=attempt.remaining_active_ms or 0)
        if attempt.deadline <= now or not await limits.begin(self.db, attempt, now):
            attempt.intent = {**attempt.intent, "pause_reason": "execution_timeout"}
            delivery.status = "expired"
            admission.run_finished_at = admission.run_terminal_at = now
            admission.run_terminal_status = attempt.status = "failed"
            await self._event(attempt, admission.actor_user_id)
            return None
        logger.info(
            "worker_claim queue={} dispatch={} attempt={} pickup_ms={} queue_ms={}",
            attempt.queue,
            command.dispatch_id,
            attempt.id,
            int((now - delivery.updated_at).total_seconds() * 1000),
            int((now - attempt.created_at).total_seconds() * 1000),
        )
        delivery.status = "claimed"
        attempt.status = "running"
        attempt.lease_epoch += 1
        attempt.lease_until = min(attempt.deadline, now + LEASE)
        await self._event(attempt, admission.actor_user_id)
        return ExecutionLease(
            attempt.id,
            attempt.lease_epoch,
            attempt.org_id,
            attempt.workspace_id,
            attempt.admission_id,
        )

    async def lock_owned(
        self, lease: ExecutionLease, *, check_jobs: bool = False
    ) -> ExecutionAttempt | None:
        service = ConversationExecutionService(
            self.db, org_id=lease.org_id, workspace_id=lease.workspace_id
        )
        try:
            admission = await service.lock_live_admission(lease.admission_id)
        except (LookupError, ExecutionRevokedError):
            return None
        attempt = await self.db.get(
            ExecutionAttempt, lease.attempt_id, with_for_update=True, populate_existing=True
        )
        if (
            not attempt
            or attempt.admission_id != admission.id
            or admission.run_start_token != attempt.id
            or admission.run_finished_at
            or attempt.status != "running"
            or attempt.lease_epoch != lease.epoch
            or not attempt.lease_until
            or attempt.lease_until <= self.clock()
        ):
            return None
        if check_jobs and not await self.jobs_permitted(attempt, admission):
            return None
        if not await permitted(self.db, attempt, admission):
            admission.run_stop_requested_at = self.clock()
            await self.db.flush()
            return None
        return attempt

    async def start(self, lease: ExecutionLease) -> bool:
        attempt = await self.lock_owned(lease)
        if not attempt:
            return False
        return await self._service(attempt).record_run_started(
            admission_id=lease.admission_id, attempt_id=lease.attempt_id, now=self.clock()
        )

    async def renew(self, lease: ExecutionLease) -> bool:
        attempt = await self.lock_owned(lease)
        if not attempt:
            return False
        attempt.lease_until = min(attempt.deadline, self.clock() + LEASE)
        await self.db.flush()
        return True

    async def finish_stopped(self, lease: ExecutionLease) -> None:
        """A stopped admission no longer passes lock_live_admission."""
        admission = await self.db.get(
            ConversationExecutionAdmission,
            lease.admission_id,
            with_for_update=True,
            populate_existing=True,
        )
        if (
            not admission
            or admission.run_finished_at
            or not (admission.run_stop_requested_at or admission.revoked_at)
            or admission.run_start_token != lease.attempt_id
        ):
            return
        attempt = await self.db.get(
            ExecutionAttempt, lease.attempt_id, with_for_update=True, populate_existing=True
        )
        if not attempt or attempt.lease_epoch != lease.epoch or attempt.status != "running":
            return
        if not attempt.lease_until or attempt.lease_until <= self.clock():
            return
        await clear_pending(self.db, attempt, admission.actor_user_id)
        limits.close(attempt, self.clock())
        admission.run_finished_at = admission.run_terminal_at = self.clock()
        admission.run_terminal_status = attempt.status = "cancelled"
        attempt.lease_until = None
        await self._event(attempt, admission.actor_user_id)

    async def finish(
        self,
        lease: ExecutionLease,
        status: Literal["completed", "cancelled", "failed", "waiting"],
        *,
        host_wait: HostWait | None = None,
    ) -> bool:
        attempt = await self.lock_owned(lease, check_jobs=True)
        if not attempt:
            return False
        admission = await self.db.get(ConversationExecutionAdmission, lease.admission_id)
        if not admission or not admission.run_started_at:
            return False
        now = self.clock()
        limits.close(attempt, now)
        if host_wait:
            if status != "waiting" or host_wait.kind != "tool_jobs":
                raise ValueError("Unexpected host wait")
            await self._register_wait(attempt, admission, host_wait, now)
        elif status == "waiting" and attempt.intent.get("autonomous"):
            attempt.deadline = now + timedelta(hours=24)
        if (
            status == "failed"
            and attempt.intent.get("autonomous")
            and (key := attempt.intent.get("external_operation"))
        ):
            op = await self.db.get(ExternalOperation, key)
            if op and op.attempt_id == attempt.id and op.state == "unknown":
                attempt.status = "reconciling"
                attempt.lease_until = None
                await self._event(attempt, admission.actor_user_id)
                return True
        if status != "waiting":
            service = self._service(attempt)
            if not await service.record_run_terminal_outcome(
                admission_id=admission.id, attempt_id=attempt.id, status=status, now=now
            ):
                return False
            if not await service.record_run_finished(
                admission_id=admission.id, attempt_id=attempt.id, worker_started=True, now=now
            ):
                raise RuntimeError("lease lost during commit")
        attempt.status = status
        attempt.lease_until = None
        await self._event(attempt, admission.actor_user_id)
        if host_wait:
            # A completion may have committed after CubeLoop saved the wait.
            await self.wake_jobs(attempt, admission)
        return True

    async def finish_verified(
        self, task: AgentTask, attempt: ExecutionAttempt, output: str | None
    ) -> None:
        """Publish only while the waiting attempt still owns this task and admission."""
        if task.cancelled or attempt.status != "reconciling":
            return
        service = self._service(attempt)
        try:
            admission = await service.lock_live_admission(attempt.admission_id)
        except (LookupError, ExecutionRevokedError):
            return
        if admission.run_finished_at or not await permitted(self.db, attempt, admission):
            return
        now = self.clock()
        status: Literal["completed", "failed"] = "completed" if output is not None else "failed"
        if not await service.record_run_terminal_outcome(
            admission_id=admission.id, attempt_id=attempt.id, status=status, now=now
        ):
            return
        if not await service.record_run_finished(
            admission_id=admission.id, attempt_id=attempt.id, worker_started=True, now=now
        ):
            raise RuntimeError("Admission changed during reconciliation")
        task.result = output
        attempt.status = status
        await self._event(attempt, admission.actor_user_id)
