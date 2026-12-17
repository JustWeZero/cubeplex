"""Opt-in API-to-snapshot latency probe using independent Celery consumers."""

import asyncio
import json
import os
import subprocess
import sys
from math import ceil
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import col

from cubeplex.config import config
from cubeplex.models import AgentTask, ExecutionAttempt
from cubeplex.services.orchestration.inbox import publish
from tests.e2e.conftest import create_worker_conversation


def p95(samples: list[float]) -> float:
    return sorted(samples)[ceil(len(samples) * 0.95) - 1]


@pytest.mark.skipif(not os.getenv("WORKER_PROBE_TURNS"), reason="opt-in isolated load probe")
async def test_worker_latency(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cubeplex.services.execution_dispatch import dispatch_one
    from tests.e2e.worker_process import provider

    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    base = f"/api/v1/ws/{ws}"
    conversations = f"{base}/conversations"
    turns = int(os.environ["WORKER_PROBE_TURNS"])
    assert turns > 0
    fg, bg = uuid4().hex, uuid4().hex
    workers: list[subprocess.Popen[bytes]] = []

    async def post(url: str, **data: Any) -> dict[str, Any]:
        response = await client.post(url, json=data)
        assert response.status_code == 200, response.text
        return dict(response.json())

    async def schedule(item: dict[str, Any], queue: str) -> None:
        async with session_factory.begin() as db:
            attempt = await db.get(ExecutionAttempt, item["attempt_id"])
            assert attempt
            attempt.queue = queue
        async with asyncio.timeout(15):
            while not await dispatch_one(queue):
                await asyncio.sleep(0.05)

    async def sample(path: str, target: str | None) -> float:
        start = monotonic()
        route = {"recipient_instance_id": target} if target else {}
        receipt = await post(
            f"{path}/messages", content="hello", client_message_id=uuid4().hex, **route
        )
        if target:
            assert receipt["instance_id"] == target
            await schedule(receipt, fg)
        async with asyncio.timeout(45):
            while True:
                view = (await client.get(f"{path}/bootstrap")).json()
                for msg in view["messages"]:
                    if msg["role"] != "assistant" or msg.get("run_id") != receipt["run_id"]:
                        continue
                    if any(
                        part.get("text", "").strip()
                        for part in msg["content"]
                        if part["type"] == "text"
                    ):
                        return (monotonic() - start) * 1000
                await asyncio.sleep(0.05)

    try:
        for queue, mode in [(fg, "profile")] + [(bg, "cancel")] * 4:
            workers.append(
                subprocess.Popen(
                    [sys.executable, "-m", "tests.e2e.worker_process"],
                    env={**os.environ, "TEST_QUEUE": queue, "TEST_WS": ws, "MODE": mode},
                )
            )
        single = (await client.post(conversations)).json()["id"]
        normal = f"{conversations}/{single}"
        await sample(normal, None)
        baseline = [await sample(normal, None) for _ in range(turns)]
        cid = (await create_worker_conversation(client, conversations)).json()["id"]
        path = f"{conversations}/{cid}"
        parent = await post(f"{path}/messages", content="hello", client_message_id=cid)
        tasks = f"{base}/tasks/{parent['task_id']}"
        children = [
            await post(
                f"{tasks}/delegate",
                agent_id="supervisor",
                content="collect",
                client_message_id=uuid4().hex,
            )
            for _ in range(10)
        ]
        assert len({c["instance_id"] for c in children}) == 10
        ids = [child["attempt_id"] for child in children]

        async def child_states() -> list[str]:
            async with session_factory() as db:
                return list(
                    await db.scalars(
                        select(col(ExecutionAttempt.status)).where(
                            col(ExecutionAttempt.id).in_(ids)
                        )
                    )
                )

        async with session_factory.begin() as db:
            for key in ids:
                attempt = await db.get(ExecutionAttempt, key)
                assert attempt
                attempt.queue = bg
        for _ in range(4):
            assert await dispatch_one(bg)
        assert not await dispatch_one(bg)  # default workspace budget includes in-flight jobs
        delays = []
        for child in children:
            async with session_factory.begin() as db:
                task = await db.get(AgentTask, child["task_id"])
                a = await db.get(ExecutionAttempt, child["attempt_id"])
                assert task and a
                for i in range(100):
                    started = monotonic()
                    await publish(
                        db,
                        task,
                        a,
                        key=str(i),
                        kind="request",
                        recipient=parent["task_id"],
                        content="internal-only",
                    )
                    await db.flush()
                    delays.append((monotonic() - started) * 1000)
        await schedule(parent, fg)
        async with asyncio.timeout(40):
            while (await client.get(tasks)).json()["status"] != "completed":
                await asyncio.sleep(0.1)
        loaded = [await sample(path, parent["instance_id"]) for _ in range(turns)]
        states = await child_states()
        assert states.count("running") == 4 and states.count("queued") == 6
        busy = await post(
            f"{path}/messages",
            content="hold",
            client_message_id=uuid4().hex,
            recipient_instance_id=parent["instance_id"],
        )
        await schedule(busy, fg)
        async with asyncio.timeout(15):
            while (await client.get(f"{base}/tasks/{busy['task_id']}")).json()[
                "status"
            ] != "running":
                await asyncio.sleep(0.05)
        serialized = await sample(path, parent["instance_id"])
        print(
            json.dumps(
                {
                    "turns": turns,
                    "serialized_ms": serialized,
                    "baseline_ms": p95(baseline),
                    "loaded_ms": p95(loaded),
                    "message_flush_ms": p95(delays),
                    "growth": p95(loaded) / p95(baseline) - 1,
                }
            )
        )
        monkeypatch.setitem(config.multi_agent, "workspace_ids", [])
        assert (await create_worker_conversation(client, conversations)).status_code == 403
        refused = await client.post(
            f"{path}/messages", json={"content": "new", "client_message_id": uuid4().hex}
        )
        assert refused.status_code == 409, refused.text
        for child in children:
            await post(
                f"{base}/tasks/{child['task_id']}/cancel",
                goal_revision=1,
                attempt_id=child["attempt_id"],
            )
        async with asyncio.timeout(20):
            while await child_states() != ["cancelled"] * len(children):
                await asyncio.sleep(0.2)
        view = (await client.get(f"{path}/bootstrap")).json()
        assert len([t for t in view["tasks"] if t["status"] == "cancelled"]) == len(children)
    finally:
        for worker in workers:
            worker.terminate()
            await asyncio.to_thread(worker.wait, 10)
