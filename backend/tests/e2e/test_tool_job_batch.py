"""Out-of-order jobs advance their caller without hiding a failed dependency."""

import asyncio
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
from cubeplex.models import ExecutionAttempt, ToolJob, ToolJobEvent
from cubeplex.services import tool_job_monitor as monitor
from cubeplex.workers.step import execute_step
from tests.e2e.test_superagents import verified_model
from tests.e2e.test_supervisor_delivery import Clients, Sessions, claim
from tests.e2e.test_tool_jobs import chat_endpoint as chat_endpoint
from tests.e2e.test_tool_jobs import model as model
from tests.e2e.test_tool_jobs import setup_worker


async def test_batch(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
) -> None:
    attempt, _, _, descriptor, connector = await setup_worker(
        four_layer_admin_and_member, session_factory, monkeypatch, model, False
    )
    initial = [str(i) for i in range(20)]
    first, failed = "13", "7"
    outputs = {key: uuid4().hex for key in initial}
    follow = outputs[first]
    outputs[follow] = uuid4().hex
    submissions: list[str] = []
    checked: list[str] = []
    ids: dict[str, str] = {}
    entered, release = asyncio.Event(), asyncio.Event()
    turn = 0

    async def remote(name: str, args: dict[str, Any]) -> Any:
        if name == "begin":
            submissions.append(args["source"])
            data = {"ticket": args["source"]}
        else:
            key = args["key"]
            checked.append(key)
            if key == first:
                entered.set()
                await release.wait()
            data = (
                {"phase": "failed", "reason": outputs[key]}
                if key == failed
                else {"phase": "done", "data": outputs[key]}
            )
        return SimpleNamespace(structured_content=data, content=[])

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    def start(key: str) -> Any:
        submit = {**descriptor["submit"], "args": {"source": key}}
        return faux_tool_call("start_tool_job", {**descriptor, "submit": submit}, id=key)

    def read(key: str) -> Any:
        return faux_tool_call("read_tool_job", {"job_id": ids[key]})

    remaining = [follow] + [key for key in reversed(initial) if key != first]
    successes = [key for key in remaining if key != failed]

    def respond(messages: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal turn
        turn += 1
        last = messages[-1].content[0].text
        if turn == 1:
            calls = [start(key) for key in initial]
        elif turn in (2, 5):
            return faux_assistant_message("Waiting")
        elif turn == 3:
            assert ids[first] in last
            calls = [read(first)]
        elif turn == 4:
            calls = [start(json.loads(last)["result"])]
        elif turn == 6:
            notices = [json.loads(m.content[0].text.split("approval. ")[1]) for m in messages[-20:]]
            assert [n["job_id"] for n in notices] == [ids[key] for key in remaining]
            assert len({n["event_id"] for n in notices}) == 20
            calls = [read(key) for key in successes]
        elif turn == 7:
            results = [json.loads(m.content[0].text) for m in messages[-19:]]
            assert {r["job_id"]: r["result"] for r in results} == {
                ids[key]: outputs[key] for key in successes
            }
            return faux_assistant_message("Everything succeeded")
        elif turn == 8:
            assert ids[failed] in last and "read_tool_job" in last
            calls = [read(failed)]
        else:
            assert json.loads(last)["reason"] == outputs[failed]
            return faux_assistant_message("Partial results, item 7 failed")
        return faux_assistant_message(calls, stop_reason="tool_use")

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="worker")
        faux.set_responses([respond] * 9)
        return faux

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    jobs = select(ToolJob).filter_by(attempt_id=attempt)

    async def advance() -> None:
        await execute_step(await claim(session_factory, attempt))
        async with session_factory.begin() as db:
            worker = await db.get(ExecutionAttempt, attempt)
            assert worker and worker.status == "waiting"
            for row in await db.scalars(jobs):
                ids[row.tool_call_id] = row.id
                if row.state == "tracking":
                    row.next_check_at = datetime.now(UTC)

    await advance()
    assert submissions == initial
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:

        async def poll(key: str) -> None:
            # Advance only the connector's rate window. In-flight calls still own capacity.
            await redis.delete(f"{config.redis.key_prefix}:tool-job:limit:{connector}")
            assert await monitor.observe_one(backend, http, redis, job_id=ids[key])

        stale = await monitor.claim(datetime.now(UTC), job_id=ids[first])
        assert stale
        async with session_factory.begin() as db:
            old = await db.get(ToolJob, ids[first])
            assert old
            old.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        async with asyncio.TaskGroup() as group:
            group.create_task(poll(first))
            await asyncio.wait_for(entered.wait(), 10)
            assert not await monitor.record(stale, "failed", None, datetime.now(UTC))
            await poll("2")
            release.set()
        assert checked == [first]
        await advance()
        assert submissions == [*initial, follow] and turn == 5
        for key in remaining:
            await poll(key)
        assert checked == [first, *remaining]
    await execute_step(await claim(session_factory, attempt))
    assert turn == 9
    async with session_factory() as db, shared_checkpointer() as cp:
        done = await db.get(ExecutionAttempt, attempt)
        assert done and done.status == "completed"
        data = await cp.load(done.session_id)
        assert data and "item 7 failed" in data.messages[-1].model_dump_json()
        assert all(row.read_revision == row.revision for row in await db.scalars(jobs))
        events = await db.scalars(select(ToolJobEvent).filter_by(attempt_id=attempt))
        delivered = [event.id for event in events if event.delivery_state == "delivered"]
        assert len(delivered) == 21
        assert sorted(delivered) == sorted(
            m.metadata["input_id"] for m in data.messages if m.metadata.get("input_id") in delivered
        )


