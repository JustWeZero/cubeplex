"""Test the actual tools available to an executing supervisor and the caller's result API."""

import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cubeloop.agent.types import AgentTool
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.llm.snapshot import load_llm_snapshot
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.workers.collaboration import collaboration_tools

Clients = tuple[tuple[httpx.AsyncClient, str, str], tuple[httpx.AsyncClient, str, str]]
Sessions = async_sessionmaker[AsyncSession]


async def claim(sessions: Sessions, attempt_id: str) -> ExecutionLease:
    async with sessions.begin() as db:
        attempt = await db.get(ExecutionAttempt, attempt_id)
        assert attempt
        attempt.queue = uuid4().hex
        repo = ExecutionAttemptRepository(db)
        command = await repo.reserve(attempt.queue)
        assert command
        lease = await repo.claim(command)
        assert lease and await repo.start(lease)
        return lease


async def tools_for(
    sessions: Sessions, member: httpx.AsyncClient, lease: ExecutionLease
) -> dict[str, AgentTool[Any]]:
    transport = member._transport
    assert isinstance(transport, httpx.ASGITransport)
    async with sessions() as db:
        snapshot = await load_llm_snapshot(db, lease.org_id, transport.app.state.encryption_backend)
    return {tool.name: tool for tool in collaboration_tools(lease, snapshot)}


async def call(tool: AgentTool[Any], **kwargs: Any) -> Any:
    result = await tool.execute(uuid4().hex, tool.parameters(**kwargs))
    return json.loads(result.content[0].text)


async def test_discover_only_authorized_publications(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (admin, ws, uid), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    draft = {
        "name": "inventory",
        "description": "Check warehouse stock",
        "model_id": "pro",
        "system_prompt": "private instructions",
    }
    expected = set()
    for index in range(9):
        created = await admin.post(base + "/agents", json=draft)
        agent = created.json()["id"]
        path = f"{base}/agents/{agent}"
        if index == 0:
            continue
        assert (await admin.post(path + "/publish", json={"name": "v1"})).is_success
        if index in (1, 2):
            policy = {"enabled": index == 1, "allowed_user_ids": [uid], "allowed_tools": []}
            assert (await admin.put(path + "/policy", json=policy)).is_success
        else:
            expected.add(agent)
            edited = {**draft, "name": "private draft"}
            assert (await admin.put(path + "/draft", json=edited)).is_success
    cid = (await member.post(base + "/conversations", params={"multi_agent": True})).json()["id"]
    root = await member.post(
        f"{base}/conversations/{cid}/messages",
        json={"content": "check stock", "client_message_id": cid},
    )
    lease = await claim(session_factory, root.json()["attempt_id"])
    tools = await tools_for(session_factory, member, lease)
    assert "list_agents" in tools
    page = await call(tools["list_agents"])
    assert len(page["agents"]) == 5 and page["next_after"]
    more = await call(tools["list_agents"], after=page["next_after"])
    assert more["next_after"] is None
    published = page["agents"] + more["agents"]
    assert len(published) == len(expected)
    assert {item["agent_id"] for item in published} == expected
    assert all(item["name"] == draft["name"] and item["version"] == 1 for item in published)
    assert all(item["description"] == draft["description"] for item in published)
    assert "private" not in str(published) and "model_id" not in str(published)
