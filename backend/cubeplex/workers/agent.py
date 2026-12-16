"""Run only the command delivered by Celery. No local polling or fallback."""

import asyncio
from collections.abc import Awaitable, Callable
from importlib import import_module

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


async def _run(command: DispatchCommand) -> None:
    # Resolve the executor before claiming. An incomplete deployment must not start work.
    execute_step = import_module("cubeplex.workers.step").execute_step
    try:
        await consume(command, execute_step)
    finally:
        await engine.dispose()


def run_step(dispatch_id: str, attempt_id: str, expected_generation: int) -> None:
    asyncio.run(_run(DispatchCommand(dispatch_id, attempt_id, expected_generation)))


app.task(name="cubeplex.run_step")(run_step)
