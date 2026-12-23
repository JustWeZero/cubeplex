"""A local stop fences stale providers and does not authorize a remote write."""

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

from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import ExecutionAttempt, ToolJob
from cubeplex.models.mcp import MCPConnector
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.services.tool_job_monitor import observe_one
from cubeplex.workers import step
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_supervisor_delivery import Clients, Sessions, claim
from tests.e2e.test_tool_jobs import setup_worker


@pytest.mark.parametrize(
    "mode",
    [
        "approve",
        "unsupported",
        "stop",
        "revoked",
        "claimed",
        "rebound",
        "queued",
        "worker",
        "replace",
    ],
)
async def test_job_control(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    model: dict[str, str],
    mode: str,
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    aid, _, names, descriptor, connector = await setup_worker(
        four_layer_admin_and_member,
        session_factory,
        monkeypatch,
        model,
        False,
        autonomous=mode == "replace",
    )
    if mode in {"approve", "worker"}:
        descriptor["cancel"] = {
            "tool": names[3],
            "args": {"value": {"from": "submit", "pointer": "/ticket"}},
        }
    calls: list[str] = []
    nonce = uuid4().hex
    ids: list[str] = []
    turn = 0

    async def remote(name: str, args: dict[str, Any]) -> Any:
        calls.append(name)
        if name == "begin":
            data = {"ticket": "original-" + str(len(calls))}
        elif name == "consume":
            assert args == {"value": "original-1"}
            data = {"phase": "cancelled"} if mode == "worker" else {"status": "received"}
        else:
            assert args == {"key": "original-2"}
            if mode == "rebound":
                async with session_factory.begin() as db:
                    spec = await db.get(MCPConnector, connector)
                    assert spec
                    spec.headers = {"X-Principal": "different"}
            data = {"phase": "done", "data": nonce}
        return SimpleNamespace(structured_content=data, content=[])

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(call_tool=remote)

    def respond(messages: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal turn
        turn += 1
        if turn in (2, 3):
            assert set(messages[-2].content[0].arguments) == {"descriptor_hash"}
            ids.append(json.loads(messages[-1].content[0].text)["job_id"])
        if turn <= 2:
            call = faux_tool_call("start_tool_job", descriptor)
        elif turn == 3 and mode == "worker":
            call = faux_tool_call("cancel_tool_job", {"job_id": ids[0]})
        elif turn == 3:
            return faux_assistant_message("Waiting")
        elif turn == 4:
            assert any(
                "tool_job.ready" in getattr(message.content[0], "text", "")
                for message in messages[-2:]
            )
            call = faux_tool_call("read_tool_job", {"job_id": ids[1]})
        else:
            assert nonce in messages[-1].content[0].text
            return faux_assistant_message("Done " + nonce)
        return faux_assistant_message(call, stop_reason="tool_use")

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="worker")
        faux.set_responses([respond] * 6)
        return faux

    monkeypatch.setattr("cubeplex.mcp.client.open_mcp_http_client", connect)
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    await step.execute_step(await claim(session_factory, aid))
    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, aid)
        assert attempt and attempt.status == "waiting"
        second = await db.get(ToolJob, ids[1])
        assert second
        second.next_check_at = datetime.now(UTC)
    base = f"/api/v1/ws/{ws}/tasks/{attempt.task_id}"
    body: dict[str, Any] = {"goal_revision": second.goal_revision, "attempt_id": aid}
    url = f"{base}/jobs/{ids[0]}/cancel"
    assert (await admin.post(url, json=body)).status_code == 404
    assert (await member.post(url, json={**body, "goal_revision": 42})).status_code == 409
    if mode == "worker":
        assert calls == ["begin", "begin"]
        path = f"/api/v1/ws/{ws}/conversations/{attempt.conversation_id}"
        (approval,) = (await member.get(path + "/bootstrap")).json()["pending_approvals"]
        key = approval["payload"]["questions"][0]["key"]
        answer = {
            "attempt_id": aid,
            "question_id": approval["question_id"],
            "version": approval["version"],
            "answer_id": uuid4().hex,
            "answers": {key: "approve"},
        }
        answer_url = f"{path}/approvals/{approval['approval_id']}/answers"
        result = await member.post(answer_url, json=answer)
        assert result.status_code == 202, result.text
    if mode in ("approve", "unsupported"):
        result = await member.post(url, json=body)
        assert result.is_success, result.text
        if mode == "approve":
            denied = await member.post(url, json={**body, "approval": "other-job"})
            assert denied.status_code == 404
            assert calls == ["begin", "begin"]
            assert result.json()["remote_cancel"] == "approval_required"
            confirmation = result.json()["approval"]
            assert confirmation["action"].endswith("/" + names[3])
            assert confirmation["details"]["job_id"] == ids[0]
            body["approval"] = confirmation["key"]
            await asyncio.gather(member.post(url, json=body), member.post(url, json=body))
        result = await member.post(url, json=body)
        assert result.json()["state"] == "cancelled"
        assert result.json()["remote_cancel"] == (
            "requested" if mode == "approve" else "unsupported"
        )
        assert calls.count("consume") == int(mode == "approve")

    async def revoke() -> None:
        policy = {"enabled": True, "allowed_user_ids": [], "allowed_tools": [names[0]]}
        url = f"/api/v1/ws/{ws}/agents/{attempt.agent_id}/policy"
        assert (await admin.put(url, json=policy)).is_success

    if mode == "revoked":
        await revoke()
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with httpx.AsyncClient() as http, Redis.from_url(config.redis.url) as redis:
        assert await observe_one(backend, http, redis, job_id=ids[1])
    if mode == "replace":
        task = (await member.get(base)).json()
        root = f"/api/v1/ws/{ws}/tasks/{task['root_task_id']}"
        previous = (await member.get(root)).json()
        change = {
            "client_message_id": uuid4().hex,
            "goal_revision": previous["goal_revision"],
            "attempt_id": previous["attempt_id"],
            "kind": "change_goal",
            "content": "Use another source",
        }
        updated = await member.post(root + "/inputs", json=change)
        assert updated.is_success, updated.text
        async with shared_checkpointer() as cp:
            assert not await cp.load_host_wait(attempt.session_id, attempt.run_id)
            await cp.claim_run(attempt.session_id, uuid4().hex)
        assert updated.json()["goal_revision"] == previous["goal_revision"] + 1
        async with session_factory.begin() as db:
            assert not await ExecutionAttemptRepository(db).reserve(attempt.queue)
    elif mode == "queued":
        await revoke()
        async with session_factory.begin() as db:
            repo = ExecutionAttemptRepository(db)
            dispatch = await repo.reserve(attempt.queue)
            assert dispatch and not await repo.claim(dispatch)
    elif mode not in ("revoked", "rebound"):
        lease = await claim(session_factory, aid)
        if mode == "stop":
            assert (await member.post(base + "/cancel", json=body)).is_success
        if mode == "claimed":
            await revoke()
        await step.execute_step(lease)
    async with session_factory() as db:
        final = await db.get(ExecutionAttempt, aid)
        assert final
        if mode == "worker":
            cancelled = await db.get(ToolJob, ids[0])
            assert cancelled and cancelled.remote_cancel == "confirmed"
            assert calls.count("consume") == 1
        if mode in ("approve", "unsupported", "worker"):
            assert final.status == "completed" and turn == 5
        else:
            assert final.status in ("failed", "cancelled") and turn == 3
            if mode == "revoked":
                assert "progress" not in calls
            if mode == "rebound":
                saved = await db.get(ToolJob, ids[1])
                assert saved and not saved.observation_ciphertext
