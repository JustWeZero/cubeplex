"""Job lookup is always scoped to a workspace and its original run."""

from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.models import ExecutionAttempt, ToolJob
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

    async def by_call(self, call_id: str) -> ToolJob | None:
        return (
            await self.session.execute(self.owner.filter_by(tool_call_id=call_id).with_for_update())
        ).scalar_one_or_none()

    async def owned(self, job_id: str) -> ToolJob | None:
        return (await self.session.execute(self.owner.filter_by(id=job_id))).scalar_one_or_none()
