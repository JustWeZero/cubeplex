"""Exercise deployment-bound roles through user APIs and worker leases."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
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
    clients: Clients,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    endpoint: str,
    *,
    live: bool = False,
    **settings: Any,
) -> tuple[str, str, dict[str, Any], str]:
    __tracebackhide__ = True
    (admin, ws, _), (member, _, uid) = clients
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    payload = {
        "name": "writer",
        "description": "search",
        "protocol": kind,
        "endpoint": endpoint,
        "api_key": "test-key",
        "policy": {"member_access": "selected", "allowed_user_ids": [uid, clients[0][2]]},
        **settings,
    }
    path = base + "/external-workers"
    role = await admin.post(path, json=payload)
    assert role.is_success, role.text
    agent = role.json()["id"]
    path += "/" + agent
    await publish_specialist(admin, path, live=live)
    conv = await create_worker_conversation(member, base + "/conversations", external_id=agent)
    assert conv.is_success, conv.text
    cid = conv.json()["id"]
    parent = await member.post(
        f"{base}/conversations/{cid}/messages",
        json={"content": "private", "client_message_id": "new"},
    )
    assert parent.is_success, parent.text
    return agent, cid, parent.json(), path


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


async def publish_specialist(
    admin: httpx.AsyncClient, path: str, *, live: bool = False, **changes: Any
) -> None:
    suffix = "" if path.startswith("/api/v1/admin/") else "/manage"
    draft = (await admin.get(path + suffix)).json()["draft"]
    if changes:
        draft.update(changes)
        edit = await admin.put(path + "/draft", json=draft)
        assert edit.is_success, edit.text
    if live:
        checked = await admin.post(path + "/check")
    else:
        endpoint = draft["endpoint"].rstrip("/")
        kind = draft["protocol"]
        with respx.mock as network:
            network.route(url__startswith="http://test/").pass_through()
            if kind == "a2a":
                interface = {
                    "url": endpoint,
                    "protocolBinding": "HTTP+JSON",
                    "protocolVersion": "1.0",
                }
                network.get(endpoint + "/.well-known/agent-card.json").respond(
                    json={"supportedInterfaces": [interface], "defaultInputModes": ["text/plain"]}
                )
            elif kind == "hermes":
                from tests.unit.test_hermes import capabilities

                info = capabilities()
                info["profile"] = draft.get("remote_profile")
                network.get(endpoint + "/v1/capabilities").respond(json=info)
            else:
                mode = "advanced-chat" if kind == "chatflow" else kind
                network.get(endpoint + "/info").respond(json={"mode": mode})
                form = [
                    {"number": {"variable": k, "required": True}}
                    for k in draft.get("input_mapping", {})
                ]
                network.get(endpoint + "/parameters").respond(json={"user_input_form": form})
            checked = await admin.post(path + "/check")
    assert checked.is_success and not checked.json()["last_check"]["error"], checked.text
    published = await admin.post(path + "/publish")
    assert published.is_success, published.text
