"""Opt-in integration with a dedicated Hermes gateway and scripts/dev/hermes_test_model.py."""

import asyncio
import json
import os
import subprocess
import sys
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.services.credential import CredentialService
from tests.e2e.external_fixtures import Clients, claim_external, prepare_external


@pytest.mark.skipif(
    not (os.getenv("CUBEPLEX_TEST_HERMES_ENDPOINT") and os.getenv("CUBEPLEX_TEST_HERMES_KEY")),
    reason="Requires an isolated loopback Hermes Runs server using the offline test model",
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
    assert httpx.URL(endpoint).host in ("127.0.0.1", "::1")
    (admin, ws, _), (member, _, uid) = four_layer_admin_and_member
    role, _, parent = await prepare_external(four_layer_admin_and_member, monkeypatch)
    root = await claim_external(session_factory, parent, root=True)
    async with session_factory.begin() as db:
        credentials = CredentialService(
            CredentialRepository(db, org_id=root.org_id),
            FernetBackend(parse_vault_keys(config.get("auth.vault_key"))),
            org_id=root.org_id,
            actor_user_id=uid,
        )
        credential = await credentials.stage_create(
            kind="agent_adapter", name="hermes", plaintext=os.environ["CUBEPLEX_TEST_HERMES_KEY"]
        )
    target: dict[str, Any] = {
        "agent_id": role,
        "workspace_id": ws,
        "user_ids": [uid],
        "enabled": True,
        "kind": "hermes",
        "endpoint": endpoint,
        "allow_loopback_http": True,
        "timeout_seconds": 120,
        "credential_id": credential,
    }
    # A short read timeout forces status reconciliation before the first token.
    bindings = {"hermes": target, "slow": {**target, "timeout_seconds": 1}}
    monkeypatch.setitem(config.multi_agent, "external", bindings)
    queue = uuid4().hex
    env = os.environ.copy()
    del env["CUBEPLEX_TEST_HERMES_KEY"]
    env["CUBEPLEX_MULTI_AGENT__WORKSPACE_IDS"] = "@json " + json.dumps([ws])
    env["CUBEPLEX_MULTI_AGENT__EXTERNAL"] = "@json " + json.dumps(bindings)
    worker = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "cubeplex.workers.celery_app:app",
            "worker",
            "-P",
            "solo" if os.name == "nt" else "prefork",
            "-c",
            "1",
            "-Q",
            queue,
            "-n",
            f"{queue}@%h",
            "--without-gossip",
            "--without-mingle",
        ],
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )

    def stop_worker() -> None:
        worker.terminate()
        worker.wait(timeout=20)

    request.addfinalizer(stop_worker)
    tasks = f"/api/v1/ws/{ws}/tasks"
    url = f"{tasks}/{parent['task_id']}/external"
    body = {"agent_id": role, "target": "hermes", "content": "demo-p6-first"}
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
            payload["target"] = "slow"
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
