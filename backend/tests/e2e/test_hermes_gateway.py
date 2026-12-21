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
from tests.e2e.external_fixtures import (
    Clients,
    claim_external,
    connected_worker,
    publish_specialist,
)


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
    role, cid, parent, specialist = await connected_worker(
        four_layer_admin_and_member,
        monkeypatch,
        "hermes",
        endpoint,
        api_key=os.environ["CUBEPLEX_TEST_HERMES_KEY"],
        live=True,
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
            await publish_specialist(admin, specialist, live=True, timeout_seconds=1)
            parent = (
                await member.post(
                    f"/api/v1/ws/{ws}/conversations/{cid}/messages",
                    json={"content": action, "client_message_id": action, "instance_policy": "new"},
                )
            ).json()
            await claim_external(session_factory, parent, root=True)
            url = f"{tasks}/{parent['task_id']}/external"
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


async def test_hermes_follow_up_and_independent_goal(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import httpx
    import respx

    from cubeplex.workers.step import execute_step
    from tests.unit.test_hermes import capabilities

    endpoint = "https://10.2.3.5"
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    role, cid, parent, _ = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "hermes", endpoint, remote_profile="research"
    )
    base = f"/api/v1/ws/{ws}"
    tasks = base + "/tasks"
    first = ""
    sessions: list[str] = []
    for action in ("first", "follow", "changed", "new-goal"):
        if action == "new-goal":
            parent = (
                await member.post(
                    f"{base}/conversations/{cid}/messages",
                    json={"content": action, "instance_policy": "new", "client_message_id": action},
                )
            ).json()
        url = f"{tasks}/{parent['task_id']}/external"
        body = {"client_message_id": action, "content": action, "agent_id": role}
        if action in ("follow", "changed"):
            body["continue_task_id"] = first
            assert (await admin.post(url, json=body)).status_code == 404
        child = (await member.post(url, json=body)).json()
        if not first:
            first = child["task_id"]
        path = f"{tasks}/{child['task_id']}"
        run_id = "run_" + action
        run_url = endpoint + "/v1/runs/" + run_id
        info = capabilities()
        info["profile"] = "other" if action == "changed" else "research"
        if action == "changed":
            with respx.mock as network:
                network.get(endpoint + "/v1/capabilities").respond(json=info)
                await execute_step(await claim_external(session_factory, child))
                assert [call.request.method for call in network.calls] == ["GET"]
            assert (await member.get(path + "/external")).json()["state"] == "denied"
            continue
        info["features"].update(tool_progress_events=True, run_events_sse=action != "new-goal")

        def submit(request: httpx.Request, run_id: str = run_id) -> httpx.Response:
            sessions.append(json.loads(request.content)["session_id"])
            return httpx.Response(202, json={"run_id": run_id})

        def status(
            request: httpx.Request, run_id: str = run_id, action: str = action
        ) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "run_id": run_id,
                    "session_id": sessions[-1],
                    "status": "completed",
                    "output": "answer " + action,
                },
            )

        with respx.mock as network:
            network.get(endpoint + "/v1/capabilities").respond(json=info)
            submission = network.post(endpoint + "/v1/runs").mock(side_effect=submit)
            if action == "first":
                event = {"run_id": run_id, "event": "tool.started", "preview": "private"}
                network.get(run_url + "/events").respond(
                    headers={"content-type": "text/event-stream"},
                    text=f"data: {json.dumps(event)}\n\n",
                )
            elif action == "follow":
                network.get(run_url + "/events").mock(side_effect=httpx.ReadTimeout)
            network.get(run_url).mock(side_effect=status)
            await execute_step(await claim_external(session_factory, child))
            assert submission.call_count == 1
        assert (await member.get(path)).json()["result"] == "answer " + action
        evidence = (await member.get(path + "/external")).json()
        assert evidence["remote_id_received"] and "private" not in json.dumps(evidence)
        events = evidence["workflow_events"]
        assert [e["event"] for e in events] == (
            ["run.waiting", "tool.started"] if action == "first" else ["run.waiting"]
        )
        assert all(e["elapsed_ms"] >= 0 for e in events)
    assert sessions[0] == sessions[1] != sessions[2]
