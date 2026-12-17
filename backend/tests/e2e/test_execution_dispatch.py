"""The broker carries a delivery reference, never authority to run twice."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from cubeplex.config import config
from cubeplex.models import Conversation
from cubeplex.models.execution_attempt import ExecutionAttempt, ExecutionDispatch
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.services.conversation_execution import UserMessageIntent
from tests.e2e.conftest import DEFAULT_WS_ID, publish_test_supervisor
from tests.e2e.test_background_task_reservation import ReservationContext
from tests.e2e.test_conversation_execution_control import (
    actor_id,
    service,
    snapshot,
)
from tests.e2e.test_conversation_execution_control import (
    reservation_context as reservation_context,
)


async def test_slow_worker_budget_includes_queue_and_renewals(
    db_session: AsyncSession,
    reservation_context: ReservationContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [DEFAULT_WS_ID])
    monkeypatch.setitem(config.multi_agent, "attempt_timeout_seconds", 1200)
    conversation = await db_session.get(Conversation, reservation_context.conversation_id)
    assert conversation
    conversation.multi_agent = True
    conversation.superagent_id = await publish_test_supervisor(DEFAULT_WS_ID)
    now = datetime.now(UTC)
    admitted = await service(db_session).admit_user_message(
        conversation_id=conversation.id,
        actor_user_id=await actor_id(db_session, reservation_context),
        namespace="web",
        source_id=str(uuid4()),
        intent=UserMessageIntent(content="slow model"),
        snapshot=snapshot(),
        now=now,
    )
    assert admitted.attempt
    queue = admitted.attempt.queue = uuid4().hex
    repo = ExecutionAttemptRepository(db_session, clock=lambda: now)
    now += timedelta(seconds=901)
    command = await repo.reserve(queue)
    assert command
    lease = await repo.claim(command)
    assert lease and await repo.start(lease)
    for _ in range(5):
        now += timedelta(seconds=59)
        assert await repo.renew(lease)
    now += timedelta(seconds=5)
    assert not await repo.renew(lease)
    assert await repo.reserve(queue) is None


@pytest.mark.parametrize("race", [False, True])
async def test_dispatch_recovery(
    race: bool,
    db_session: AsyncSession,
    reservation_context: ReservationContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [DEFAULT_WS_ID])
    conversation = await db_session.get(Conversation, reservation_context.conversation_id)
    assert conversation
    conversation.multi_agent = True
    conversation.superagent_id = await publish_test_supervisor(DEFAULT_WS_ID)
    now = datetime.now(UTC)
    admitted = await service(db_session).admit_user_message(
        conversation_id=conversation.id,
        actor_user_id=await actor_id(db_session, reservation_context),
        namespace="web",
        source_id=str(uuid4()),
        intent=UserMessageIntent(content="must run once"),
        snapshot=snapshot(),
        now=now,
    )
    assert admitted.attempt
    queue = uuid4().hex
    admitted.attempt.queue = queue
    repo = ExecutionAttemptRepository(db_session, clock=lambda: now)
    from cubeplex.workers.monitor import queue_metrics

    await db_session.flush()
    assert (await queue_metrics(db_session, now))[queue]["pending"] == 1
    lost_ack = await repo.reserve(queue)
    assert lost_ack
    if race:
        attempt_id = admitted.attempt.id
        await db_session.commit()
        sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)

        async def compete() -> ExecutionLease | None:
            async with sessions.begin() as db:
                return await ExecutionAttemptRepository(db).claim(lost_ack)

        try:
            leases = await asyncio.gather(compete(), compete())
            assert leases.count(None) == 1
            winner = next(item for item in leases if item)
            assert not await repo.finish(winner, "completed")
            assert await repo.start(winner)
            assert await repo.finish(winner, "completed")
            assert not await repo.finish(winner, "failed")
        finally:
            await db_session.rollback()
            await db_session.execute(
                delete(ExecutionDispatch).where(col(ExecutionDispatch.attempt_id) == attempt_id)
            )
            await db_session.execute(
                delete(ExecutionAttempt).where(col(ExecutionAttempt.id) == attempt_id)
            )
            await db_session.commit()
        return
    now += timedelta(seconds=65)
    lost_message = await repo.reserve(queue)
    assert lost_message and lost_message.dispatch_id != lost_ack.dispatch_id
    assert await repo.mark_sent(lost_message)
    now += timedelta(seconds=65)
    command = await repo.reserve(queue)
    assert command and command.dispatch_id != lost_message.dispatch_id
    assert await repo.claim(lost_ack) is None
    assert await repo.claim(lost_message) is None
    first = await repo.claim(command)
    assert first
    assert await repo.claim(command) is None
    assert await repo.renew(first)
    now += timedelta(seconds=65)
    metrics = (await queue_metrics(db_session, now))[queue]
    assert metrics["expired_leases"] == 1 and metrics["expired_deliveries"] == 2
    recovered = await repo.reserve(queue)
    assert recovered
    second = await repo.claim(recovered)
    assert second and second.epoch > first.epoch
    assert not await repo.renew(first)
    assert not await repo.start(first)
    assert await repo.start(second)
    assert not await repo.start(second)
    now += timedelta(seconds=65)
    assert not await repo.finish(second, "completed")
    assert await repo.reserve(queue) is None
    await db_session.refresh(admitted.attempt)
    assert admitted.attempt.status == "reconciling"
    assert (await queue_metrics(db_session, now))[queue]["reconciling"] == 1
