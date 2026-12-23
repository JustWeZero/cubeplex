"""A result download is authorized, cached per revision and never re-submits work."""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cubeloop.hitl import CheckpointedChannel, ask_user_tool
from redis.asyncio import Redis
from sqlmodel import select

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import ExecutionAttempt, ToolJob
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.services.mcp_discovery import _list_raw_mcp_tools, _tool_to_dict
from cubeplex.services.tool_job_monitor import observe_one
from cubeplex.workers.role_tools import role_inputs
from cubeplex.workers.step import execute_step
from tests.e2e.test_supervisor_delivery import Clients, Sessions, call, claim
from tests.e2e.test_tool_jobs import chat_endpoint as chat_endpoint
from tests.e2e.test_tool_jobs import model as model
from tests.e2e.test_tool_jobs import setup_worker


@pytest.mark.parametrize("mode", ["lazy", "expiring", "invalid", "error"])
async def test_download(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
    mode: str,
) -> None:
    attempt, _, names, descriptor, connector = await setup_worker(
        four_layer_admin_and_member, session_factory, monkeypatch, model, False
    )
    descriptor["result"] = {
        "tool": names[2],
        "args": {
            "item": {"from": "observe", "pointer": "/file"},
            "token": {"from": "submit", "pointer": "/ticket"},
        },
    }
    calls = []
    payload = {"report": "测试🤖" * 4200}
    entered = asyncio.Event()
    release = asyncio.Event()

    async def remote(name: str, args: dict[str, Any]) -> Any:
        calls.append((name, args))
        if name == "begin":
            data: Any = {"ticket": "private-id"}
        elif name == "progress":
            data = {"phase": "done", "file": "private-file"}
            if mode == "expiring":
                data["expires_in"] = 30
        else:
            if mode == "lazy":
                entered.set()
                await release.wait()
            data = [] if mode == "invalid" else payload
        return SimpleNamespace(
            structured_content=data,
            is_error=name == "lookup" and mode == "error",
            content=[SimpleNamespace(type="text", text='{"ok":true}')],
        )

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    lease = await claim(session_factory, attempt)
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).start(lease)
        current = await db.get(ExecutionAttempt, attempt)
        assert current
    async with AsyncExitStack() as stack, shared_checkpointer() as cp:
        channel = CheckpointedChannel(
            checkpointer=cp,
            thread_id=current.session_id,
            run_id=current.run_id,
            default_timeout=None,
        )
        _, available, _ = await role_inputs(
            stack, lease, current, backend, ask_user_tool(channel), 32768, channel
        )
        tools = {t.name: t for t in available}
        receipt = await call(tools["start_tool_job"], **descriptor)
        job_id = receipt["job_id"]
        read = tools["read_tool_job"]
        async with session_factory.begin() as db:
            row = await db.get(ToolJob, job_id)
            assert row and row.state == "tracking"
            row.next_check_at = datetime.now(UTC)
        async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:
            await redis.delete(f"{config.redis.key_prefix}:tool-job:limit:{connector}")
            assert await observe_one(backend, http, redis, job_id=job_id)
        assert len(calls) == (3 if mode == "expiring" else 2)
        if mode == "lazy":
            first = asyncio.create_task(call(read, job_id=job_id))
            try:
                await asyncio.wait_for(entered.wait(), 4)
                second = asyncio.create_task(call(read, job_id=job_id))
            finally:
                release.set()
            page, duplicate = await asyncio.gather(first, second)
            assert page["result"] == duplicate["result"]
        else:
            page = await call(read, job_id=job_id)
        assert calls == [
            ("begin", {"source": "A"}),
            ("progress", {"key": "private-id"}),
            ("lookup", {"item": "private-file", "token": "private-id"}),
        ]
        if mode in ("invalid", "error"):
            assert page.get("error") and "result" not in page
            assert "result" not in await call(read, job_id=job_id)
            assert len(calls) == 3
            return
        cursor = page["next_cursor"]
        assert cursor
        assert "error" in await call(read, job_id=job_id, cursor="x" + cursor)
        serialized = page["result"]
        while page["next_cursor"]:
            page = await call(read, job_id=job_id, cursor=page["next_cursor"])
            serialized += page["result"]
        assert json.loads(serialized) == payload and len(calls) == 3
        async with session_factory.begin() as db:
            job = await db.get(ToolJob, job_id)
            assert job and job.read_revision is None
            job.revision += 1
        assert "error" in await call(read, job_id=job_id, cursor=cursor)
        assert len(calls) == 3


