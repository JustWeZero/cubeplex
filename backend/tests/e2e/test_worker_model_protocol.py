"""Opt-in wire probe. Keep CubeLoop, the OpenAI SDK and separate Celery processes real."""

import asyncio
import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import asdict
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx
import pytest
import uvicorn
from aiohttp import web
from aiohttp.test_utils import TestServer
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt, Provider, Workspace
from cubeplex.models.org_settings import MODEL_PRESETS_KEY, OrgSettings
from cubeplex.streams.worker_fragments import read
from tests.e2e.conftest import persisted_admission_models

Clients = tuple[tuple[httpx.AsyncClient, str, str], tuple[httpx.AsyncClient, str, str]]
LONG_CALLS = ("first", "gap", "delegate")
FAILURES = (
    "redirect",
    "gateway",
    "disconnect",
    "partial",
    "split",
    "abort",
    "eof",
    "cutoff",
    "unclosed",
)


async def _disconnect_preview(
    admin: httpx.AsyncClient,
    path: str,
    session_factory: async_sessionmaker[AsyncSession],
    started: asyncio.Event,
    closed: asyncio.Event,
) -> None:
    # The in-process ASGI transport never sends a disconnect until the response completes.
    transport = admin._transport
    assert isinstance(transport, httpx.ASGITransport)
    server = uvicorn.Server(
        uvicorn.Config(
            transport.app,
            host="127.0.0.1",
            port=0,
            lifespan="off",
            log_level="warning",
            timeout_graceful_shutdown=2,
        )
    )
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers=admin.headers,
            cookies=dict(admin.cookies),
            trust_env=False,
            timeout=10,
        ) as client:
            call = asyncio.create_task(
                client.post(path + "/test", json={"message": "preview-cancel"})
            )
            await asyncio.wait_for(started.wait(), 5)
            async with session_factory() as session:
                held = await session.scalar(
                    text("""
                    SELECT count(*) FROM pg_stat_activity a JOIN pg_locks l USING (pid)
                    WHERE a.datname=current_database() AND a.state='idle in transaction'
                    AND l.relation='agent_definitions'::regclass AND a.pid != pg_backend_pid()
                """)
                )
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            try:
                await asyncio.wait_for(closed.wait(), 3)
            except TimeoutError:
                pass
            print("PREVIEW", "transactions", held, "model_closed", closed.is_set(), flush=True)
            assert held == 0 and closed.is_set()
    finally:
        server.should_exit = True
        await serving


