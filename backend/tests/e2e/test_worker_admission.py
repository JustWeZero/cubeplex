"""A retried worker message cannot change its target or restart locally."""

import asyncio

import httpx
import pytest

from cubeplex.config import config
from tests.e2e.conftest import create_worker_conversation


async def test_worker_message_binds_once(
    member_client: tuple[httpx.AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, ws = member_client
    base = f"/api/v1/ws/{ws}/conversations"
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    created = await create_worker_conversation(client, base)
    assert created.status_code == 201
    path = f"{base}/{created.json()['id']}/messages"
    body = {"client_message_id": created.json()["id"], "content": "hello", "agent_id": "supervisor"}
    first = await client.post(path, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "queued"
    assert (await client.post(path, json=body)).json() == first.json()
    for field, value in (
        ("agent_id", "other"),
        ("instance_policy", "new"),
        ("recipient_instance_id", "other"),
        ("task_id", "other"),
        ("goal_revision", 2),
    ):
        assert (await client.post(path, json={**body, field: value})).status_code == 409
    assert (await client.post(path, json={**body, "actor_user_id": "other"})).status_code == 422


@pytest.mark.asyncio
async def test_worker_outage_bounds_new_work_but_allows_retries_and_reads(
    member_client: tuple[httpx.AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, workspace = member_client
    monkeypatch.setitem(config.multi_agent, "max_queued_per_workspace", 1)
    base = f"/api/v1/ws/{workspace}/conversations"
    paths = []
    for _ in range(2):
        created = await create_worker_conversation(client, base)
        paths.append(f"{base}/{created.json()['id']}")
    bodies = [{"client_message_id": str(i), "content": "hello"} for i in range(2)]
    responses = await asyncio.gather(
        *(
            client.post(f"{path}/messages", json=body)
            for path, body in zip(paths, bodies, strict=True)
        )
    )
    assert sorted(response.status_code for response in responses) == [200, 429]
    winner = next(i for i, response in enumerate(responses) if response.status_code == 200)
    retry = await client.post(f"{paths[winner]}/messages", json=bodies[winner])
    assert retry.json() == responses[winner].json()
    snapshot = (await client.get(f"{paths[winner]}/bootstrap")).json()
    assert snapshot["tasks"][0]["queue_wait"] == "dispatcher"
    task_path = f"/api/v1/ws/{workspace}/tasks/{retry.json()['task_id']}"
    assert (await client.get(task_path)).json()["queue_wait"] == "dispatcher"
    stop = await client.post(f"{paths[winner]}/cancel", json={"run_id": retry.json()["run_id"]})
    assert stop.status_code == 202