async def test_workspace_rotation(
    four_layer_admin_and_member: Clients,
    admin_client_with_user_id: tuple[httpx.AsyncClient, str, str],
    chat_endpoint: str,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
) -> None:
    """The shorter queue gets a turn while a bulk connector is still blocked."""
    entered, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def remote(name: str, args: dict[str, Any]) -> Any:
        if name == "begin":
            data = {"ticket": args["source"]}
        else:
            if args["key"] == "short":
                await entered.wait()
                completed.set()
            else:
                entered.set()
                await release.wait()
            data = {"phase": "done", "data": args["key"]}
        return SimpleNamespace(structured_content=data, content=[])

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    now = datetime(2000, 1, 1, tzinfo=UTC)

    async def submit(clients: Clients, keys: list[str]) -> str:
        attempt, _, _, descriptor, _ = await setup_worker(
            clients, session_factory, monkeypatch, model, False
        )

        def provider(*args: Any, **kwargs: Any) -> FauxProvider:
            faux = FauxProvider(provider_id="worker")
            calls = []
            for key in keys:
                submit = {**descriptor["submit"], "args": {"source": key}}
                calls.append(faux_tool_call("start_tool_job", {**descriptor, "submit": submit}))
            faux.set_responses(
                [
                    faux_assistant_message(calls, stop_reason="tool_use"),
                    faux_assistant_message("Waiting"),
                ]
            )
            return faux

        monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
        await execute_step(await claim(session_factory, attempt))
        return attempt

    bulk = await submit(four_layer_admin_and_member, ["a", "b", "c"])
    model = await verified_model(admin_client_with_user_id[0], chat_endpoint)
    short = await submit((admin_client_with_user_id, admin_client_with_user_id), ["short"])
    monkeypatch.setitem(
        config.multi_agent,
        "workspace_ids",
        [four_layer_admin_and_member[0][1], admin_client_with_user_id[1]],
    )

    # Keep this monitor's virtual clock isolated from every other test's jobs.
    async def schedule(when: datetime) -> None:
        async with session_factory.begin() as db:
            for owner, age in ((bulk, 3), (short, 1)):
                pending = select(ToolJob).filter_by(attempt_id=owner, state="tracking")
                for job in await db.scalars(pending):
                    job.next_check_at = when - timedelta(seconds=age)
                    job.lease_until = None

    await schedule(now)
    try:
        async with Redis.from_url(config.redis.url) as redis:
            a = await monitor.claim(now, redis=redis)
            b = await monitor.claim(now, redis=redis)
            assert a and b and {a.attempt_id, b.attempt_id} == {bulk, short}
        # Restart after both claimants disappear. A later scan must recover their leases.
        now += timedelta(seconds=61)
        async with asyncio.TaskGroup() as group:
            poller = group.create_task(monitor.monitor(clock=lambda: now))
            try:
                await asyncio.wait_for(completed.wait(), 20)
                short_job = select(ToolJob).filter_by(attempt_id=short)
                async with asyncio.timeout(20):
                    while True:
                        async with session_factory() as db:
                            row = await db.scalar(short_job)
                            if row and row.state == "ready":
                                worker = await db.get(ExecutionAttempt, bulk)
                                assert worker and worker.status == "waiting"
                                break
                        await asyncio.sleep(0.1)
            finally:
                release.set()
                poller.cancel()
    finally:
        await schedule(datetime.now(UTC))
