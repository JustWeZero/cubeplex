"""Opt in with CUBEPLEX_TEST_A2A_LOOPBACK=1 and the local A2A protocol test server."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import asdict
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.workers.files import Publish, mutate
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
    from cubeplex.workers.celery_app import app

    (admin, ws, _), (member, _, uid) = four_layer_admin_and_member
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
            "timeout_seconds": 60,
        }
    }
    bindings["local-file"] = {**bindings["local"], "allow_attachment": True}
    monkeypatch.setitem(config.multi_agent, "external", bindings)
    queue = uuid4().hex
    node = f"test-{queue}@localhost"
    worker = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "cubeplex.workers.celery_app:app",
            "worker",
            "-P",
            "solo",
            "-Q",
            queue,
            "-n",
            node,
            "--without-gossip",
            "--without-mingle",
        ],
        env={
            **os.environ,
            "CUBEPLEX_MULTI_AGENT__WORKSPACE_IDS": "@json " + json.dumps([ws]),
            "CUBEPLEX_MULTI_AGENT__EXTERNAL": "@json " + json.dumps(bindings),
            "HTTP_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "",
        },
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )

    async def deliver(name: str, text: str, **extra: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        body = {
            "target": "local",
            "agent_id": role,
            "client_message_id": name,
            "content": text,
            **extra,
        }
        if name == "echo":
            assert (await admin.post(url, json=body)).status_code == 403
            attachment = {"file_id": "missing", "version": 1}
            forbidden = await member.post(url, json={**body, "attachment": attachment})
            assert forbidden.status_code == 403
        sent = await member.post(url, json=body)
        assert sent.is_success, sent.text
        child = sent.json()
        task = f"{base}/tasks/{child['task_id']}"
        assert (await member.post(url, json=body)).json() == child
        assert (await admin.get(task + "/external")).status_code == 404
        async with session_factory.begin() as db:
            row = await db.get(ExecutionAttempt, child["attempt_id"])
            assert row and row.queue == "external"
            row.queue = queue
            command = await ExecutionAttemptRepository(db).reserve(queue)
            assert command and command.attempt_id == row.id
        for _ in range(2 if name == "echo" else 1):
            await asyncio.to_thread(
                app.send_task, "cubeplex.run_step", kwargs=asdict(command), queue=queue
            )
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
            "/echo attachment",
            target="local-file",
            attachment={"file_id": file["file_id"], "version": 1},
        )
        assert external["state"] == "denied" and not external["remote_id_received"]
        assert external["reason"] == "attachment_unsupported"
        assert refused["status"] == "failed" and not refused["result_ref"]
        audit = (await member.get(f"{base}/file-operations?task_id={refused['task_id']}")).json()
        assert [entry["outcome"] for entry in audit] == ["failed"]
        echo, external = await deliver("echo", "/echo 离线验证")
        assert echo["result"] == "Echo: 离线验证" and external["state"] == "success"
        streamed, _ = await deliver("stream", "/stream", continue_task_id=echo["task_id"])
        assert streamed["result"] == "Hello from A2A"
        long, _ = await deliver("long", "/long")
        assert long["result"] is None and long["result_ref"]
        result = (await member.get(f"{base}/results/{long['result_ref']}")).json()
        assert result["data"] == "0123456789abcdef" * 512
        failed, external = await deliver("error", "/error")
        assert external["state"] == "rejected" and not failed["result_ref"]
        stopped, external = await deliver("cancel", "/delay 30")
        assert stopped["status"] == external["state"] == "cancelled" and not stopped["result_ref"]
        delayed, external = await deliver("delay", "/delay 21")
        assert delayed["result"] == "Delayed 21s" and external["state"] == "success"
    finally:
        if worker.poll() is None:
            await asyncio.to_thread(app.control.shutdown, destination=[node])
            try:
                await asyncio.to_thread(worker.wait, 10)
            except subprocess.TimeoutExpired:
                worker.terminate()
                await asyncio.to_thread(worker.wait, 10)
