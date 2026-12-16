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
    cid = (await member.post(base + "/conversations", params={"multi_agent": True})).json()["id"]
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
