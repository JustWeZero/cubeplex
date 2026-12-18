"""Exercise deployment-bound roles through user APIs and worker leases."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from tests.e2e.conftest import create_worker_conversation

Clients = tuple[tuple[httpx.AsyncClient, str, str], tuple[httpx.AsyncClient, str, str]]


def invoke_adapter_cli(slug: str, *args: str, token: str) -> subprocess.CompletedProcess[str]:
    database = os.environ["CUBEPLEX_DATABASE__NAME"]
    assert os.environ["ENV_FOR_DYNACONF"] == "test" and database.startswith("cubeplex_test")
    command = [
        sys.executable,
        "-m",
        "cubeplex.cli",
        "admin",
        "adapter-credential",
        "--database",
        database,
        "--org-slug",
        slug,
        "--token-stdin",
        *args,
    ]
    result = subprocess.run(
        command,
        cwd=Path(__file__).resolve().parents[2],
        input=token + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert token not in result.stdout + result.stderr
    return result


async def prepare_external(
    clients: Clients, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str, dict[str, Any]]:
    (admin, ws, _), (member, _, _) = clients
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    draft: dict[str, Any] = {"name": "writer", "model_id": "pro", "system_prompt": "private"}
    draft["tools"] = ["read_task_inbox"]
    role = (await admin.post(base + "/agents", json=draft)).json()["id"]
    path = base + "/agents/" + role
    await admin.post(path + "/publish", json={"name": "v1"})
    policy = await admin.put(
        path + "/policy",
        json={
            "enabled": True,
            "allowed_user_ids": [],
            "allowed_tools": ["read_task_inbox"],
        },
    )
    assert policy.is_success, policy.text
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    parent = (
        await member.post(
            f"{base}/conversations/{cid}/messages",
            json={"content": "private", "client_message_id": "new"},
        )
    ).json()
    return role, cid, parent


async def connected_worker(
    clients: Clients, monkeypatch: pytest.MonkeyPatch, kind: str, endpoint: str, **settings: Any
) -> tuple[str, str, dict[str, Any], str]:
    __tracebackhide__ = True
    (admin, ws, _), (member, _, uid) = clients
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    payload = {
        "name": "remote",
        "kind": kind,
        "endpoint": endpoint,
        "api_key": "test-key",
        "enabled": True,
        "member_access": "selected",
        "allowed_user_ids": [uid, clients[0][2]],
        **settings,
    }
    conn = await admin.post(base + "/external-agents", json=payload)
    assert conn.is_success
    key = conn.json()["id"]
    path = base + "/external-workers"
    role = await admin.post(
        path, json={"name": "writer", "connection_id": key, "description": "search"}
    )
    assert role.is_success, role.text
    agent = role.json()["id"]
    assert (await admin.post(path + "/" + agent + "/publish")).is_success
    conv = await create_worker_conversation(member, base + "/conversations", external_id=agent)
    assert conv.is_success, conv.text
    cid = conv.json()["id"]
    parent = await member.post(
        f"{base}/conversations/{cid}/messages",
        json={"content": "private", "client_message_id": "new"},
    )
    assert parent.is_success, parent.text
    return agent, cid, parent.json(), base + "/external-agents/" + key


async def claim_external(
    session_factory: async_sessionmaker[AsyncSession], record: dict[str, Any], *, root: bool = False
) -> ExecutionLease:
    async with session_factory.begin() as db:
        row = await db.get(ExecutionAttempt, record["attempt_id"])
        assert row
        queue = "interactive" if root else "external"
        assert row.queue == (f"flow.{queue}" if row.requires_flow else queue)
        row.queue = row.id
        repo = ExecutionAttemptRepository(db)
        cmd = await repo.reserve(row.queue)
        assert cmd
        lease = await repo.claim(cmd)
        assert lease
    return lease
