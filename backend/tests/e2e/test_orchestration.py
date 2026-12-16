"""Task controls operate on authorized branches, independently of foreground turns."""

import pytest
from fastapi.testclient import TestClient

from cubeplex.config import config
from tests.e2e.conftest import DEFAULT_WS_ID


def test_cancel_branch(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [DEFAULT_WS_ID])
    base = f"/api/v1/ws/{DEFAULT_WS_ID}"
    cid = client.post(f"{base}/conversations", params={"multi_agent": True}).json()["id"]
    path = f"{base}/conversations/{cid}"
    goal = {"client_message_id": cid, "content": "report"}
    root = client.post(f"{path}/messages", json=goal).json()
    assert root.get("task_id")
    assert client.post(f"{path}/messages", json=goal).json() == root
    tasks = f"{base}/tasks/{root['task_id']}"
    body = {"client_message_id": "child", "content": "collect", "agent_id": "supervisor"}
    child = client.post(f"{tasks}/delegate", json=body)
    assert child.status_code == 200, child.text
    assert child.json()["parent_task_id"] == root["task_id"]
    assert client.post(f"{tasks}/delegate", json=body).json() == child.json()
    other = client.post(
        f"{path}/messages", json={**goal, "client_message_id": cid + "-other"}
    ).json()
    expected = {"goal_revision": 1, "attempt_id": root["attempt_id"]}
    assert client.post(f"{tasks}/cancel", json=expected).status_code == 200
    assert client.post(f"{tasks}/cancel", json=expected).status_code == 200
    snapshot = client.get(f"{path}/bootstrap").json()
    assert {t["task_id"]: t["status"] for t in snapshot["tasks"]} == {
        root["task_id"]: "cancelled",
        child.json()["task_id"]: "cancelled",
        other["task_id"]: "queued",
    }
