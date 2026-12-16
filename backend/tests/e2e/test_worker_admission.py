"""A retried worker message cannot change its target or restart locally."""

import pytest
from fastapi.testclient import TestClient

from cubeplex.config import config
from tests.e2e.conftest import DEFAULT_WS_ID


def test_worker_message_binds_once(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    base = f"/api/v1/ws/{DEFAULT_WS_ID}/conversations"
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [DEFAULT_WS_ID])
    created = client.post(base, params={"multi_agent": True})
    assert created.status_code == 201
    path = f"{base}/{created.json()['id']}/messages"
    body = {"client_message_id": created.json()["id"], "content": "hello", "agent_id": "supervisor"}
    first = client.post(path, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "queued"
    assert client.post(path, json=body).json() == first.json()
    for field, value in (
        ("agent_id", "other"),
        ("instance_policy", "new"),
        ("recipient_instance_id", "other"),
        ("task_id", "other"),
        ("goal_revision", 2),
    ):
        assert client.post(path, json={**body, field: value}).status_code == 409
    assert client.post(path, json={**body, "actor_user_id": "other"}).status_code == 422
