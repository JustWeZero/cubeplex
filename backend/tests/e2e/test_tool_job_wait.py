"""Resume only the caller, including when the result wins the wait registration race."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_tool_call
from redis.asyncio import Redis
from sqlmodel import select

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import AgentTask, ExecutionAttempt, SteeringMessage, ToolJob, ToolJobEvent
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.services.tool_job_monitor import observe_one
from cubeplex.workers import step
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_supervisor_delivery import Clients, Sessions, claim
from tests.e2e.test_tool_jobs import setup_worker


@pytest.mark.parametrize("timing", ["after", "between", "delegated", "approve", "deny"])
async def test_worker_wait(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
    timing: str,
) -> None:
    approval = timing in ("approve", "deny")
    attempt, _, _, descriptor, _ = await setup_worker(
        four_layer_admin_and_member,
        session_factory,
        monkeypatch,
        model,
        False,
        delegated=timing == "delegated",
        autonomous=approval,
    )
    calls: list[str] = []
    nonce = uuid4().hex
    job_id = ""
    turn = 0

    async def remote(name: str, args: dict[str, Any]) -> Any:
        calls.append(name)
        phase = "failed" if timing == "deny" else "done"
        data = {"ticket": "original"} if name == "begin" else {"phase": phase, "data": nonce}
        return SimpleNamespace(structured_content=data, content=[])

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    def respond(messages: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal turn, job_id
        turn += 1
        if turn == 1:
            call = faux_tool_call("start_tool_job", descriptor)
        elif turn == 2:
            job_id = json.loads(messages[-1].content[0].text)["job_id"]
            if timing != "delegated":
                return faux_assistant_message("Work in progress")
            call = faux_tool_call("yield_for_jobs", {})
        elif approval and turn == 3:
            assert messages[-1].content[0].text == "use the alternate destination"
            assert messages[-1].metadata["steer_id"] and not messages[-1].metadata.get("synthetic")
            call = faux_tool_call("ops__consume", {"value": "alternate"})
        elif turn == (4 if approval else 3):
            assert messages[-1].metadata["synthetic_source"] == "tool_job"
            assert "steer_id" not in messages[-1].metadata
            if timing == "between":
                assert messages[-2].content[0].text == "also report timing"
                assert messages[-2].metadata["steer_id"]
            if timing == "deny":
                assert "tool_job.failed" in messages[-1].content[0].text
                return faux_assistant_message("Rejected")
            assert "tool_job.ready" in messages[-1].content[0].text
            assert job_id in messages[-1].content[0].text
            call = faux_tool_call("read_tool_job", {"job_id": job_id})
        else:
            assert nonce in messages[-1].content[0].text
            return faux_assistant_message("Done " + nonce)
        return faux_assistant_message(call, stop_reason="tool_use")

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="worker")
        faux.set_responses([respond] * 5)
        return faux

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    lease = await claim(session_factory, attempt)
    async with session_factory() as db:
        original = await db.get(ExecutionAttempt, attempt)
        assert original
        tasks = select(AgentTask).filter_by(conversation_id=original.conversation_id)
        ids = {t.id for t in await db.scalars(tasks)}
        assert original.task_id in ids and len(ids) == (
            2 if timing == "delegated" or approval else 1
        )

    async def complete() -> None:
        async with session_factory.begin() as db:
            row = await db.get(ToolJob, job_id)
            assert row and row.state == "tracking"
            row.next_check_at = datetime.now(UTC)
        backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
        async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:
            assert await observe_one(backend, http, redis, job_id=job_id)

    async def steer_then_answer() -> None:
        member, ws, _ = four_layer_admin_and_member[1]
        path = f"/api/v1/ws/{ws}/conversations/{original.conversation_id}"
        body = {
            "run_id": original.run_id,
            "steer_id": uuid4().hex,
            "content": "use the alternate destination",
        }
        for _ in range(2):
            sent = await member.post(path + "/steer", json=body)
            assert sent.status_code == 202, sent.text
        await step.execute_step(await claim(session_factory, attempt))
        assert calls == ["begin"] and turn == 3
        snapshot = (await member.get(path + "/bootstrap")).json()
        (question,) = snapshot["pending_approvals"]
        assert "alternate" in question["payload"]["questions"][0]["prompt"]
        async with session_factory() as db:
            job = await db.get(ToolJob, job_id)
            assert job and job.state == "tracking"
            steering = await db.scalar(select(SteeringMessage).filter_by(run_id=original.run_id))
            assert steering and steering.state == "injected"
        await complete()
        snapshot = (await member.get(path + "/bootstrap")).json()
        assert snapshot["pending_approvals"] == [question]
        assert (await member.post(path + "/steer", json=body)).status_code == 409
        async with session_factory() as db:
            event = await db.scalar(select(ToolJobEvent).filter_by(job_id=job_id))
            assert event and event.delivery_state == "pending"
            paused = await db.get(ExecutionAttempt, attempt)
            assert paused and paused.status == "waiting" and not paused.wait_kind
            assert not await ExecutionAttemptRepository(db).reserve(paused.queue)
        url = f"{path}/approvals/{question['approval_id']}/answers"
        answer = {key: question[key] for key in ("question_id", "attempt_id", "version")}
        answer["answers"] = {question["payload"]["questions"][0]["key"]: timing}
        answer["answer_id"] = uuid4().hex
        accepted = await member.post(url, json=answer)
        assert accepted.is_success, accepted.text

    if timing == "between":
        # Hold the real Worker after CubeLoop commits, before the waiting transaction.
        prompt = step._prompt
        checkpoint = asyncio.Event()
        release = asyncio.Event()

        async def barrier(*args: Any, **kwargs: Any) -> Any:
            result = await prompt(*args, **kwargs)
            checkpoint.set()
            await release.wait()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(step, "_prompt", barrier)
            async with asyncio.TaskGroup() as group:
                group.create_task(step.execute_step(lease))
                await asyncio.wait_for(checkpoint.wait(), timeout=20)
                async with shared_checkpointer() as cp:
                    assert await cp.load_host_wait(original.session_id, original.run_id)
                member, ws, _ = four_layer_admin_and_member[1]
                path = f"/api/v1/ws/{ws}/conversations/{original.conversation_id}/steer"
                sent = await member.post(
                    path,
                    json={
                        "run_id": original.run_id,
                        "steer_id": uuid4().hex,
                        "content": "also report timing",
                    },
                )
                assert sent.status_code == 202, sent.text
                await complete()
                release.set()
    else:
        await step.execute_step(lease)
        async with session_factory() as db:
            waiting = await db.get(ExecutionAttempt, attempt)
            assert waiting and waiting.status == "waiting" and waiting.lease_until is None
        if timing == "after":
            member, ws, _ = four_layer_admin_and_member[1]
            path = f"/api/v1/ws/{ws}/conversations/{original.conversation_id}/messages"
            for recipient in (
                {"recipient_instance_id": original.instance_id},
                {"agent_id": original.agent_id, "instance_policy": "new"},
            ):
                sent = await member.post(
                    path,
                    json={
                        "content": "another request",
                        "client_message_id": uuid4().hex,
                        **recipient,
                    },
                )
                assert sent.is_success, sent.text
                ids.add(sent.json()["task_id"])
                async with session_factory.begin() as db:
                    other = await db.get(ExecutionAttempt, sent.json()["attempt_id"])
                    assert other
                    other.queue = original.queue
            async with session_factory.begin() as db:
                capacity = ExecutionAttemptRepository(db, queue_limit=1, workspace_limit=1)
                free = await capacity.reserve(original.queue)
                assert free and free.attempt_id == other.id
                assert await capacity.claim(free)
        if approval:
            await steer_then_answer()
        else:
            await complete()

    assert turn == (3 if approval else 2)
    async with session_factory.begin() as db:
        queued = await db.get(ExecutionAttempt, attempt)
        assert queued and queued.status == "queued"
        repo = ExecutionAttemptRepository(db)
        assert not await repo.renew(lease)
        command = await repo.reserve(queued.queue)
        assert command and command.attempt_id == attempt

    async def compete() -> ExecutionLease | None:
        async with session_factory.begin() as db:
            return await ExecutionAttemptRepository(db).claim(command)

    winners = [winner for winner in await asyncio.gather(compete(), compete()) if winner]
    assert len(winners) == 1 and winners[0].epoch == lease.epoch + (2 if approval else 1)
    await step.execute_step(winners[0])
    assert calls == ["begin", "progress"] + (["consume"] if timing == "approve" else [])
    assert turn == (5 if timing == "approve" else 4)
    if approval or timing == "between":
        async with shared_checkpointer() as cp:
            history = await cp.load(original.session_id)
            assert history
            assert sum("steer_id" in m.metadata for m in history.messages) == 1
            assert (
                sum(m.metadata.get("synthetic_source") == "tool_job" for m in history.messages) == 1
            )
    async with session_factory() as db:
        done = await db.get(ExecutionAttempt, attempt)
        assert done and done.status == "completed" and done.run_id == original.run_id
        assert done.task_id == original.task_id and done.session_id == original.session_id
        assert {t.id for t in await db.scalars(tasks)} == ids
        event = (await db.execute(select(ToolJobEvent).filter_by(job_id=job_id))).scalar_one()
        assert event.delivery_state == "delivered"
