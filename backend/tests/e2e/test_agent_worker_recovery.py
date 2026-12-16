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
from cubeplex.models import ConversationExecutionAdmission
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository


@pytest.mark.parametrize(
    "mode", ["normal", "cancel", "ask", "pause_cancel", "steer", "delegate", "files"]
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
    cid = (await client.post(base, params={"multi_agent": True})).json()["id"]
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
                    status = snapshot["roots"][0]["status"]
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
