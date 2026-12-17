from datetime import timedelta

import pytest

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from tests.e2e.conftest import create_worker_conversation
from tests.e2e.test_supervisor_delivery import Clients, Sessions


async def test_queue_execution_and_question_have_independent_clocks(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    conv = await create_worker_conversation(member, base + "/conversations", autonomous=True)
    sent = await member.post(
        f"{base}/conversations/{conv.json()['id']}/messages",
        json={"content": "find hotels", "client_message_id": "queue"},
    )
    queued = await member.post(
        f"{base}/conversations/{conv.json()['id']}/messages",
        json={"content": "check tickets", "client_message_id": "redelivery"},
    )
    queued_id = queued.json()["attempt_id"]
    async with session_factory.begin() as db:
        delayed = await db.get(ExecutionAttempt, queued_id)
        assert delayed
        delayed.queue = queued_id
        now = delayed.created_at
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        assert await repo.reserve(queued_id)
        now += timedelta(seconds=899)
        assert await repo.reserve(queued_id)
        now += timedelta(seconds=1)
        assert await repo.reserve(queued_id) is None
    expired = (await member.get(f"{base}/tasks/{queued.json()['task_id']}")).json()
    assert expired["pause_reason"] == "queue_timeout"
    assert expired["timing"]["queue"] == 900
    key = sent.json()["attempt_id"]
    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, key)
        assert attempt
        attempt.queue = key
        now = attempt.created_at + timedelta(seconds=899)
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        command = await repo.reserve(key)
        assert command
        lease = await repo.claim(command)
        assert lease and await repo.start(lease)
        now += timedelta(seconds=45)
        assert await repo.finish(lease, "waiting")
    async with session_factory.begin() as db:
        now += timedelta(hours=23)
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        assert await repo.reserve(key) is None
        waiting = await db.get(ExecutionAttempt, key)
        assert waiting and waiting.status == "waiting"
        now += timedelta(hours=1)
        assert await repo.reserve(key) is None
    view = (await member.get(f"{base}/tasks/{sent.json()['task_id']}")).json()
    assert view["pause_reason"] == "input_timeout"
    assert view["timing"] == {"queue": 899, "execution": 45, "waiting": 86400, "remaining": 1755}


async def test_three_empty_decisions_stop_before_another_model_call(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import Any

    from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_tool_call

    from cubeplex.workers.step import execute_step
    from tests.e2e.test_supervisor_delivery import claim

    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    conv = await create_worker_conversation(member, base + "/conversations", autonomous=True)
    sent = await member.post(
        f"{base}/conversations/{conv.json()['id']}/messages",
        json={"content": "find hotels", "client_message_id": "stalled"},
    )
    calls: list[int] = []

    def respond(*args: Any) -> Any:
        calls.append(1)
        if len(calls) > 3:
            return faux_assistant_message("unexpected")
        return faux_assistant_message(faux_tool_call("read_task_inbox", {}), stop_reason="tool_use")

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="test")
        faux.set_responses([respond] * 4)
        return faux

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    await execute_step(await claim(session_factory, sent.json()["attempt_id"]))
    view = (await member.get(f"{base}/tasks/{sent.json()['task_id']}")).json()
    assert len(calls) == 3
    assert view["pause_reason"] == "no_progress"


async def test_overlapping_children_share_budget_and_survive_full_queue(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from tests.e2e.conftest import publish_test_worker
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    workers = [await publish_test_worker(ws) for _ in range(2)]
    conv = await create_worker_conversation(member, base + "/conversations", autonomous=True)
    url = f"{base}/conversations/{conv.json()['id']}/messages"
    sent = await member.post(url, json={"content": "check", "client_message_id": "start"})
    lease = await claim(session_factory, sent.json()["attempt_id"])
    tools = await tools_for(session_factory, member, lease)
    monkeypatch.setitem(config.multi_agent, "max_queued_per_workspace", 1)
    batch = await call(
        tools["delegate_task"],
        agent_id=workers[0],
        content="first",
        additional_steps=[{"agent_id": workers[1], "content": "second"}],
    )
    full = await member.post(url, json={"content": "new", "client_message_id": "other"})
    assert full.status_code == 429
    monkeypatch.setitem(config.multi_agent, "max_queued_per_workspace", 32)
    paths = [f"{base}/tasks/{child['task_id']}" for child in batch["steps"]]
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(lease, "completed")
    now = datetime.now(UTC)
    children = [(await member.get(path)).json() for path in paths]
    queue = lease.attempt_id
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        for child in children:
            attempt = await db.get(ExecutionAttempt, child["attempt_id"])
            assert attempt
            attempt.queue = queue
            command = await repo.reserve(queue)
            assert command and await repo.claim(command)
    now += timedelta(seconds=900)
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db, clock=lambda: now).reserve(queue) is None
    for path in paths:
        child = (await member.get(path)).json()
        assert child["pause_reason"] == "execution_timeout"
        assert child["timing"]["execution"] == 900
        assert 890 <= child["timing"]["remaining"] <= 900
    retry = await member.post(
        path + "/retry", json={"goal_revision": 1, "attempt_id": child["attempt_id"]}
    )
    assert retry.is_success
    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, retry.json()["attempt_id"])
        assert attempt
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        command = await repo.reserve(queue)
        assert command and await repo.claim(command)
        now += timedelta(seconds=900)
        assert await repo.reserve(queue) is None
    exhausted = (await member.get(path)).json()
    assert exhausted["timing"]["remaining"] == 0
    blocked = await member.post(
        path + "/retry", json={"goal_revision": 1, "attempt_id": exhausted["attempt_id"]}
    )
    assert blocked.status_code == 409
