from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config

Clients = tuple[tuple[httpx.AsyncClient, str, str], tuple[httpx.AsyncClient, str, str]]


async def test_explicit_external_admission(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, uid) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    draft = {"name": "writer", "model_id": "pro", "system_prompt": "private"}
    role = (await admin.post(base + "/agents", json=draft)).json()["id"]
    path = base + "/agents/" + role
    await admin.post(path + "/publish", json={"name": "v1"})
    cid = (await member.post(base + "/conversations", params={"multi_agent": True})).json()["id"]
    root = (
        await member.post(
            f"{base}/conversations/{cid}/messages",
            json={"content": "private", "client_message_id": "new"},
        )
    ).json()["task_id"]
    url = f"{base}/tasks/{root}/external"
    body: dict[str, Any] = {
        "client_message_id": "1",
        "agent_id": role,
        "content": "public",
        "target": "writer",
    }
    assert (await member.post(url, json=body)).status_code == 403

    target = {
        "agent_id": role,
        "workspace_id": ws,
        "user_ids": [uid],
        "enabled": True,
        "endpoint": "https://service.invalid",
        "kind": "a2a",
        "credential_id": "cred-test",
    }
    monkeypatch.setitem(config.multi_agent, "external", {"writer": target})
    assert (
        await member.post(url, json={**body, "attachment": {"file_id": "foo", "version": 1}})
    ).status_code == 403
    sent = await member.post(url, json=body)
    assert sent.status_code == 200, sent.text
    task = sent.json()
    status = f"{base}/tasks/{task['task_id']}/external"
    assert (await member.post(url, json=body)).json() == task
    assert (await member.get(status)).json()["state"] == "pending"
    assert (await admin.get(status)).status_code == 404
    assert (await member.post(url, json={**body, "target": "disabled"})).status_code == 403
    assert (await member.post(url, json={**body, "content": "changed"})).status_code == 409
    assert (
        await member.post(
            f"{base}/tasks/{task['task_id']}/revise",
            json={
                "attempt_id": task["attempt_id"],
                "goal_revision": task["goal_revision"],
                "content": "changed",
            },
        )
    ).status_code == 409