@pytest.mark.skipif(
    not os.getenv("WORKER_MODEL_PROBE_SECONDS"), reason="local OpenAI HTTP/SSE probe"
)
async def test_worker_model_protocol(
    four_layer_admin_and_member: Clients,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from cubeplex.workers.celery_app import app

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    delay = float(os.environ["WORKER_MODEL_PROBE_SECONDS"])
    assert delay > 0
    assert app.conf.task_time_limit > config.get("multi_agent.attempt_timeout_seconds")
    assert app.conf.broker_transport_options["visibility_timeout"] > app.conf.task_time_limit
    calls: Counter[str] = Counter()
    started: dict[str, float] = {}
    closed = asyncio.Event()
    preview_started = asyncio.Event()
    preview_closed = asyncio.Event()
    roles: list[str] = []

    async def serve(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        assert body["stream"]
        assert "Authorization" not in request.headers
        assert request.headers["X-Offline-Probe"] == "yes"
        history = body["messages"]
        mode = next(m["content"] for m in history if m["role"] == "user")
        if isinstance(mode, list):
            mode = mode[0]["text"]
        mode = mode.strip()
        calls[mode] += 1
        started.setdefault(mode, monotonic())
        print("REQUEST", mode, calls[mode], round(monotonic() - started[mode], 3), flush=True)
        if mode == "rejected" and body["model"] == "first":
            return web.json_response({"error": {"message": "busy"}}, status=429)
        if mode == "redirect":
            raise web.HTTPTemporaryRedirect("/v1/elsewhere")
        if mode == "gateway":
            return web.json_response({"error": {"message": "upstream stopped"}}, status=502)
        if mode == "disconnect":
            assert request.transport
            request.transport.abort()
            return web.Response()
        if mode == "delegate" and calls[mode] == 1:
            await asyncio.sleep(delay)
        if mode == "delegate" and calls[mode] == 2:
            await asyncio.sleep(delay / 2)
        if mode == "preview-cancel":
            preview_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                preview_closed.set()
                raise
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)

        async def send(delta: dict[str, Any], reason: str | None = None) -> None:
            chunk = {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
            }
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())

        if mode == "first":
            await asyncio.sleep(delay)
        await send({"role": "assistant", "reasoning_content": "private reasoning"})
        await send({"reasoning": " more reasoning"})
        if mode == "cancel":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                closed.set()
                raise
        if mode == "gap":
            await asyncio.sleep(delay)
        if mode == "eof":
            await send({"content": "incomplete answer"})
            return response
        if mode in {"cutoff", "preview-cutoff"}:
            await send({"content": "incomplete answer"}, "length")
            await response.write(b"data: [DONE]\n\n")
            return response
        if mode == "abort":
            assert request.transport
            request.transport.abort()
            return response
        if mode in {"tags", "preview"}:
            await send({"content": "<thi"})
            await send({"content": "nk>private reasoning</thi"})
            await send({"content": "nk>"})
        if mode == "unclosed":
            await send({"content": "<think>private reasoning"})
        if mode in {"delegate", "split", "partial"} and history[-1]["role"] == "user":
            for i, role in enumerate(roles):
                args = json.dumps({"agent_id": role, "content": f"expert{i}"})
                if mode == "partial":
                    args = args[:-1]
                name = "delegate_" if mode == "split" else "delegate_task"
                await send(
                    {
                        "tool_calls": [
                            {
                                "index": i,
                                "id": f"call_{i}",
                                "type": "function",
                                "function": {"name": name, "arguments": args[:4]},
                            }
                        ]
                    }
                )
                more = {"name": "task"} if mode == "split" else {}
                await send(
                    {"tool_calls": [{"index": i, "function": {**more, "arguments": args[4:]}}]}
                )
            await send({}, "tool_calls")
        else:
            answer = {"expert0": "库存充足", "expert1": '{"stock": 16}'}.get(mode, "已处理")
            await send({"content": answer[:1]})
            await send({"content": answer[1:]})
            await send({}, "stop")
        await response.write(b"data: [DONE]\n\n")
        return response

    model = web.Application()
    model.router.add_post("/v1/chat/completions", serve)

    async def unexpected_redirect(request: web.Request) -> web.Response:
        calls["elsewhere"] += 1
        return web.Response(status=503)

    model.router.add_post("/v1/elsewhere", unexpected_redirect)
    async with TestServer(model, host="127.0.0.1") as server, session_factory() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace
        async with persisted_admission_models(db, workspace.org_id):
            provider = await db.scalar(
                select(Provider).where(
                    Provider.org_id == workspace.org_id, Provider.slug == "provider"
                )
            )
            assert provider
            provider.base_url = str(server.make_url("/v1"))
            provider.extra_headers = {"X-Offline-Probe": "yes"}
            settings = await db.scalar(
                select(OrgSettings).where(
                    OrgSettings.org_id == workspace.org_id, OrgSettings.key == MODEL_PRESETS_KEY
                )
            )
            assert settings
            preset = settings.value["custom_presets"][0]
            settings.value = {
                **settings.value,
                "custom_presets": [{**preset, "fallbacks": ["provider/next"]}],
            }
            await db.commit()
            allowed = [provider.base_url]
            monkeypatch.setitem(config.multi_agent, "allowed_model_base_urls", allowed)
            monkeypatch.setenv("CUBEPLEX_MULTI_AGENT__ALLOWED_MODEL_BASE_URLS", json.dumps(allowed))
            for name in ("库存", "数量"):
                draft = {"name": name, "model_id": "admitted", "system_prompt": name}
                role = (await admin.post(base + "/agents", json=draft)).json()
                path = f"{base}/agents/{role['id']}"
                if not roles:
                    preview = {"message": "preview"}
                    monkeypatch.setitem(
                        config.multi_agent, "allowed_model_base_urls", [provider.base_url + "0"]
                    )
                    assert (await admin.post(path + "/test", json=preview)).status_code == 422
                    assert not calls
                    monkeypatch.setitem(config.multi_agent, "allowed_model_base_urls", allowed)
                    reply = await admin.post(path + "/test", json=preview)
                    assert reply.json() == {"answer": "已处理"}, reply.text
                    failed = await admin.post(path + "/test", json={"message": "preview-cutoff"})
                    assert failed.status_code == 502 and calls["preview-cutoff"] == 1
                    await _disconnect_preview(
                        admin, path, session_factory, preview_started, preview_closed
                    )
                    assert calls["preview-cancel"] == 1
                pub = await admin.post(path + "/publish", json={"name": "v1"})
                assert pub.status_code == 200, pub.text
                roles.append(role["id"])
            queue = uuid4().hex
            workers: list[subprocess.Popen[bytes]] = []

            async def deliver(attempt_id: str) -> None:
                async with session_factory.begin() as session:
                    row = await session.get(ExecutionAttempt, attempt_id)
                    assert row
                    row.queue = queue
                    repo = ExecutionAttemptRepository(session)
                    cmd = await repo.reserve(queue)
                    assert cmd
                for _ in range(2):
                    await asyncio.to_thread(
                        app.send_task,
                        "cubeplex.run_step",
                        kwargs=asdict(cmd),
                        queue=queue,
                        ignore_result=True,
                    )

            async def exercise(mode: str) -> None:
                conv = (
                    await member.post(base + "/conversations", params={"multi_agent": True})
                ).json()
                path = f"{base}/conversations/{conv['id']}"
                res = await member.post(
                    f"{path}/messages", json={"content": mode, "client_message_id": uuid4().hex}
                )
                assert res.status_code == 200, res.text
                attempt = res.json()["attempt_id"]
                await deliver(attempt)
                sent = {attempt}
                stopped = False
                async with asyncio.timeout(2 * delay + 70):
                    while True:
                        view = (await member.get(f"{path}/bootstrap")).json()
                        if mode == "cancel" and calls[mode] and not stopped:
                            cancel = await member.post(
                                f"{path}/cancel", json={"run_id": res.json()["run_id"]}
                            )
                            assert cancel.status_code == 202
                            stopped = True
                        for t in view["tasks"]:
                            if t["attempt_id"] not in sent:
                                await deliver(t["attempt_id"])
                                sent.add(t["attempt_id"])
                        if all(t["status"] not in ("queued", "running") for t in view["tasks"]):
                            break
                        assert all(worker.poll() is None for worker in workers)
                        await asyncio.sleep(2 if mode in LONG_CALLS and delay > 30 else 0.2)
                tasks = view["tasks"]
                status = tasks[0]["status"]
                elapsed = monotonic() - started[mode]
                print(
                    "OUTCOME",
                    mode,
                    status,
                    calls[mode],
                    round(elapsed, 3),
                    len(tasks),
                    flush=True,
                )
                if mode in FAILURES:
                    assert status == "failed"
                    assert len(tasks) == 1
                    assert not tasks[0].get("result_ref")
                    assert calls[mode] == 1
                    assert not calls["elsewhere"]
                    if mode == "unclosed":
                        assert not await read(attempt, 0)
                elif mode == "cancel":
                    assert status == "cancelled"
                    assert calls[mode] == 1
                    await asyncio.wait_for(closed.wait(), timeout=4)
                else:
                    assert status == "completed"
                    if mode in LONG_CALLS:
                        assert elapsed >= delay * (1.5 if mode == "delegate" else 1)
                    assert "".join(await read(attempt, 0)) == "已处理"
                    if mode == "tags":
                        from cubeplex.auth.dependencies import request_context
                        from cubeplex.models import Conversation, User
                        from cubeplex.streams.conversation_view import ConversationView

                        async with session_factory() as session:
                            row = await session.get(Conversation, conv["id"])
                            assert row
                            user = await session.get(User, row.creator_user_id)
                            assert user
                            ctx = await request_context(ws, user, session)
                        events = ConversationView(conv["id"], ctx).stream(0)
                        frames: list[str] = []
                        try:
                            async with asyncio.timeout(5):
                                async for frame in events:
                                    if frame.startswith(": heartbeat"):
                                        break
                                    frames.append(frame)
                        finally:
                            await events.aclose()
                        messages = await member.get(f"{path}/messages")
                        assert messages.is_success
                        for projection in (view["messages"], messages.json()["messages"], frames):
                            public = str(projection)
                            assert "已处理" in public
                            assert "private reasoning" not in public
                            assert "more reasoning" not in public
                            assert "thinking" not in public
                    if mode == "delegate":
                        assert len(tasks) == 3
                        assert calls[mode] == 2
                        assert calls["expert0"] == calls["expert1"] == 1
                    elif mode == "rejected":
                        assert calls[mode] == 2
                    else:
                        assert calls[mode] == 1
                    for t in tasks:
                        result = (await member.get(f"{base}/results/{t['result_ref']}")).json()
                        assert "private reasoning" not in str(result)
                        assert result["producer"]["attempt_id"] == t["attempt_id"]
                        goal = t["goal"]
                        expected = {
                            "expert0": ("text", "库存充足"),
                            "expert1": ("json", {"stock": 16}),
                        }
                        assert (result["type"], result["data"]) == expected.get(
                            goal, ("text", "已处理")
                        )

            try:
                for i in range(3):
                    workers.append(
                        subprocess.Popen(
                            [
                                sys.executable,
                                "-m",
                                "celery",
                                "-A",
                                "cubeplex.workers.celery_app:app",
                                "worker",
                                "-P",
                                "solo" if os.name == "nt" else "prefork",
                                "-c",
                                "1",
                                "-Q",
                                queue,
                                "-n",
                                f"{queue}-{i}@%h",
                                "--without-gossip",
                                "--without-mingle",
                            ],
                            env={
                                **os.environ,
                                "CUBEPLEX_MULTI_AGENT__WORKSPACE_IDS": json.dumps([ws]),
                            },
                        )
                    )
                async with asyncio.TaskGroup() as tasks:
                    for mode in LONG_CALLS:
                        tasks.create_task(exercise(mode))
                for mode in (*FAILURES, "rejected", "tags", "cancel"):
                    await exercise(mode)
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.terminate()
                    await asyncio.to_thread(worker.wait, 15)
