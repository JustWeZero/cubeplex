"""An independent worker owns the run from delivery through checkpoint commit."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from cubeplex.config import config
from cubeplex.models import ConversationEvent, ConversationExecutionAdmission
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from tests.e2e.conftest import create_worker_conversation


@pytest.mark.parametrize(
    "mode", ["normal", "cancel", "ask", "pause_cancel", "steer", "delegate", "files", "wake"]
)
async def test_worker_checkpoint(
    mode: str,
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not config.get("multi_agent.broker_url"):
        pytest.skip("needs isolated multi_agent.broker_url")
    from cubeplex.workers.celery_app import app

    client, workspace = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [workspace])
    base = f"/api/v1/ws/{workspace}/conversations"
    cid = (await create_worker_conversation(client, base)).json()["id"]
    path = f"{base}/{cid}"
    response = await client.post(
        f"{path}/messages",
        json={"content": "hello", "agent_id": "supervisor", "client_message_id": cid},
    )
    assert response.status_code == 200, response.text
    queue = uuid4().hex
    async with session_factory.begin() as db:
        attempt = await db.scalar(
            select(ExecutionAttempt).where(
                col(ExecutionAttempt.run_id) == response.json()["run_id"]
            )
        )
        assert attempt
        attempt.queue = queue
        command = await ExecutionAttemptRepository(db).reserve(queue)
        assert command

    async def deliver(mode: str) -> dict[str, Any]:
        worker = subprocess.Popen(
            [sys.executable, "-m", "tests.e2e.worker_process"],
            env={**os.environ, "TEST_QUEUE": queue, "MODE": mode, "TEST_WS": workspace},
        )
        try:
            for _ in range(2):
                await asyncio.to_thread(
                    app.send_task,
                    "cubeplex.run_step",
                    kwargs=asdict(command),
                    queue=queue,
                    ignore_result=True,
                )
            stopped = False
            async with asyncio.timeout(20):
                while True:
                    snapshot = (await client.get(f"{path}/bootstrap")).json()
                    status = next(
                        t["status"]
                        for t in snapshot["tasks"]
                        if t["attempt_id"] == command.attempt_id
                    )
                    if mode == "steer" and status == "running" and not stopped:
                        from redis.asyncio import Redis

                        from cubeplex.models.steering_message import SteeringMessage

                        reply = await client.post(
                            f"{path}/steer",
                            json={
                                "run_id": response.json()["run_id"],
                                "steer_id": queue,
                                "content": "focus now",
                            },
                        )
                        assert reply.status_code == 202, reply.text
                        while True:
                            async with session_factory() as db:
                                row = await db.scalar(
                                    select(SteeringMessage).where(
                                        col(SteeringMessage.client_steer_id) == queue
                                    )
                                )
                                if row and row.delivery_owner:
                                    break
                            await asyncio.sleep(0.1)
                        async with Redis.from_url(config.get("redis.url")) as redis:
                            await redis.rpush(queue, "go")
                            await redis.expire(queue, 30)
                        stopped = True
                    if mode == "cancel" and status == "running" and not stopped:
                        reply = await client.post(
                            f"{path}/cancel", json={"run_id": response.json()["run_id"]}
                        )
                        assert reply.status_code == 202
                        stopped = True
                    if status not in ("queued", "running") or worker.poll() is not None:
                        break
                    await asyncio.sleep(0.2)
            return snapshot
        finally:
            if worker.poll() is None:
                worker.terminate()
            await asyncio.to_thread(worker.wait, 10)

    snapshot = await deliver("ask" if mode == "pause_cancel" else mode)
    if mode == "pause_cancel":
        assert snapshot["pending_approvals"]
        reply = await client.post(f"{path}/cancel", json={"run_id": response.json()["run_id"]})
        assert reply.status_code == 202
        snapshot = (await client.get(f"{path}/bootstrap")).json()
        assert not snapshot["pending_approvals"]
        assert snapshot["roots"][0]["status"] == "cancelled"
        return
    if mode == "cancel":
        assert snapshot["roots"][0]["status"] == "cancelled"
        return
    if mode == "ask":
        assert snapshot["roots"][0]["status"] == "waiting"
        (approval,) = snapshot["pending_approvals"]
        assert approval["payload"]["kind"] == "ask"
        assert approval["payload"]["questions"][0]["key"] == "choice"
        answer = {
            "attempt_id": approval["attempt_id"],
            "question_id": approval["question_id"],
            "version": approval["version"],
            "answer_id": uuid4().hex,
            "answers": {"choice": "yes"},
        }
        url = f"{path}/approvals/{approval['approval_id']}/answers"
        assert (await client.post(url, json={**answer, "version": 99})).status_code == 409
        for _ in range(2):
            result = await client.post(url, json=answer)
            assert result.status_code == 202, result.text
            assert result.json() == {"run_id": approval["run_id"], "status": "queued"}
        assert (
            await client.post(url, json={**answer, "answers": {"choice": "no"}})
        ).status_code == 409
        async with session_factory.begin() as db:
            command = await ExecutionAttemptRepository(db).reserve(queue)
            assert command
        snapshot = await deliver("resume")
        assert not snapshot["pending_approvals"]
        assert snapshot["roots"][0]["run_id"] == response.json()["run_id"]
        assert "yes" in str(snapshot["messages"])
    assert snapshot["roots"][0]["status"] == "completed"
    assert snapshot["messages"][-1]["content"][0]["text"] == "worker reply"
    if mode == "steer":
        from cubeplex.models.steering_message import SteeringMessage

        async with session_factory() as db:
            state = await db.scalar(
                select(col(SteeringMessage.state)).where(
                    col(SteeringMessage.client_steer_id) == queue
                )
            )
            assert state == "injected"
    if mode == "delegate":
        parent, child = snapshot["tasks"]
        assert child["parent_task_id"] == parent["task_id"]
        assert child["status"] == "queued"
        assert child["instance_id"] != parent["instance_id"]
    if mode in {"normal", "files"}:
        api = f"/api/v1/ws/{workspace}"
        task = snapshot["tasks"][0]
        ref = task["result_ref"]
        result = (await client.get(f"{api}/results/{ref}")).json()
        assert result["data"] == "worker reply"
        assert result["producer"]["attempt_id"] == task["attempt_id"]
        async with session_factory() as db:
            events = await db.scalars(
                select(ConversationEvent).where(
                    col(ConversationEvent.attempt_id) == task["attempt_id"],
                    col(ConversationEvent.event_type) == "task_updated",
                )
            )
            assert [e.data["result"] for e in events if e.data.get("result_ref") == ref] == [result]
        if mode == "files":
            first, second = result["artifacts"]
            file = first["file_id"]
            assert second == {"file_id": file, "version": 2}
            for version, expected in [(1, b"one"), (2, b"two")]:
                download = await client.get(f"{api}/managed-files/{file}/versions/{version}")
                assert download.content == expected
            operations = (await client.get(f"{api}/file-operations?file_id={file}")).json()
            assert [op["outcome"] for op in operations] == ["success", "conflict", "success"]
            assert (
                operations
                == (await client.get(f"{api}/file-operations?task_id={task['task_id']}")).json()
            )
    if mode == "wake":
        original = snapshot["tasks"][0]
        producer = (
            await client.post(
                f"{path}/messages",
                json={
                    "content": "source",
                    "instance_policy": "new",
                    "client_message_id": uuid4().hex,
                },
            )
        ).json()
        endpoint = f"/api/v1/ws/{workspace}/tasks/{producer['task_id']}/request"
        for _ in range(2):
            assert (
                await client.post(
                    endpoint,
                    json={
                        "client_message_id": "request",
                        "content": "inspect receipt",
                        "recipient_task_id": original["task_id"],
                    },
                )
            ).status_code == 200
        snapshot = (await client.get(f"{path}/bootstrap")).json()
        (wake,) = [t for t in snapshot["tasks"] if t["follows"] == original["task_id"]]
        async with session_factory.begin() as db:
            item = await db.get(ExecutionAttempt, wake["attempt_id"])
            assert item
            item.queue = queue
            command = await ExecutionAttemptRepository(db).reserve(queue)
            assert command
        snapshot = await deliver("read_inbox")
        by_id = {t["task_id"]: t for t in snapshot["tasks"]}
        assert by_id[wake["task_id"]]["result"] == "receipt reviewed"
        assert by_id[original["task_id"]] == original
        assert len(by_id) == 3
    if mode == "normal":
        assert [m["content"][0]["text"] for m in snapshot["messages"]] == ["hello", "worker reply"]

        # Simulate loss after CubeLoop committed but before the business transaction.
        async with session_factory.begin() as db:
            record = await db.get(ExecutionAttempt, command.attempt_id)
            assert record
            admission = await db.get(ConversationExecutionAdmission, record.admission_id)
            assert admission
            record.status = "running"
            record.lease_until = datetime.now(UTC)
            admission.run_finished_at = admission.run_terminal_at = (
                admission.run_terminal_status
            ) = None
            assert await ExecutionAttemptRepository(db).reserve(queue) is None
            assert record.status == "completed"

        task_id = response.json()["task_id"]
        task_url = f"/api/v1/ws/{workspace}/tasks"
        output = (await client.get(f"{task_url}/{task_id}")).json()
        assert output["result_ref"] == ref
        assert output["result"] == "worker reply"
        follow = (
            await client.post(
                f"{path}/messages",
                json={
                    "content": "inspect result",
                    "client_message_id": uuid4().hex,
                    "recipient_instance_id": response.json()["instance_id"],
                    "instance_policy": "reuse",
                    "task_id": task_id,
                    "goal_revision": 1,
                },
            )
        ).json()
        assert follow["task_id"] != task_id
        follower = f"{task_url}/{follow['task_id']}"
        assert (
            await client.post(
                f"{follower}/subscribe", json={"source_task_id": task_id, "topic": "result"}
            )
        ).status_code == 200
        assert [
            json.loads(m["content"])["result_ref"]
            for m in (await client.get(f"{follower}/messages")).json()
        ] == [ref]


async def test_reverse_approvals_after_worker_restart(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not config.get("multi_agent.broker_url"):
        pytest.skip("needs isolated multi_agent.broker_url")
    from cubeplex.workers.celery_app import app

    client, workspace = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [workspace])
    base = f"/api/v1/ws/{workspace}/conversations"
    cid = (await create_worker_conversation(client, base)).json()["id"]
    path = f"{base}/{cid}"
    queue = uuid4().hex
    ids = []
    for label in ("A", "B"):
        response = await client.post(
            f"{path}/messages",
            json={
                "client_message_id": cid + label,
                "content": label,
                "instance_policy": "new",
            },
        )
        assert response.status_code == 200, response.text
        ids.append(response.json()["attempt_id"])
        async with session_factory.begin() as db:
            attempt = await db.get(ExecutionAttempt, ids[-1])
            assert attempt
            attempt.queue = queue
    a, b = ids

    async def advance(expected: set[str], state: str) -> dict[str, Any]:
        async with session_factory.begin() as db:
            repo = ExecutionAttemptRepository(db)
            commands = [await repo.reserve(queue) for _ in expected]
            assert {cmd.attempt_id for cmd in commands if cmd} == expected
            assert await repo.reserve(queue) is None
        worker = subprocess.Popen(
            [sys.executable, "-m", "tests.e2e.worker_process"],
            env={
                **os.environ,
                "TEST_QUEUE": queue,
                "TEST_WS": workspace,
                "MODE": "ask" if state == "waiting" else "resume",
            },
        )
        try:
            for command in commands:
                assert command
                await asyncio.to_thread(
                    app.send_task,
                    "cubeplex.run_step",
                    kwargs=asdict(command),
                    queue=queue,
                    ignore_result=True,
                )
            async with asyncio.timeout(30):
                while True:
                    snapshot = (await client.get(f"{path}/bootstrap")).json()
                    statuses = {t["attempt_id"]: t["status"] for t in snapshot["tasks"]}
                    if all(statuses.get(key) == state for key in expected):
                        return dict(snapshot)
                    assert worker.poll() is None and "failed" not in statuses.values(), statuses
                    await asyncio.sleep(0.2)
        finally:
            if worker.poll() is None:
                worker.terminate()
            await asyncio.to_thread(worker.wait, 10)

    await advance({a, b}, "waiting")
    restored = (await client.get(f"{path}/bootstrap")).json()
    questions = {q["attempt_id"]: q for q in restored["pending_approvals"]}
    assert set(questions) == {a, b}
    assert questions[a]["session_id"] != questions[b]["session_id"]
    for key, other in ((b, a), (a, b)):
        q = questions[key]
        url = f"{path}/approvals/{q['approval_id']}/answers"
        answer = {
            "attempt_id": key,
            "question_id": q["question_id"],
            "version": q["version"],
            "answer_id": uuid4().hex,
            "answers": {"choice": key},
        }
        assert (await client.post(url, json={**answer, "attempt_id": other})).status_code == 409
        assert (
            await client.post(url, json={**answer, "version": q["version"] + 1})
        ).status_code == 409
        for _ in range(2):
            accepted = await client.post(url, json=answer)
            assert accepted.status_code == 202, accepted.text
        snapshot = await advance({key}, "completed")
        assert [p["attempt_id"] for p in snapshot["pending_approvals"]] == ([a] if key == b else [])
        assert (
            await client.post(url, json={**answer, "answer_id": uuid4().hex})
        ).status_code == 409
    assert {t["attempt_id"]: t["result"] for t in snapshot["tasks"]} == {
        a: "worker reply",
        b: "worker reply",
    }
