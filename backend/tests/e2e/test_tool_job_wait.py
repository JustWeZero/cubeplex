"""Resume only the caller, including when the result wins the wait registration race."""

import asyncio
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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
from cubeplex.services import tool_job_monitor
from cubeplex.services.tool_job_monitor import observe_one
from cubeplex.workers import step
from cubeplex.workers.job_inputs import notification
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_supervisor_delivery import Clients, Sessions, claim
from tests.e2e.test_tool_jobs import setup_worker


@pytest.mark.parametrize(
    "timing",
    [
        "after",
        "drain",
        "callback",
        "callback_hint",
        "callback_lost",
        "callback_race",
        "between",
        "delegated",
        "orphan",
        "autonomous",
        "committed",
        "budget",
        "approve",
        "deny",
    ],
)
async def test_worker_wait(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
    timing: str,
) -> None:
    approval = timing in ("approve", "deny")
    attempt, actor, _, descriptor, connector_id = await setup_worker(
        four_layer_admin_and_member,
        session_factory,
        monkeypatch,
        model,
        False,
        delegated=timing == "delegated",
        autonomous=approval,
    )
    secret = uuid4().hex
    if timing.startswith("callback"):
        policy = {
            "connector_id": connector_id,
            "secret": secret,
            "authoritative": timing != "callback_hint",
        }
        other_policy = {**policy, "connector_id": "another", "secret": uuid4().hex}
        monkeypatch.setitem(config.tool_jobs, "callbacks", [policy, other_policy])
    submitted = []
    calls: list[str] = []
    nonce = uuid4().hex
    job_id = ""
    turn = 0

    async def remote(name: str, args: dict[str, Any]) -> Any:
        if name == "progress":
            assert args == {"key": "original"}
        if name == "begin" and timing == "callback_hint":
            body = json.dumps(
                {
                    "job_id": submitted[0],
                    "remote_id": "original",
                    "connector_id": connector_id,
                    "event_id": 1,
                    "timestamp": int(datetime.now(UTC).timestamp()),
                }
            ).encode()
            signature = hmac.digest(secret.encode(), body, "sha256").hex()
            response = await four_layer_admin_and_member[1][0].post(
                "/api/v1/tool-jobs/callback",
                content=body,
                headers={"X-Cubeplex-Signature": signature},
            )
            assert response.status_code == 425 and response.headers["Retry-After"] == "1"
        calls.append(name)
        phase = "failed" if timing == "deny" else "done"
        data = {"ticket": "original"} if name == "begin" else {"phase": phase, "data": nonce}
        return SimpleNamespace(structured_content=data, content=[])

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        submitted.append(kwargs["headers"].get("X-Cubeplex-Job-Id"))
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
        elif timing == "drain" and turn == 5:
            assert "submissions_disabled" in messages[-1].content[0].text
            call = faux_tool_call("ops__consume", {"value": nonce})
        elif timing == "drain" and turn == 6:
            return faux_assistant_message("Done " + nonce)
        elif turn == (4 if approval else 3):
            assert messages[-1].metadata["synthetic_source"] == "tool_job"
            assert "steer_id" not in messages[-1].metadata
            if timing in {"between", "committed"}:
                assert messages[-2].content[0].text == "also report timing"
                assert messages[-2].metadata["steer_id"]
            if timing == "deny":
                assert "tool_job.failed" in messages[-1].content[0].text
            else:
                assert "tool_job.ready" in messages[-1].content[0].text
            assert job_id in messages[-1].content[0].text
            call = faux_tool_call("read_tool_job", {"job_id": job_id})
        elif timing == "drain" and turn == 4:
            assert nonce in messages[-1].content[0].text
            call = faux_tool_call("start_tool_job", descriptor)
        else:
            if timing == "deny":
                assert json.loads(messages[-1].content[0].text)["reason"] == "failed"
                return faux_assistant_message("Rejected")
            assert nonce in messages[-1].content[0].text
            return faux_assistant_message("Done " + nonce)
        return faux_assistant_message(call, stop_reason="tool_use")

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="worker")
        faux.set_responses([respond] * 6)
        return faux

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    if timing == "autonomous":
        async with session_factory.begin() as db:
            worker = await db.get(ExecutionAttempt, attempt)
            assert worker
            worker.intent = {
                **worker.intent,
                "autonomous": True,
                "intervals": [["running", 0, 120]],
            }
    lease = await claim(session_factory, attempt)
    async with session_factory() as db:
        original = await db.get(ExecutionAttempt, attempt)
        assert original
        tasks = select(AgentTask).filter_by(conversation_id=original.conversation_id)
        ids = {t.id for t in await db.scalars(tasks)}
        assert original.task_id in ids and len(ids) == (
            2 if timing == "delegated" or approval else 1
        )

    async def callback() -> None:
        monkeypatch.setitem(config.tool_jobs, "enabled", False)
        client = four_layer_admin_and_member[1][0]
        path = "/api/v1/tool-jobs/callback"
        now = datetime.now(UTC)
        payload = {
            "connector_id": connector_id,
            "job_id": job_id,
            "remote_id": "original",
            "event_id": 1,
            "timestamp": int(now.timestamp()),
            "observation": {"phase": "done", "data": nonce},
        }

        async def send(key: str = secret, **changes: Any) -> int:
            body = json.dumps({**payload, **changes}).encode()
            signature = hmac.digest(key.encode(), body, "sha256").hex()
            response = await client.post(
                path, content=body, headers={"X-Cubeplex-Signature": signature}
            )
            return response.status_code

        assert await send("forged") == 403
        assert await send(timestamp=int(now.timestamp()) - 301) == 403
        assert await send(other_policy["secret"], connector_id="another") == 403
        assert await send(remote_id="other") == 403
        assert await send(url="https://other.invalid") == 403
        assert submitted == [job_id]
        async with session_factory() as db:
            job = await db.get(ToolJob, job_id)
            assert job and job.next_check_at
            if timing == "callback_hint":
                assert job.next_check_at <= now
            else:
                assert job.next_check_at > now + timedelta(minutes=1)
        fallback = job.next_check_at
        backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
        async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:
            if timing == "callback_lost":
                assert await observe_one(
                    backend, http, redis, job_id=job_id, clock=lambda: fallback
                )
                return
            poll = None
            if timing == "callback_race":
                poll = await tool_job_monitor.claim(job.next_check_at, job_id=job_id)
                assert poll
            assert await asyncio.gather(send(), send()) == [204, 204]
            if poll:
                assert not await tool_job_monitor.record(poll, "failed", None, datetime.now(UTC))
            if timing == "callback_hint":
                async with session_factory() as db:
                    waiting_job = await db.get(ToolJob, job_id)
                    assert waiting_job and waiting_job.state == "tracking"
                assert await observe_one(backend, http, redis, job_id=job_id)

    async def complete() -> None:
        if timing.startswith("callback"):
            return await callback()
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

    async def add_instruction() -> None:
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

    orphan = timing in {"orphan", "autonomous"}
    if timing == "between" or orphan:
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
                owner = group.create_task(step.execute_step(lease))
                await asyncio.wait_for(checkpoint.wait(), timeout=20)
                async with shared_checkpointer() as cp:
                    assert await cp.load_host_wait(original.session_id, original.run_id)
                if timing == "between":
                    await add_instruction()
                if timing != "orphan":
                    await complete()
                if orphan:
                    owner.cancel()
                release.set()
    else:
        await step.execute_step(lease)
        async with session_factory() as db:
            waiting = await db.get(ExecutionAttempt, attempt)
            assert waiting and waiting.status == "waiting" and waiting.lease_until is None
        if timing == "delegated":
            member, ws, _ = four_layer_admin_and_member[1]
            detail = f"/api/v1/ws/{ws}/tasks/{original.task_id}"
            path = f"/api/v1/ws/{ws}/conversations/{original.conversation_id}/bootstrap"
            snapshot = (await member.get(path)).json()
            assert not snapshot["pending_approvals"]
            assert not any(t.get("pending_actions") for t in snapshot["tasks"])
            card = next(t for t in snapshot["tasks"] if t["attempt_id"] == attempt)
            assert card["wait_kind"] == "tool_jobs"
            assert card["active_job_count"] == 1 and card["ready_job_count"] == 0
            assert card["jobs"] == (await member.get(detail)).json()["jobs"]
            assert card["jobs"][0]["job_id"] == job_id
            assert card["jobs"][0]["accepted_at"]
            assert "original" not in json.dumps(card["jobs"])
            from cubeplex.auth.dependencies import request_context
            from cubeplex.models import User
            from cubeplex.streams.conversation_view import ConversationView

            async with session_factory.begin() as db:
                user = await db.get(User, actor)
                job = await db.get(ToolJob, job_id)
                assert job and user
                job.next_check_at = datetime.now(UTC)
                view = ConversationView(
                    original.conversation_id, await request_context(ws, user, db)
                )
            unchanged = await tool_job_monitor.claim(datetime.now(UTC), job_id=job_id)
            assert unchanged
            assert not await tool_job_monitor.record(unchanged, "tracking", None, datetime.now(UTC))
            assert (await member.get(path)).json()["cursor"] == snapshot["cursor"]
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
        if timing == "budget":
            async with session_factory.begin() as db:
                spent = await db.get(ExecutionAttempt, attempt)
                assert spent
                spent.remaining_active_ms = 0
        if timing == "drain":
            monkeypatch.setitem(config.tool_jobs, "enabled", False)
            assert waiting.queue.startswith("host.")
            from cubeplex.workers.monitor import job_inventory

            async with session_factory.begin() as db:
                job = await db.get(ToolJob, job_id)
                assert job
                now = datetime.now(UTC)
                job.lease_until = now - timedelta(seconds=1)
                await db.flush()
                report = await job_inventory(db, now)
                assert any(r["job_id"] == job_id and r["monitor_expired"] for r in report)
                job.state = "needs_review"
                await db.flush()
                report = await job_inventory(db, now)
                assert any(r["job_id"] == job_id and r["manual_review"] for r in report)
                job.state = "tracking"
        if approval:
            await steer_then_answer()
        else:
            await complete()

    if timing == "delegated":
        ready = (await member.get(detail)).json()
        assert ready["ready_job_count"] == 1 and ready["active_job_count"] == 0
        assert ready["wait_kind"] is None and nonce not in json.dumps(ready["jobs"])
        stream = view.stream(int(snapshot["cursor"]))
        try:
            frame = await anext(stream)
            payload = json.loads(frame.split("data: ")[1])
            assert payload["data"]["jobs"] == ready["jobs"]
            assert payload["data"]["ready_job_count"] == 1
        finally:
            await stream.aclose()
    if timing == "committed":
        await add_instruction()
    now = datetime.now(UTC) + (timedelta(days=2) if orphan else timedelta())
    if timing == "callback_lost":
        # The monitor requeued the Worker at the simulated fallback time.
        now += timedelta(minutes=5)
    if orphan or timing == "budget":
        async with session_factory.begin() as db:
            repo = ExecutionAttemptRepository(db, clock=lambda: now)
            await repo._recover(original.queue, now)
            recovered = await db.get(ExecutionAttempt, attempt)
            assert recovered
            if timing == "budget":
                assert recovered.status == "failed"
                assert recovered.intent["pause_reason"] == "execution_timeout"
                assert not await repo.reserve(original.queue)
                member, ws, _ = four_layer_admin_and_member[1]
                result = await member.get(f"/api/v1/ws/{ws}/tasks/{original.task_id}")
                assert result.json()["pause_reason"] == "execution_timeout"
                return
            assert recovered.status == ("waiting" if timing == "orphan" else "queued")
            assert recovered.remaining_active_ms and recovered.remaining_active_ms > 0
    if timing == "orphan":
        # Neither the old Worker nor the old poller is around to receive a Redis hint.
        backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
        async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:
            assert await observe_one(backend, http, redis, job_id=job_id, clock=lambda: now)
    assert turn == (3 if approval else 2)
    async with session_factory.begin() as db:
        queued = await db.get(ExecutionAttempt, attempt)
        assert queued and queued.status == "queued"
        if timing == "drain":
            report = await job_inventory(db, now)
            assert any(r["job_id"] == job_id and r["resume_pending"] for r in report)
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        assert not await repo.renew(lease)
        broker = config.get("multi_agent.broker_url")
        if timing == "callback" and broker:
            from base64 import b64decode

            from cubeplex.repositories.execution_attempt import DispatchCommand
            from cubeplex.services.execution_dispatch import dispatch_one

            assert queued.queue == "host." + original.queue
            await db.commit()
            assert await dispatch_one(original.queue)
            async with Redis.from_url(broker) as transport:
                prefix = f"{config.redis.key_prefix}:broker:"
                assert not await transport.llen(prefix + original.queue)
                message = await transport.rpop(prefix + queued.queue)
                assert message
                _, kwargs, _ = json.loads(b64decode(json.loads(message)["body"]))
                command = DispatchCommand(**kwargs)
        else:
            command = await repo.reserve(queued.queue)
        assert command and command.attempt_id == attempt

        if timing == "drain":
            from dataclasses import replace

            from cubeplex.models.execution_attempt import ExecutionDispatch

            dispatch = await db.get(ExecutionDispatch, command.dispatch_id)
            assert dispatch
            assert command.expected_generation != dispatch.expected_generation
            legacy = replace(command, expected_generation=dispatch.expected_generation)
            assert await repo.claim(legacy) is None

    async def compete() -> ExecutionLease | None:
        async with session_factory.begin() as db:
            return await ExecutionAttemptRepository(db, clock=lambda: now).claim(command)

    winners = [winner for winner in await asyncio.gather(compete(), compete()) if winner]
    assert len(winners) == 1 and winners[0].epoch == lease.epoch + (2 if approval else 1)
    winner = winners[0]
    async with session_factory() as db:
        running = await db.get(ExecutionAttempt, attempt)
        assert running and running.remaining_active_ms
        restored = (running.deadline - now).total_seconds()
        if not approval:
            assert abs(restored - running.remaining_active_ms / 1000) < 0.01
        if timing == "autonomous":
            assert 750 < restored <= 780
        if timing == "committed":
            event = (await db.execute(select(ToolJobEvent).filter_by(job_id=job_id))).scalar_one()
            assert running.wait_version and running.checkpoint_token
            inputs = step.WorkerInputs(winner, running)
            (row,) = await inputs.claim_steering(db, running, actor)
            await db.commit()
            # Lose the process after the real resume transaction, before InputCommitted.
            async with shared_checkpointer() as cp:
                await cp.resume_host_wait(
                    running.session_id,
                    running.run_id,
                    running.wait_version,
                    running.checkpoint_token,
                    [
                        step.steering_input(row).to_message(running.run_id),
                        notification(event).to_message(running.run_id),
                    ],
                )
    if timing == "committed":
        now += timedelta(seconds=61)
        async with session_factory.begin() as db:
            repo = ExecutionAttemptRepository(db, clock=lambda: now)
            redelivery = await repo.reserve(original.queue)
            assert redelivery
            replacement = await repo.claim(redelivery)
            assert replacement and not await repo.renew(winner)
            acknowledged = await db.get(ToolJobEvent, event.id)
            assert acknowledged and acknowledged.delivery_state == "delivered"
            injected = await db.get(SteeringMessage, row.id)
            assert injected and injected.state == "injected"
            winner = replacement
    await step.execute_step(winner)
    if timing in {"callback", "callback_race"}:
        assert calls == ["begin"]
    else:
        assert calls == ["begin", "progress"] + (
            ["consume"] if timing in ("approve", "drain") else []
        )
    assert turn == (5 if approval else 6 if timing == "drain" else 4)
    async with session_factory() as db:
        done = await db.get(ExecutionAttempt, attempt)
        assert done and done.status == "completed" and done.run_id == original.run_id
        assert done.task_id == original.task_id and done.session_id == original.session_id
        assert {t.id for t in await db.scalars(tasks)} == ids
        event = (await db.execute(select(ToolJobEvent).filter_by(job_id=job_id))).scalar_one()
        assert event.delivery_state == "delivered"
        if timing == "drain":
            report = await job_inventory(db, datetime.now(UTC))
            assert not any(r["job_id"] == job_id for r in report)
        if timing == "delegated":
            assert event.observed_at and event.requeued_at and event.injected_at
            assert event.next_decision_at and event.result_read_at
            assert event.observed_at <= event.requeued_at <= event.injected_at
            assert event.injected_at <= event.next_decision_at <= event.result_read_at
            from cubeplex.models.mcp import MCPConnector

            connector = await db.get(MCPConnector, connector_id)
            assert connector
            connector.tools_cache = []
            await db.commit()
            hidden = (await member.get(detail)).json()
            assert hidden["jobs"] == [] and hidden["ready_job_count"] == 0
        async with shared_checkpointer() as cp:
            data = await cp.load(done.session_id)
            assert data and sum(m.metadata.get("input_id") == event.id for m in data.messages) == 1
            if approval or timing in {"between", "committed"}:
                assert sum("steer_id" in m.metadata for m in data.messages) == 1


