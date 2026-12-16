"""An independent worker owns the run from delivery through checkpoint commit."""

import asyncio
import os
import subprocess
import sys
from dataclasses import asdict
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from cubeplex.config import config
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository


async def test_worker_checkpoint(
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
    worker = subprocess.Popen(
        [sys.executable, "-m", "tests.e2e.worker_process"],
        env={**os.environ, "TEST_QUEUE": queue},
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
        async with asyncio.timeout(25):
            while True:
                snapshot = (await client.get(f"{path}/bootstrap")).json()
                status = snapshot["roots"][0]["status"]
                if status not in ("queued", "running") or worker.poll() is not None:
                    break
                await asyncio.sleep(0.2)
        assert status == "completed"
        assert [m["content"][0]["text"] for m in snapshot["messages"]] == ["hello", "worker reply"]
    finally:
        if worker.poll() is None:
            worker.terminate()
        await asyncio.to_thread(worker.wait, 10)
