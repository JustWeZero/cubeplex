"""Two child calls can reuse a tool call ID and finish in reverse order."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_tool_call
from redis.asyncio import Redis
from sqlmodel import select

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import ExecutionAttempt, ToolJob
from cubeplex.services.tool_job_monitor import observe_one
from cubeplex.workers.step import LeasedCheckpointer, execute_step
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_supervisor_delivery import Clients, Sessions, claim
from tests.e2e.test_tool_jobs import setup_worker


@pytest.mark.parametrize("interrupt_child", [True, False])
async def test_child_jobs(
    interrupt_child: bool,
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
) -> None:
    attempt, _, _, descriptor, connector = await setup_worker(
        four_layer_admin_and_member, session_factory, monkeypatch, model, False, subagent=True
    )
    calls: list[str] = []
    deliveries: list[str] = []
    ids: dict[str, str] = {}

    async def remote(name: str, args: dict[str, Any]) -> Any:
        if name == "begin":
            calls.append(args["source"])
            data = {"ticket": args["source"]}
        else:
            assert name == "progress"
            calls.append(name + args["key"])
            data = {"phase": "done", "data": "private-" + args["key"]}
        return SimpleNamespace(structured_content=data, content=[])

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    def respond(messages: Any, *args: Any, **kwargs: Any) -> Any:
        first = messages[0].content[0].text
        last = messages[-1].content[0].text
        if first in ("A", "B"):
            if len(messages) == 1:
                submit = {**descriptor["submit"], "args": {"source": first}}
                call = faux_tool_call("start_tool_job", {**descriptor, "submit": submit}, id="same")
            elif "tool_job.ready" in last:
                assert ids[first] in last
                call = faux_tool_call("read_tool_job", {"job_id": ids[first]})
            elif "private-" in last:
                assert "private-" + first in last
                return faux_assistant_message("report-" + first)
            else:
                ids[first] = json.loads(last)["job_id"]
                return faux_assistant_message("placeholder")
            return faux_assistant_message(call, stop_reason="tool_use")
        assert "private-" not in str(messages) and "placeholder" not in str(messages)
        if not ids:
            return faux_assistant_message(
                [
                    faux_tool_call(
                        "subagent", {"name": k, "role": k, "task": k, "prompt": k}, id="call-" + k
                    )
                    for k in "AB"
                ],
                stop_reason="tool_use",
            )
        if "report-" in last:
            key = "BA"[len(deliveries)]
            assert "call-" + key in last and "report-" + key in last
            deliveries.append(key)
        return faux_assistant_message("done" if len(deliveries) == 2 else "waiting")

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="worker")
        faux.set_responses([respond] * 20)
        return faux

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    await execute_step(await claim(session_factory, attempt))
    assert sorted(calls) == ["A", "B"] and deliveries == []
    async with session_factory() as db, shared_checkpointer() as cp:
        parent = await db.get(ExecutionAttempt, attempt)
        assert parent and parent.status == "waiting"
        jobs = (await db.scalars(select(ToolJob).filter_by(attempt_id=attempt))).all()
        assert len({j.session_id for j in jobs} | {parent.session_id}) == 3
        for job in jobs:
            assert await cp.load_host_wait(job.session_id, job.run_id)

    # Lose the process after the parent commits the answer, before InputCommitted.
    resume = LeasedCheckpointer.resume_host_wait
    saved_input = asyncio.Event()
    release = asyncio.Event()

    async def barrier(cp: LeasedCheckpointer, thread: str, *args: Any) -> Any:
        checkpoint = await resume(cp, thread, *args)
        if (thread != parent.session_id) == interrupt_child:
            saved_input.set()
            await release.wait()
        return checkpoint

    for key in "BA":
        async with session_factory.begin() as db:
            job = await db.get(ToolJob, ids[key])
            assert job
            job.next_check_at = datetime.now(UTC)
        async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:
            await redis.delete(f"{config.redis.key_prefix}:tool-job:limit:{connector}")
            assert await observe_one(backend, http, redis, job_id=job.id)
        if key == "B":
            with monkeypatch.context() as patch:
                patch.setattr(LeasedCheckpointer, "resume_host_wait", barrier)
                async with asyncio.TaskGroup() as group:
                    task = group.create_task(execute_step(await claim(session_factory, attempt)))
                    await asyncio.wait_for(saved_input.wait(), timeout=35)
                    task.cancel()
                    release.set()
            assert not deliveries
        await execute_step(await claim(session_factory, attempt, batch=key == "B"))
        assert deliveries == (["B"] if key == "B" else ["B", "A"])
    assert calls[2:] == ["progressB", "progressA"]
    async with session_factory() as db, shared_checkpointer() as cp:
        final = await db.get(ExecutionAttempt, attempt)
        assert final and final.status == "completed"
        saved = await cp.load(final.session_id)
        assert saved
        for key in "AB":
            assert str(saved.messages).count("report-" + key) == 1
