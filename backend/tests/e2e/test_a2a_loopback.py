"""Opt in with CUBEPLEX_TEST_A2A_LOOPBACK=1 and the local A2A protocol test server."""

import asyncio
import json
import os
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt, ExternalOperation
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.workers.files import Publish, mutate
from tests.e2e.celery_process import start_worker, stop_worker
from tests.e2e.external_fixtures import Clients, claim_external, prepare_external


@pytest.mark.skipif(
    os.getenv("CUBEPLEX_TEST_A2A_LOOPBACK") != "1",
    reason="requires the local A2A protocol test server on 127.0.0.1:9999",
)
async def test_loopback_a2a_with_independent_worker(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    if not config.get("multi_agent.broker_url"):
        pytest.skip("requires an isolated multi_agent.broker_url")
    from cubeplex.services.execution_dispatch import dispatch_one

    _, (member, ws, uid) = four_layer_admin_and_member
    role, _, parent = await prepare_external(four_layer_admin_and_member, monkeypatch)
    base = f"/api/v1/ws/{ws}"
    url = f"{base}/tasks/{parent['task_id']}/external"
    bindings = {
        "local": {
            "enabled": True,
            "agent_id": role,
            "workspace_id": ws,
            "user_ids": [uid],
            "endpoint": "http://127.0.0.1:9999",
            "kind": "a2a",
            "allow_loopback_http": True,
            "allow_anonymous": True,
            "allow_attachment": True,
            "timeout_seconds": 60,
        }
    }
    monkeypatch.setitem(config.multi_agent, "external", bindings)
    queue = uuid4().hex
    worker = start_worker(
        queue,
        env={
            **os.environ,
            "CUBEPLEX_MULTI_AGENT__WORKSPACE_IDS": "@json " + json.dumps([ws]),
            "CUBEPLEX_MULTI_AGENT__EXTERNAL": "@json " + json.dumps(bindings),
            "HTTP_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "",
        },
    )

    async def deliver(name: str, text: str, **extra: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        body = {
            "target": "local",
            "agent_id": role,
            "client_message_id": name,
            "content": text,
            **extra,
        }
        sent = await member.post(url, json=body)
        assert sent.is_success, sent.text
        child = sent.json()
        task = f"{base}/tasks/{child['task_id']}"
        async with session_factory.begin() as db:
            row = await db.get(ExecutionAttempt, child["attempt_id"])
            assert row and row.queue == "external"
            row.queue = queue
        assert await dispatch_one(queue)
        cancelled = False
        async with asyncio.timeout(60):
            while True:
                assert worker.poll() is None
                result = (await member.get(task)).json()
                evidence = (await member.get(task + "/external")).json()
                if name == "cancel" and not cancelled and evidence["remote_id_received"]:
                    control = {key: child[key] for key in ("attempt_id", "goal_revision")}
                    assert (await member.post(task + "/cancel", json=control)).is_success
                    cancelled = True
                if result["status"] in ("completed", "failed") or (
                    result["status"] == "cancelled" and evidence["state"] != "unknown"
                ):
                    return result, evidence
                await asyncio.sleep(0.2)

    try:
        lease = await claim_external(session_factory, parent, root=True)
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).start(lease)
        file = await mutate(
            lease, "file", Publish(name="report", content="abc", expected_version=0)
        )
        assert file["outcome"] == "success"
        refused, external = await deliver(
            "attachment",
            "/stream",
            attachment={"file_id": file["file_id"], "version": 1},
        )
        assert external["state"] == "denied" and not external["remote_id_received"]
        assert external["reason"] == "attachment_unsupported"
        assert refused["status"] == "failed" and not refused["result_ref"]
        audit = (await member.get(f"{base}/file-operations?task_id={refused['task_id']}")).json()
        assert [entry["outcome"] for entry in audit] == ["failed"]

        streamed, first = await deliver("stream", "/stream")
        assert first["state"] == "success" and streamed["result"] == "Hello from A2A"
        long, second = await deliver("long", "/long", continue_task_id=streamed["task_id"])
        assert second["state"] == "success"
        # The public status omits remote identifiers.
        async with session_factory() as db:
            start = await db.get(ExternalOperation, first["operation_id"])
            followup = await db.get(ExternalOperation, second["operation_id"])
            assert start and followup
            assert start.remote_session and followup.remote_session == start.remote_session
            assert start.remote_id and followup.remote_id and start.remote_id != followup.remote_id
        assert long["result"] is None and long["result_ref"]
        result = (await member.get(f"{base}/results/{long['result_ref']}")).json()
        assert result["data"] == "0123456789abcdef" * 512
        failed, external = await deliver("error", "/error")
        assert external["state"] == "rejected" and failed["status"] == "failed"
        assert not failed["result_ref"]
        stopped, external = await deliver("cancel", "/delay 30")
        assert stopped["status"] == external["state"] == "cancelled" and not stopped["result_ref"]
    finally:
        await asyncio.to_thread(stop_worker, worker)
