"""Conversation stream high-water marks must follow commit order."""

import asyncio
import json

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.streams.conversation_events import append_event
from tests.e2e.conftest import create_worker_conversation


@pytest.mark.asyncio
async def test_commit_order_and_retry(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, workspace = member_client
    cid = (await client.post(f"/api/v1/ws/{workspace}/conversations")).json()["id"]
    from cubeplex.models.public_id import generate_public_id

    keys = {name: generate_public_id("cevt") for name in ("one", "two", "three")}
    async with session_factory() as first, session_factory() as second:

        async def submit(db: AsyncSession, key: str) -> int:
            return await append_event(db, cid, event_type="run_queued", data={}, event_id=keys[key])

        assert await submit(first, "one") == 1
        await first.rollback()
        assert await submit(first, "one") == 1
        other = asyncio.create_task(submit(second, "two"))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(other), timeout=0.2)
        await first.commit()
        assert await asyncio.wait_for(other, timeout=5) == 2
        await second.commit()
        assert await submit(first, "one") == 1
        assert await submit(first, "three") == 3


@pytest.mark.asyncio
async def test_snapshot_resumes_only_visible_events_and_stops_when_revoked(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from cubeplex.auth.dependencies import request_context
    from cubeplex.config import config
    from cubeplex.models import Conversation, Membership, User
    from cubeplex.streams.conversation_view import ConversationView

    client, workspace = member_client
    base = f"/api/v1/ws/{workspace}/conversations"

    original = config.get("multi_agent.workspace_ids", [])
    config.set("multi_agent.workspace_ids", [workspace])
    try:
        cid = (await create_worker_conversation(client, base)).json()["id"]
        async with session_factory() as db:
            conv = await db.get(Conversation, cid)
            assert conv
            conv.event_cursor = 9007199254740991
            await db.commit()
            initial = await client.get(f"{base}/{cid}/bootstrap")
            assert initial.json().get("cursor") == "9007199254740991"
            stream_url = f"{base}/{cid}/stream"
            assert (
                await client.get(stream_url, headers={"Last-Event-ID": "1-0"})
            ).status_code == 400
            assert (await client.get(stream_url, headers={"Last-Event-ID": "1"})).status_code == 409
            user = await db.get(User, conv.creator_user_id)
            assert user
            ctx = await request_context(workspace, user, db)
            view = ConversationView(cid, ctx)

            async def publish(task: str, actor: str, kind: str) -> None:
                await append_event(
                    db,
                    cid,
                    event_type=kind,
                    data={"approval_id": "appr", "version": 1},
                    actor_user_id=actor,
                    task_id=task,
                    attempt_id=task,
                )
                await db.commit()

            await publish("A", user.id, "run_queued")
            await publish("B", user.id, "approval_requested")
            await publish("C", "other", "approval_requested")
            await publish("A", user.id, "run_completed")
            frames = view.stream(int(initial.json()["cursor"]))
            first = await anext(frames)
            assert first.startswith("id: 9007199254740992\n")
            await frames.aclose()
            resumed = view.stream(9007199254740992)
            second = await anext(resumed)
            assert second.startswith("id: 9007199254740993\n")
            event = json.loads(second.split("data: ")[1])
            assert event["sequence"] == "9007199254740993"
            assert event["type"] == "approval_requested"
            assert (await anext(resumed)).startswith("id: 9007199254740995\n")
            assert (await anext(resumed)).startswith(": heartbeat")
            await resumed.aclose()
            snapshot = await view.snapshot()
            assert snapshot["cursor"] == "9007199254740995"
            assert [p["task_id"] for p in snapshot["pending_approvals"]] == ["B"]
            only_a = ConversationView(cid, ctx, task_id="A")
            assert not (await only_a.snapshot())["pending_approvals"]
            filtered = only_a.stream(9007199254740992)
            assert (await anext(filtered)).startswith("id: 9007199254740995\n")
            await publish("B", user.id, "approval_resolved")
            assert not (await view.snapshot())["pending_approvals"]
            await publish("A", user.id, "run_queued")
            membership = await db.get(Membership, (user.id, workspace))
            assert membership
            await db.delete(membership)
            await db.commit()
            assert json.loads((await anext(filtered)).split("data: ")[1]) == {
                "type": "access_revoked"
            }
            with pytest.raises(StopAsyncIteration):
                await anext(filtered)
    finally:
        config.set("multi_agent.workspace_ids", original)


@pytest.mark.asyncio
async def test_bootstrap_and_history_expose_only_actor_runs(
    member_client: tuple[httpx.AsyncClient, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cubeloop.providers.base import AssistantMessage, TextContent

    from cubeplex.agents.checkpointer import shared_checkpointer
    from cubeplex.config import config

    client, workspace = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [workspace])
    base = f"/api/v1/ws/{workspace}/conversations"
    cid = (await create_worker_conversation(client, base)).json()["id"]
    path = f"{base}/{cid}"
    response = await client.post(
        f"{path}/messages",
        json={"content": "hello", "agent_id": "supervisor", "client_message_id": cid},
    )
    assert response.status_code == 200, response.text
    run_id = response.json()["run_id"]
    queued = (await client.get(f"{path}/bootstrap")).json()
    assert [m["content"][0]["text"] for m in queued["messages"]] == ["hello"]
    assert queued["messages"][0]["run_id"] == run_id
    async with shared_checkpointer() as cp:
        await cp.append(
            response.json()["session_id"],
            [
                AssistantMessage(
                    content=[TextContent(text="visible")], run_id=run_id, timestamp=1.0
                ),
                AssistantMessage(
                    content=[TextContent(text="private")], run_id="another", timestamp=2.0
                ),
                AssistantMessage(content=[TextContent(text="orphan")], timestamp=3.0),
            ],
        )
    snapshot = (await client.get(f"{path}/bootstrap")).json()
    assert snapshot["cursor"] == "1"
    assert [r["run_id"] for r in snapshot["active_runs"]] == [run_id]
    assert snapshot["active_runs"] == snapshot["roots"]
    page = (await client.get(f"{path}/messages", params={"limit": 1})).json()
    assert not page["has_more"]
    assert page["messages"] == snapshot["messages"]
    assert [m["content"][0]["text"] for m in page["messages"]] == ["visible"]
