"""Standalone transactional outbox dispatcher and recovery loop."""

import asyncio
from dataclasses import asdict

from loguru import logger

from cubeplex.db.engine import async_session_maker, engine
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.services.worker_control import DISPATCH_WAKE, listen
from cubeplex.workers.celery_app import app
from cubeplex.workers.readiness import HEARTBEAT

QUEUES = ("interactive", "agent", "external", "background", "maintenance")


async def dispatch_one(queue: str) -> bool:
    async with async_session_maker.begin() as db:
        command = await ExecutionAttemptRepository(db).reserve(queue)
        if not command:
            return False
        attempt = await db.get(ExecutionAttempt, command.attempt_id)
        assert attempt
        destination = attempt.queue
    await asyncio.to_thread(
        app.send_task,
        "cubeplex.run_step",
        kwargs=asdict(command),
        queue=destination,
        task_id=command.dispatch_id,
        ignore_result=True,
    )
    async with async_session_maker.begin() as db:
        await ExecutionAttemptRepository(db).mark_sent(command)
    return True


async def main() -> None:
    from cubeplex.plugins import ensure_registry_bound
    from cubeplex.services.agent_adapters.reconciliation import monitor
    from cubeplex.services.tool_job_monitor import monitor as monitor_jobs

    ensure_registry_bound()
    wakeup = asyncio.Event()
    checks = [
        asyncio.create_task(monitor()),
        asyncio.create_task(monitor_jobs()),
        asyncio.create_task(listen(DISPATCH_WAKE, wakeup)),
    ]
    try:
        while True:
            published = False
            healthy = True
            for queue in QUEUES:
                try:
                    published |= await dispatch_one(queue)
                except Exception:
                    healthy = False
                    logger.exception("Failed to dispatch queue {}", queue)
            if healthy:
                HEARTBEAT.touch()
            if not published:
                try:
                    await asyncio.wait_for(wakeup.wait(), timeout=1)
                except TimeoutError:
                    pass
                wakeup.clear()
    finally:
        for check in checks:
            check.cancel()
        await asyncio.gather(*checks, return_exceptions=True)
        HEARTBEAT.unlink(missing_ok=True)
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
