"""Two active instances cannot replace the same version twice."""

import asyncio
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.services.orchestration.files import record_transfer
from cubeplex.workers.collaboration import owned
from cubeplex.workers.files import Delete, Publish, mutate
from tests.e2e.conftest import create_worker_conversation


async def test_concurrent_publication(
    member_client_two_workspaces: tuple[httpx.AsyncClient, str, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, ws, other = member_client_two_workspaces
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws, other])
    base = f"/api/v1/ws/{ws}"
    cid = (await create_worker_conversation(client, f"{base}/conversations")).json()["id"]
    root = (
        await client.post(
            f"{base}/conversations/{cid}/messages",
            json={"client_message_id": cid, "content": "coordinate"},
        )
    ).json()
    child = (
        await client.post(
            f"{base}/tasks/{root['task_id']}/delegate",
            json={"client_message_id": cid, "content": "edit", "agent_id": "supervisor"},
        )
    ).json()

    async def start(attempt_id: str) -> ExecutionLease:
        async with session_factory.begin() as session:
            row = await session.get(ExecutionAttempt, attempt_id)
            assert row
            row.queue = uuid4().hex
            repo = ExecutionAttemptRepository(session)
            cmd = await repo.reserve(row.queue)
            assert cmd
            lease = await repo.claim(cmd)
            assert lease and await repo.start(lease)
            return lease

    parent = await start(root["attempt_id"])
    editor = await start(child["attempt_id"])
    initial = Publish(name="report", expected_version=0, content="original")
    created = await mutate(parent, "create", initial)
    assert await mutate(parent, "create", initial) == created
    results = await asyncio.gather(
        *[
            mutate(lease, "edit", Publish(name="report", expected_version=1, content=text))
            for lease, text in [(parent, "alpha"), (editor, "beta")]
        ]
    )
    assert sorted(row["outcome"] for row in results) == ["conflict", "success"]
    winner = b"alpha" if results[0]["version"] == 2 else b"beta"
    file_id = created["file_id"]
    path = f"/managed-files/{file_id}/versions"
    assert (await client.get(f"{base}{path}/2")).content == winner
    assert (await client.get(f"/api/v1/ws/{other}{path}/2")).status_code == 404
    async with session_factory.begin() as session:
        scope, task = await owned(session, parent)
        for _ in range(2):
            await record_transfer(
                scope,
                task.id,
                file_id=file_id,
                version=2,
                recipient_id="destination",
                operation_id="send",
                outcome="failed",
            )
    log = (await client.get(f"{base}/file-operations?file_id={file_id}")).json()
    assert [op["recipient_id"] for op in log if op["operation"] == "transfer"] == ["destination"]
    assert log[-1]["outcome"] == "failed" and log[-1]["version"] is None
    deleted = await mutate(editor, "delete", Delete(name="report", expected_version=2))
    assert deleted["version"] == 3
    assert (await client.get(f"{base}{path}/3")).status_code == 404
    assert (await client.get(f"{base}{path}/1")).content == b"original"
    assert (await client.get(f"{base}{path}/2")).content == winner
    assert (await client.get(f"/api/v1/ws/{other}/file-operations?file_id={file_id}")).json() == []
    async with session_factory.begin() as session:
        assert await ExecutionAttemptRepository(session).finish(parent, "completed")
    ref = (await client.get(f"{base}/tasks/{root['task_id']}")).json()["result_ref"]
    assert (await client.get(f"/api/v1/ws/{other}/results/{ref}")).status_code == 404
    with pytest.raises(PermissionError):
        await mutate(parent, "late", initial)