@pytest.mark.real_llm
@pytest.mark.skipif(
    os.getenv("CUBEPLEX_E2E_LLM_API_KEY", "") in ("", "dummy")
    or not all(
        os.getenv("CUBEPLEX_E2E_JOB_" + key)
        for key in ("MCP_URL", "PERMISSIONS", "GOAL", "EXPECTED")
    ),
    reason="Needs live model credentials and an authorized external job sandbox "
    "(CUBEPLEX_E2E_JOB_MCP_URL, PERMISSIONS, GOAL, EXPECTED)",
)
async def test_live_agent_composes_external_operations(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
) -> None:
    """Use a sandbox accepting CubePlex user tokens and exposing public tool descriptions.

    PERMISSIONS is a JSON object from external tool names to approved risk rules.
    GOAL is a business request. EXPECTED is a value in the report, withheld from the model.
    """
    url = os.environ["CUBEPLEX_E2E_JOB_MCP_URL"]
    rules = json.loads(os.environ["CUBEPLEX_E2E_JOB_PERMISSIONS"])
    assert set(rules.values()) == {"allow", "read"}
    discovered = await _list_raw_mcp_tools(
        url, headers=None, timeout=30, transport="streamable_http"
    )
    catalog = [_tool_to_dict(t) for t in discovered.tools if t.name in rules]
    assert len(catalog) >= 3
    goal = os.environ["CUBEPLEX_E2E_JOB_GOAL"]
    expected = os.environ["CUBEPLEX_E2E_JOB_EXPECTED"]
    assert expected not in goal
    attempt, *_ = await setup_worker(
        four_layer_admin_and_member,
        session_factory,
        monkeypatch,
        model,
        False,
        url=url,
        catalog=catalog,
        permissions=rules,
        goal=goal + " Use start_tool_job once. Choose the separate result tool from "
        "the catalog, wait without polling and report the downloaded answer.",
    )
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with (
        asyncio.timeout(300),
        httpx.AsyncClient() as http,
        Redis.from_url(config.redis.url) as redis,
    ):
        await execute_step(await claim(session_factory, attempt))
        while True:
            async with session_factory() as db:
                run = await db.get(ExecutionAttempt, attempt)
                job = (await db.execute(select(ToolJob).filter_by(attempt_id=attempt))).scalar_one()
                assert run and run.status in {"waiting", "queued", "completed"}
            if run.status == "completed":
                break
            if run.status == "queued":
                await execute_step(await claim(session_factory, attempt))
            elif not await observe_one(backend, http, redis, job_id=job.id):
                await asyncio.sleep(0.25)
    binding = json.loads(await backend.decrypt(job.binding_ciphertext))["descriptor"]
    assert len({binding[k]["tool"] for k in ("submit", "observe", "result")}) == 3
    assert job.read_revision == job.revision and job.result_ref
    assert job.observation_ciphertext
    assert expected in str(json.loads(await backend.decrypt(job.observation_ciphertext)))
    async with shared_checkpointer() as cp:
        history = await cp.load(run.session_id)
        assert history and expected in history.messages[-1].model_dump_json()


async def test_download_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    from cubeplex.services import tool_job_monitor as monitor
    from cubeplex.services import tool_job_results
    from cubeplex.services.tool_job_access import Catalog
    from cubeplex.services.tool_job_protocol import Operation

    connector = uuid4().hex
    status = uuid4().hex
    catalog = Catalog(
        schemas={},
        connectors={},
        goal_revision=None,
        tools={
            "download": {"connector_id": connector},
            "status": {"connector_id": status},
        },
    )
    op = Operation(tool="download", args={})
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def remote(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        request = httpx.Request("GET", "https://files.invalid")
        httpx.Response(429, headers={"Retry-After": "40"}, request=request).raise_for_status()

    monkeypatch.setattr(tool_job_results, "call_once", remote)
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with Redis.from_url(config.redis.url) as redis, httpx.AsyncClient() as http:

        async def fetch(job: str) -> bytes:
            return await monitor.limited_download(
                catalog, op, {"id": job}, "actor", backend, http, redis
            )

        prefix = f"{config.redis.key_prefix}:tool-job:limit:"
        async with asyncio.TaskGroup() as tasks:

            async def first() -> None:
                with pytest.raises(httpx.HTTPStatusError):
                    await fetch("a")

            tasks.create_task(first())
            await asyncio.wait_for(entered.wait(), 4)
            await redis.delete(prefix + connector)
            with pytest.raises(monitor._Busy):
                await fetch("b")
            release.set()
        assert await redis.ttl(prefix + connector) > 30
        assert not await redis.exists(prefix + status)
        with pytest.raises(monitor._Busy):
            await fetch("c")
        assert calls == 1
        await redis.delete(prefix + connector)
