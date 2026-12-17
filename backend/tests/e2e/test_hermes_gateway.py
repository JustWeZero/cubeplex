"""Opt-in integration with a dedicated Hermes gateway and scripts/dev/hermes_test_model.py."""

import asyncio
import json
import os
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt
from tests.e2e.celery_process import start_worker, stop_worker
from tests.e2e.external_fixtures import Clients, claim_external, connected_worker


@pytest.mark.skipif(
    not (os.getenv("CUBEPLEX_TEST_HERMES_ENDPOINT") and os.getenv("CUBEPLEX_TEST_HERMES_KEY")),
    reason="Requires an isolated private-network Hermes Runs server using the offline test model",
)
async def test_hermes_worker(
    request: pytest.FixtureRequest,
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    if not config.get("multi_agent.broker_url"):
        pytest.skip("Requires an isolated Redis broker for the external worker")
    from cubeplex.services.execution_dispatch import dispatch_one

    endpoint = os.environ["CUBEPLEX_TEST_HERMES_ENDPOINT"]
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    role, _, parent, connection = await connected_worker(
        four_layer_admin_and_member,
        monkeypatch,
        "hermes",
        endpoint,
        api_key=os.environ["CUBEPLEX_TEST_HERMES_KEY"],
        timeout_seconds=120,
    )
    await claim_external(session_factory, parent, root=True)
    queue = uuid4().hex
    env = os.environ.copy()
    del env["CUBEPLEX_TEST_HERMES_KEY"]
    env["CUBEPLEX_MULTI_AGENT__WORKSPACE_IDS"] = "@json " + json.dumps([ws])
    worker = start_worker(queue, env=env)
    request.addfinalizer(lambda: stop_worker(worker))
    tasks = f"/api/v1/ws/{ws}/tasks"
    url = f"{tasks}/{parent['task_id']}/external"
    body = {"agent_id": role, "content": "demo-p6-first"}
    attachment = {"file_id": "private", "version": 1}
    denied = await member.post(
        url, json={**body, "client_message_id": "file", "attachment": attachment}
    )
    assert denied.status_code == 403

    first: str | None = None
    for action in ("first", "continue", "cancel", "refuse", "slow"):
        payload = {**body, "client_message_id": action, "content": "demo-p6-" + action}
        if action == "continue":
            assert first
            payload["continue_task_id"] = first
        if action == "slow":
            assert (await admin.patch(connection, json={"timeout_seconds": 1})).is_success
        response = await member.post(url, json=payload)
        assert response.status_code == 200, response.text
        child = response.json()
        if action == "first":
            first = child["task_id"]
        task = f"{tasks}/{child['task_id']}"
        status = task + "/external"
        assert (await admin.get(status)).status_code == 404
        async with session_factory.begin() as db:
            attempt = await db.get(ExecutionAttempt, child["attempt_id"])
            assert attempt and attempt.queue == "external"
            attempt.queue = queue
        assert await dispatch_one(queue)
        async with asyncio.timeout(75):
            if action == "cancel":
                async with asyncio.timeout(10):
                    while not (await member.get(status)).json()["remote_id_received"]:
                        await asyncio.sleep(0.05)
                stop = await member.post(
                    task + "/cancel",
                    json={
                        "attempt_id": child["attempt_id"],
                        "goal_revision": child["goal_revision"],
                    },
                )
                assert stop.is_success
            while True:
                assert worker.poll() is None
                evidence = (await member.get(status)).json()
                result = (await member.get(task)).json()
                if result["status"] in {"completed", "failed"} or (
                    result["status"] == "cancelled" and evidence["state"] != "unknown"
                ):
                    break
                await asyncio.sleep(0.2)
        assert evidence["remote_id_received"]
        if action == "cancel":
            assert evidence["state"] == "cancelled" and result["status"] == "cancelled"
            assert result["result"] is None
        elif action == "refuse":
            assert evidence["state"] == "rejected" and result["status"] == "failed"
            assert result["result"] is None
        else:
            assert evidence["state"] == "success" and result["status"] == "completed"
            assert result["result"] == (
                "offline-done-2" if action == "continue" else "offline-done-1"
            )
