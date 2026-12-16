"""Opt-in checks for dedicated read-only Dify apps on loopback or Dify Cloud."""

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.services.credential import CredentialService
from tests.e2e.external_fixtures import Clients, claim_external, prepare_external

CLOUD_KEYS = "CUBEPLEX_TEST_DIFY_CLOUD_KEY_FILE"
LOCAL_KEYS = "CUBEPLEX_TEST_DIFY_LOOPBACK_KEY_FILE"
LOCAL_API = "CUBEPLEX_TEST_DIFY_LOOPBACK_ENDPOINT"


async def create_credential(vault: CredentialService, kind: str, source: str) -> str:
    __tracebackhide__ = True
    try:
        lines = Path(os.environ[source]).read_text(encoding="utf-8-sig").splitlines()
        keys = [
            fields[-1].strip()
            for line in lines
            if (fields := re.split("[:：]", line))[0].strip().lower() == "dify " + kind
        ]
        if len(keys) == 1 and re.fullmatch(r"app-[A-Za-z0-9_-]+", keys[0]):
            return await vault.create(kind="agent_adapter", name="dify", plaintext=keys[0])
    except Exception:
        pass
    pytest.fail("Could not provision the Dify test credential", pytrace=False)


@pytest.mark.real_llm
@pytest.mark.requires_api_key
@pytest.mark.skipif(
    not (os.getenv(CLOUD_KEYS) or os.getenv(LOCAL_KEYS)), reason="Requires dedicated Dify test apps"
)
@pytest.mark.parametrize("scenario", ["invalid", "chatflow", "agent", "workflow", "cancel"])
async def test_dify_worker(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    scenario: str,
) -> None:
    if not config.get("multi_agent.broker_url"):
        pytest.skip("Requires an isolated Redis broker")
    local = bool(os.getenv(LOCAL_KEYS))
    if os.getenv(CLOUD_KEYS) and (local or os.getenv(LOCAL_API)):
        pytest.fail("Choose either loopback or Cloud test credentials", pytrace=False)
    endpoint = os.getenv(LOCAL_API, "") if local else "https://api.dify.ai/v1"
    if local and not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/v1", endpoint):
        pytest.fail("Expected the local Dify API at http://127.0.0.1:PORT/v1", pytrace=False)
    from cubeplex.services.execution_dispatch import dispatch_one
    from cubeplex.workers.celery_app import app

    (admin, ws, _), (member, _, uid) = four_layer_admin_and_member
    role, cid, parent = await prepare_external(four_layer_admin_and_member, monkeypatch)
    root = await claim_external(session_factory, parent, root=True)
    kind = {"invalid": "workflow", "cancel": "chatflow"}.get(scenario, scenario)
    queue = uuid4().hex
    node = f"dify-{queue}@localhost"
    base = f"/api/v1/ws/{ws}"
    url = f"{base}/tasks/{parent['task_id']}/external"
    vault_key = Fernet.generate_key()

    def service(db: AsyncSession) -> CredentialService:
        return CredentialService(
            CredentialRepository(db, org_id=root.org_id),
            FernetBackend([vault_key]),
            org_id=root.org_id,
            actor_user_id=uid,
        )

    async with session_factory() as db:
        credential = await create_credential(service(db), kind, LOCAL_KEYS if local else CLOUD_KEYS)
    bindings = {
        "dify": {
            "enabled": True,
            "agent_id": role,
            "workspace_id": ws,
            "user_ids": [uid],
            "endpoint": endpoint,
            "allow_loopback_http": local,
            "kind": kind,
            "credential_id": credential,
            "variable": "url" if scenario == "workflow" else "query",
            "timeout_seconds": 120,
        }
    }

    async def deliver(content: str, previous: str | None = None) -> str:
        body: dict[str, Any] = {
            "target": "dify",
            "agent_id": role,
            "content": content,
            "client_message_id": "second" if previous else "first",
            "continue_task_id": previous,
        }
        attachment = {"file_id": "private", "version": 1}
        denied = await member.post(url, json={**body, "attachment": attachment})
        assert denied.status_code == 403
        sent = await member.post(url, json=body)
        assert sent.is_success
        child = sent.json()
        key = str(child["task_id"])
        task = f"{base}/tasks/{key}"
        status = task + "/external"
        assert (await member.post(url, json=body)).json()["task_id"] == key
        assert (await admin.get(status)).status_code == 404
        async with session_factory.begin() as db:
            attempt = await db.get(ExecutionAttempt, child["attempt_id"])
            assert attempt and attempt.queue == "external"
            attempt.queue = queue
        assert await dispatch_one(queue)
        control = {field: child[field] for field in ("attempt_id", "goal_revision")}
        stopped = False
        async with asyncio.timeout(180):
            while True:
                assert worker and worker.poll() is None
                evidence = (await member.get(status)).json()
                if scenario == "cancel" and not stopped and evidence["remote_id_received"]:
                    assert (await member.post(task + "/cancel", json=control)).is_success
                    stopped = True
                view = (await member.get(f"{base}/conversations/{cid}/bootstrap")).json()
                if not any(row["task_id"] == key for row in view["active_runs"]):
                    break
                await asyncio.sleep(0.1 if scenario == "cancel" else 0.4)
        result = (await member.get(task)).json()
        state = (await member.get(status)).json()
        snapshot = next(row for row in view["tasks"] if row["task_id"] == key)
        ref = result["result_ref"]
        assert snapshot["result_ref"] == ref
        assert snapshot["status"] == result["status"]
        if scenario == "invalid":
            assert state["state"] == "denied" and not state["remote_id_received"]
            assert state["reason"] == "dify_binding"
            assert result["status"] == "failed" and not ref
        elif state["state"] in ("denied", "rejected"):
            assert result["status"] == "failed" and not ref
            assert (await member.post(task + "/retry", json=control)).status_code == 409
            pytest.fail(f"Dify declined the request ({state.get('reason')})", pytrace=False)
        elif scenario == "cancel":
            assert stopped and result["status"] == "cancelled" and not ref
            assert state["state"] == "unknown"
            assert (await member.post(task + "/retry", json=control)).status_code == 409
        else:
            assert state["state"] == "success" and state["remote_id_received"]
            assert result["status"] == "completed" and ref
            path = f"{base}/results/{ref}"
            assert (await admin.get(path)).status_code == 404
            envelope = (await member.get(path)).json()
            assert envelope["producer"]["attempt_id"] == child["attempt_id"]
            assert envelope["type"] == ("json" if kind == "workflow" else "text")
            if not envelope["data"]:
                pytest.fail("Dify returned no usable output", pytrace=False)
        return key

    worker = None
    try:
        monkeypatch.setitem(config.multi_agent, "external", bindings)
        env = os.environ.copy()
        env.pop(LOCAL_KEYS, None)
        env.pop(CLOUD_KEYS, None)
        env["CUBEPLEX_AUTH__VAULT_KEY"] = vault_key.decode()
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
                "solo",
                "-Q",
                queue,
                "-n",
                node,
                "--without-gossip",
                "--without-mingle",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if kind == "workflow":
            await deliver("offline-test" if local else "https://example.com/")
        elif scenario == "cancel":
            await deliver("请不调用工具，直接列出从一到一百的正整数。")
        else:
            first = await deliver("仅做问答，不使用工具或操作业务。请用一句话回答，二加三是多少？")
            await deliver("仅做问答，不使用工具或操作业务。刚才的问题是什么？用一句话回答。", first)
    finally:
        try:
            if worker and worker.poll() is None:
                try:
                    await asyncio.to_thread(app.control.shutdown, destination=[node])
                    await asyncio.to_thread(worker.wait, 10)
                finally:
                    if worker.poll() is None:
                        worker.terminate()
                        await asyncio.to_thread(worker.wait, 10)
        finally:
            async with session_factory() as db:
                await service(db).delete(credential_id=credential)
