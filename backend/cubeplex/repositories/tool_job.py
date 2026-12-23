"""Job lookup is always scoped to a workspace and its original run."""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.models import ExecutionAttempt, ToolJob, ToolJobEvent
from cubeplex.repositories.base import ScopedRepository


class ToolJobRepository(ScopedRepository[ToolJob]):
    model = ToolJob

    def __init__(self, session: AsyncSession, attempt: ExecutionAttempt, actor: str):
        super().__init__(session, org_id=attempt.org_id, workspace_id=attempt.workspace_id)
        self.owner = self._scoped_select().filter_by(
            attempt_id=attempt.id,
            actor_user_id=actor,
            run_id=attempt.run_id,
            agent_id=attempt.agent_id,
            session_id=attempt.session_id,
            admission_id=attempt.admission_id,
            conversation_id=attempt.conversation_id,
            task_id=attempt.task_id,
        )

    async def stop_all(self, now: datetime) -> None:
        jobs = self.owner.with_only_columns(col(ToolJob.id))

        await self.session.execute(
            update(ToolJob)
            .where(col(ToolJob.id).in_(jobs), col(ToolJob.state) == "tracking")
            .values(
                state="cancelled",
                revision=col(ToolJob.revision) + 1,
                updated_at=now,
                next_check_at=None,
                lease_until=None,
                remote_cancel="not_requested",
            )
        )
        await self.session.execute(
            update(ToolJobEvent)
            .where(
                col(ToolJobEvent.job_id).in_(jobs), col(ToolJobEvent.delivery_state) == "pending"
            )
            .values(delivery_state="suppressed", updated_at=now)
        )

    async def by_call(self, call_id: str) -> ToolJob | None:
        return (
            await self.session.execute(self.owner.filter_by(tool_call_id=call_id).with_for_update())
        ).scalar_one_or_none()

    async def owned(self, job_id: str) -> ToolJob | None:
        return (await self.session.execute(self.owner.filter_by(id=job_id))).scalar_one_or_none()


async def job_changed(db: AsyncSession, row: ToolJob, attempt: ExecutionAttempt) -> None:
    from cubeplex.streams.conversation_events import append_event

    if row.task_id:
        # Reauthorize the summary at delivery. Never persist the receipt in history.
        await append_event(
            db,
            row.conversation_id,
            event_type="task_updated",
            actor_user_id=row.actor_user_id,
            task_id=row.task_id,
            attempt_id=row.attempt_id,
            instance_id=attempt.instance_id,
            run_id=row.run_id,
            session_id=row.session_id,
            data={"goal_revision": row.goal_revision},
        )


def settle_job(
    db: AsyncSession, row: ToolJob, state: str, now: datetime, *, suppressed: bool = False
) -> None:
    """The caller holds the attempt and job locks. Invalidate in-flight observations."""
    row.state = state
    row.revision += 1
    row.next_check_at = row.lease_until = None
    row.updated_at = now
    db.add(
        ToolJobEvent(
            org_id=row.org_id,
            workspace_id=row.workspace_id,
            attempt_id=row.attempt_id,
            job_id=row.id,
            revision=row.revision,
            state=state,
            observed_at=now,
            delivery_state="suppressed" if suppressed else "pending",
        )
    )
