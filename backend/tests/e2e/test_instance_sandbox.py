import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from cubeloop.agent.types import AgentTool
from cubeloop.hitl import ask_user_tool
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import ConversationExecutionAdmission, FileOperation, UserSandbox
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.objectstore import get_objectstore_client
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.repositories.user_sandbox import UserSandboxRepository
from cubeplex.sandbox.manager import SandboxManager
from cubeplex.workers.files import Publish, Read, mutate
from cubeplex.workers.role_tools import role_inputs
from tests.e2e.conftest import create_worker_conversation

Clients = tuple[tuple[httpx.AsyncClient, str, str], tuple[httpx.AsyncClient, str, str]]


@pytest.mark.skipif(os.getenv("CUBEPLEX_REAL_SANDBOX") != "1", reason="needs OpenSandbox")
async def test_instance_shell_isolation(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    draft = {
        "name": "writer",
        "model_id": "pro",
        "system_prompt": "write",
        "tools": ["execute", "publish_file", "read_file"],
    }
    role = (await admin.post(base + "/agents", json=draft)).json()
    path = base + "/agents/" + role["id"]
    policy = {
        "enabled": True,
        "allowed_user_ids": [],
        "allowed_tools": ["execute", "publish_file", "read_file"],
    }
    await admin.put(path + "/policy", json=policy)
    published = await admin.post(path + "/publish", json={"name": "v1"})
    assert published.status_code == 200, published.text
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    manager = SandboxManager(session_factory, backend)

    async def cleanup(attempt: ExecutionAttempt) -> None:
        async with session_factory() as db:
            repo = UserSandboxRepository(db, org_id=attempt.org_id, workspace_id=ws)
            row = await repo.get_active_by_scope(
                scope_type="instance", scope_id=attempt.instance_id
            )
            if row:
                await manager.delete_user_sandbox(row.id)

    async def shell(tool: AgentTool[Any], command: str) -> str:
        result = await tool.execute("check", tool.parameters(description="check", command=command))
        assert not result.is_error, result.content
        return str(result.content)

    async with AsyncExitStack() as stack:
        shells = []
        attempts = []
        for name in ("first", "second"):
            body = {
                "agent_id": role["id"],
                "instance_policy": "new",
                "content": "hello",
                "client_message_id": name,
            }
            receipt = (await member.post(base + f"/conversations/{cid}/messages", json=body)).json()
            async with session_factory.begin() as db:
                attempt = await db.get(ExecutionAttempt, receipt["attempt_id"])
                assert attempt
                attempt.queue = attempt.id
                repo = ExecutionAttemptRepository(db)
                command = await repo.reserve(attempt.id)
                assert command
                lease = await repo.claim(command)
                assert lease
            stack.push_async_callback(cleanup, attempt)
            attempts.append(attempt)

            _, tools, _ = await role_inputs(
                stack, lease, attempt, backend, ask_user_tool(Mock()), 10000
            )
            by_name = {tool.name: tool for tool in tools}
            assert set(by_name) == {"execute", "publish_file", "read_file"}
            if name == "first":
                op = await mutate(
                    lease, "publish", Publish(name="demo", expected_version=0, content="official")
                )
                assert op["outcome"] == "success"
                async with session_factory() as db:
                    row = await db.get(FileOperation, op["operation_id"])
                    assert row and row.object_key
                    stack.push_async_callback(get_objectstore_client().delete_file, row.object_key)
                reader = by_name["read_file"]
                ref = Read(file_id=op["file_id"], version=1)
            shells.append(by_name["execute"])
            await shell(shells[-1], f"test ! -e /workspace/demo && echo {name} >/workspace/demo")
        for name, tool in zip(("first", "second"), shells, strict=True):
            assert name in await shell(tool, "cat /workspace/demo")
        result = await reader.execute("verify", ref)
        assert "official" in str(result.content)
        await admin.put(path + "/policy", json={**policy, "allowed_tools": []})
        with pytest.raises(PermissionError):
            await shell(shells[0], "cat /workspace/demo")

        async def age(index: int, status: str, days: int) -> str:
            async with session_factory.begin() as db:
                attempt = await db.get(ExecutionAttempt, attempts[index].id)
                assert attempt
                admission = await db.get(ConversationExecutionAdmission, attempt.admission_id)
                assert admission
                old = datetime.now(UTC) - timedelta(days=days)
                attempt.status = status
                admission.run_terminal_at = None if status == "waiting" else old
                boxes = UserSandboxRepository(db, org_id=attempt.org_id, workspace_id=ws)
                box = await boxes.get_active_by_scope(
                    scope_type="instance", scope_id=attempt.instance_id
                )
                assert box
                box.last_activity_at = old
                box.in_use_until = old
                return box.id

        first = await age(0, "waiting", 20)
        second = await age(1, "failed", 8)
        await manager.cleanup_expired()
        await manager.maintain_instances()
        async with session_factory() as db:
            for key in (first, second):
                record = await db.get(UserSandbox, key)
                assert record and record.status == "running"
        await age(0, "completed", 8)
        await age(1, "failed", 15)
        await manager.maintain_instances()
        await manager.cleanup_expired()
        async with session_factory() as db:
            for key in (first, second):
                record = await db.get(UserSandbox, key)
                assert record and record.deleted_at


async def test_instance_environment(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    secret = {
        "env_name": "API_KEY",
        "secret_value": "workspace-secret",
        "hosts": ["api.example.com"],
    }
    shared = await admin.post(base + "/sandbox-env/workspace", json=secret)
    assert shared.status_code == 201, shared.text
    paths = []
    instances = []
    for name in ("alpha", "beta"):
        draft = {"name": name, "system_prompt": "help", "model_id": "pro", "tools": ["execute"]}
        role = (await admin.post(base + "/agents", json=draft)).json()
        aid = role["id"]
        path = base + "/agents/" + aid
        env = path + "/environment"
        assert (await member.post(env, json=secret)).status_code == 403
        local = await admin.post(env, json={**secret, "secret_value": name + "-secret"})
        assert local.status_code == 201, local.text
        assert "-secret" not in local.text
        grant = await admin.post(env, json={"workspace_env_id": shared.json()["id"]})
        assert grant.status_code == 201, grant.text
        ids = [grant.json()["id"], local.json()["id"]]
        paths.append(env + "/" + ids[1])
        await admin.put(
            path + "/policy",
            json={"enabled": True, "allowed_user_ids": [], "allowed_tools": ["execute"]},
        )
        if name == "beta":
            foreign = paths[0].rsplit("/", 1)[-1]
            await admin.put(path + "/draft", json={**draft, "env_ids": [foreign]})
            denied = await admin.post(path + "/publish", json={"name": "forged"})
            assert denied.status_code == 422
        saved = await admin.put(path + "/draft", json={**draft, "env_ids": ids})
        assert saved.status_code == 200, saved.text
        published = await admin.post(path + "/publish", json={"name": "first"})
        assert published.status_code == 200, published.text
        cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
        sent = await member.post(
            base + f"/conversations/{cid}/messages",
            json={
                "agent_id": aid,
                "instance_policy": "new",
                "content": "hello",
                "client_message_id": name,
            },
        )
        async with session_factory() as db:
            attempt = await db.get(ExecutionAttempt, sent.json()["attempt_id"])
            assert attempt
            instances.append(attempt)
        await admin.put(path + "/draft", json={**draft, "env_ids": []})
        changed = await admin.post(path + "/publish", json={"name": "second"})
        assert changed.status_code == 200
    from cubeplex.services.agent_env import resolve_instance_env

    async def read(index: int) -> list[Any]:
        attempt = instances[index]
        async with session_factory() as db:
            return await resolve_instance_env(db, attempt.org_id, ws, attempt.instance_id)

    first, second = await read(0), await read(1)
    assert len(first) == len(second) == 1
    assert first[0].credential_id != second[0].credential_id
    assert first[0].value is None
    from cubeplex.credentials.dependencies import build_credential_service
    from cubeplex.models import EgressRef
    from cubeplex.repositories.egress_ref import EgressRefRepository
    from cubeplex.sandbox_env.exchange_auth import SidecarIdentity
    from cubeplex.sandbox_env.injector import SandboxEnvInjector
    from cubeplex.services.egress_exchange import EgressExchangeError, EgressExchangeService

    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))

    async def mint() -> str:
        injection = SandboxEnvInjector(exchange_host="proxy").build(await read(0))
        binding = injection.bindings[0]
        async with session_factory() as db:
            await EgressRefRepository(db).add(
                EgressRef(
                    org_id=instances[0].org_id,
                    workspace_id=ws,
                    sandbox_id="box",
                    ref_hash=binding["ref_hash"],
                    bindings=[binding],
                )
            )
        return injection.env["API_KEY"]

    async def exchange(token: str) -> str:
        async with session_factory() as db:
            service = EgressExchangeService(
                ref_repo=EgressRefRepository(db),
                credentials_factory=lambda org: build_credential_service(
                    db, backend, org_id=org, actor_user_id=None
                ),
            )
            value, _ = await service.exchange(
                identity=SidecarIdentity("box"), placeholder=token, host="api.example.com"
            )
            return value

    old = await mint()
    assert "alpha-secret" not in old and await exchange(old) == "alpha-secret"
    rotated = await admin.patch(paths[0], json={"secret_value": "replacement"})
    assert rotated.status_code == 200, rotated.text
    assert (await read(0))[0].value_revision > first[0].value_revision
    assert (await read(1)) == second
    with pytest.raises(EgressExchangeError):
        await exchange(old)
    new = await mint()
    assert await exchange(new) == "replacement"
    assert (await admin.delete(paths[0])).status_code == 204
    assert (await read(0))[0].id != first[0].id
    with pytest.raises(EgressExchangeError):
        await exchange(new)
    fallback = await mint()
    assert await exchange(fallback) == "workspace-secret"
    await admin.put(
        paths[0].split("/environment")[0] + "/policy",
        json={"enabled": False, "allowed_user_ids": [], "allowed_tools": []},
    )
    with pytest.raises(EgressExchangeError):
        await exchange(fallback)