async def test_only_due_job_expires(
    admin_client_with_user_id: tuple[httpx.AsyncClient, str, str],
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
) -> None:
    attempt, _, _, descriptor, _ = await setup_worker(
        four_layer_admin_and_member, session_factory, monkeypatch, model, False
    )
    calls: list[str] = []

    async def remote(name: str, args: dict[str, Any]) -> Any:
        calls.append(name)
        return SimpleNamespace(structured_content={"ticket": args["source"]}, content=[])

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="worker")
        other = {**descriptor, "submit": {**descriptor["submit"], "args": {"source": "B"}}}
        faux.set_responses(
            [
                faux_assistant_message(
                    [
                        faux_tool_call("start_tool_job", descriptor),
                        faux_tool_call("start_tool_job", other),
                    ],
                    stop_reason="tool_use",
                ),
                faux_assistant_message("Waiting for results"),
            ]
        )
        return faux

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    await step.execute_step(await claim(session_factory, attempt))
    assert calls == ["begin", "begin"]
    async with session_factory.begin() as db:
        waiting = await db.get(ExecutionAttempt, attempt)
        assert waiting and waiting.status == "waiting"
        jobs = select(ToolJob).filter_by(attempt_id=attempt)
        first, second = (await db.scalars(jobs)).all()
        now = datetime.now(UTC)
        from cubeplex.models import ConversationExecutionAdmission
        from cubeplex.repositories.tool_job import ToolJobRepository

        admission = await db.get(ConversationExecutionAdmission, waiting.admission_id)
        assert admission
        assert waiting.workspace_id != admin_client_with_user_id[1]
        async with db.begin_nested() as savepoint:
            event = ToolJobEvent(
                org_id=first.org_id,
                workspace_id=admin_client_with_user_id[1],
                attempt_id=attempt,
                job_id=first.id,
                revision=first.revision,
                state="ready",
            )
            db.add(event)
            assert not await ExecutionAttemptRepository(db).wake_jobs(waiting, admission)
            await ToolJobRepository(db, waiting, admission.actor_user_id).stop_all(now)
            await db.refresh(event)
            assert event.delivery_state == "pending"
            await savepoint.rollback()
        await db.refresh(first)
        await db.refresh(second)
        await db.refresh(waiting)
        first.next_check_at = now
        first.deadline_at = waiting.deadline = now + timedelta(seconds=10)
    late = await tool_job_monitor.claim(now, job_id=first.id)
    assert late
    now += timedelta(seconds=11)
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        command = await repo.reserve(waiting.queue)
        assert command and command.attempt_id == attempt
        assert not await repo.reserve(waiting.queue)
    assert not await tool_job_monitor.record(late, "ready", None, now)
    async with session_factory() as db:
        states = {row.id: row.state for row in await db.scalars(jobs)}
        assert states == {first.id: "expired", second.id: "tracking"}
        event = (await db.execute(select(ToolJobEvent).filter_by(attempt_id=attempt))).scalar_one()
        assert event.job_id == first.id and event.state == "expired"
