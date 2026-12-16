"""Run only the command delivered by Celery. No local polling or fallback."""

import asyncio
import sys
from collections.abc import Awaitable, Callable

from celery.signals import worker_process_shutdown, worker_shutdown

from cubeplex.agents.checkpointer import close_shared_checkpointer
from cubeplex.db.engine import async_session_maker, engine
from cubeplex.repositories.execution_attempt import (
    DispatchCommand,
    ExecutionAttemptRepository,
    ExecutionLease,
)
from cubeplex.workers.celery_app import app


async def consume(
    command: DispatchCommand, execute_step: Callable[[ExecutionLease], Awaitable[None]]
) -> None:
    async with async_session_maker.begin() as db:
        lease = await ExecutionAttemptRepository(db).claim(command)
    if lease:
        await execute_step(lease)


_runner: asyncio.Runner | None = None


async def _close() -> None:
    await close_shared_checkpointer()
    await engine.dispose()


def shutdown(**kwargs: object) -> None:
    global _runner
    if _runner is not None:
        with _runner:
            _runner.run(_close())
        _runner = None


worker_process_shutdown.connect(shutdown)
worker_shutdown.connect(shutdown)


def run_step(dispatch_id: str, attempt_id: str, expected_generation: int) -> None:
    from cubeplex.workers.step import execute_step

    runner().run(
        consume(DispatchCommand(dispatch_id, attempt_id, expected_generation), execute_step)
    )


def runner() -> asyncio.Runner:
    from cubeplex.plugins import ensure_registry_bound

    ensure_registry_bound()

    global _runner
    if _runner is None:
        _runner = asyncio.Runner(
            loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None
        )
    return _runner


def summarize(attempt_id: str) -> None:
    from cubeplex.workers.context import stage_summary

    runner().run(stage_summary(attempt_id))


app.task(name="cubeplex.summarize")(summarize)
app.task(name="cubeplex.run_step")(run_step)
