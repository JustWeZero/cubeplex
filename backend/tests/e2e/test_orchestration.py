"""Task controls operate on authorized branches, independently of foreground turns."""

import asyncio
from typing import Any, Literal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from tests.e2e.conftest import create_worker_conversation, publish_test_worker


async def test_cancel_branch(
    member_client: tuple[httpx.AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    worker_id = await publish_test_worker(ws)
    cid = (await create_worker_conversation(client, f"{base}/conversations")).json()["id"]
    path = f"{base}/conversations/{cid}"
    goal = {"client_message_id": cid, "content": "report"}
    root = (await client.post(f"{path}/messages", json=goal)).json()
    assert root.get("task_id")
    assert (await client.post(f"{path}/messages", json=goal)).json() == root
    tasks = f"{base}/tasks/{root['task_id']}"
    body = {"client_message_id": "child", "content": "collect", "agent_id": worker_id}
    child = await client.post(f"{tasks}/delegate", json=body)
    assert child.status_code == 200, child.text
    assert child.json()["parent_task_id"] == root["task_id"]
    assert (await client.post(f"{tasks}/delegate", json=body)).json() == child.json()
    other = (
        await client.post(f"{path}/messages", json={**goal, "client_message_id": cid + "-other"})
    ).json()
    expected = {"goal_revision": 1, "attempt_id": root["attempt_id"]}
    raced, stopped = await asyncio.gather(
        client.post(f"{tasks}/delegate", json={**body, "client_message_id": "racing-child"}),
        client.post(f"{tasks}/cancel", json=expected),
    )
    assert stopped.status_code == 200
    assert raced.status_code in {200, 409}
    assert (await client.post(f"{tasks}/cancel", json=expected)).status_code == 200
    snapshot = (await client.get(f"{path}/bootstrap")).json()
    assert {t["task_id"]: t["status"] for t in snapshot["tasks"]} == {
        root["task_id"]: "cancelled",
        child.json()["task_id"]: "cancelled",
        other["task_id"]: "queued",
        **({raced.json()["task_id"]: "cancelled"} if raced.is_success else {}),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidate", ["retry", "cancel", "revise", "expiry", "cancel_root"])
async def test_dependencies_and_retry(
    invalidate: str,
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    worker_id = await publish_test_worker(ws)
    cid = (await create_worker_conversation(client, f"{base}/conversations")).json()["id"]
    root = (
        await client.post(
            f"{base}/conversations/{cid}/messages",
            json={"client_message_id": cid, "content": "coordinate"},
        )
    ).json()
    path = f"{base}/tasks"

    async def child(key: str, **deps: list[str]) -> dict[str, Any]:
        res = await client.post(
            f"{path}/{root['task_id']}/delegate",
            json={
                "agent_id": worker_id,
                "client_message_id": key,
                "content": key,
                **deps,
            },
        )
        assert res.status_code == 200, res.text
        return res.json()

    a = await child("evidence")
    b = await child("report", start_after=[a["task_id"]])
    c = await child("prepare", submit_after=[a["task_id"]])
    assert b["status"] == "blocked" and c["status"] == "queued"

    async def finish(task: dict[str, Any], status: Literal["completed", "failed"]) -> None:
        async with session_factory.begin() as session:
            row = await session.get(ExecutionAttempt, task["attempt_id"])
            assert row
            row.queue = uuid4().hex
            repo = ExecutionAttemptRepository(session)
            cmd = await repo.reserve(row.queue)
            assert cmd
            lease = await repo.claim(cmd)
            assert lease and await repo.start(lease)
            assert await repo.finish(lease, status)
            assert not await repo.finish(lease, status)

    async def current(task: dict[str, Any]) -> dict[str, Any]:
        return (await client.get(f"{path}/{task['task_id']}")).json()

    await finish(c, "completed")
    assert (await current(c))["status"] == "preparing"
    if invalidate == "cancel_root":
        failed = await child("already failed")
        await finish(failed, "failed")
        control = {"attempt_id": root["attempt_id"], "goal_revision": 1}
        response = await client.post(f"{path}/{root['task_id']}/cancel", json=control)
        assert response.status_code == 200, response.text
        assert (await current(failed))["status"] == "failed"
        for item in (a, b, c):
            assert (await current(item))["status"] == "cancelled"
            async with session_factory() as db:
                attempt = await db.get(ExecutionAttempt, item["attempt_id"])
                assert attempt and attempt.status == "cancelled"
        return
    if invalidate != "retry":
        if invalidate == "expiry":
            from datetime import UTC, datetime, timedelta

            async with session_factory.begin() as db:
                future = datetime.now(UTC) + timedelta(hours=1)
                repo = ExecutionAttemptRepository(db, clock=lambda: future)
                for item in (b, c):
                    row = await db.get(ExecutionAttempt, item["attempt_id"])
                    assert row
                    row.queue = uuid4().hex
                    assert await repo.reserve(row.queue) is None
        else:
            control = {"attempt_id": a["attempt_id"], "goal_revision": 1}
            if invalidate == "revise":
                control["content"] = "replacement"
            assert (
                await client.post(f"{path}/{a['task_id']}/{invalidate}", json=control)
            ).status_code == 200
        assert (await current(b))["status"] == "failed"
        assert (await current(c))["status"] == "failed"
        return
    await finish(a, "failed")
    assert (await current(b))["status"] == "blocked"
    url = f"{path}/{a['task_id']}/retry"
    body = {"attempt_id": a["attempt_id"], "goal_revision": 1}
    retry = (await client.post(url, json=body)).json()
    assert retry["attempt_id"] != a["attempt_id"]
    assert (await client.post(url, json=body)).json() == retry
    from cubeplex.auth.dependencies import request_context
    from cubeplex.models import Conversation, User
    from cubeplex.streams.conversation_view import ConversationView

    graph_url = f"{base}/conversations/{cid}/graph"
    before = (await client.get(graph_url)).json()
    other = (
        await client.post(
            f"{base}/conversations/{cid}/messages",
            json={"content": "second", "client_message_id": "other", "instance_policy": "new"},
        )
    ).json()
    await finish(retry, "completed")
    restored = (await client.get(graph_url)).json()
    bootstrap = (await client.get(f"{base}/conversations/{cid}/bootstrap")).json()
    assert restored["tasks"] == bootstrap["tasks"]
    assert restored["cursor"] == bootstrap["cursor"]
    assert any(t["task_id"] == other["task_id"] for t in restored["tasks"])
    async with session_factory() as db:
        conv = await db.get(Conversation, cid)
        assert conv
        user = await db.get(User, conv.creator_user_id)
        assert user
        view = ConversationView(cid, await request_context(ws, user, db))
    import json
    from contextlib import aclosing

    events = view.stream(int(before["cursor"]))
    seen: set[str] = set()
    async with aclosing(events):
        async for frame in events:
            if frame.startswith(":"):
                break
            event = json.loads(frame.split("data: ")[1])
            if "result" in event["data"]:
                ref = event["data"]["result_ref"]
                assert event["data"]["result"] == (await client.get(f"{base}/results/{ref}")).json()
                seen.add(ref)
    assert seen == {t["result_ref"] for t in restored["tasks"] if t["result_ref"]}
    assert len(seen) == 2
    historical = (await client.get(f"{base}/conversations/{cid}/runs/{a['run_id']}/graph")).json()
    assert {row["task_id"] for row in historical["tasks"]} == {
        root["task_id"],
        a["task_id"],
        b["task_id"],
        c["task_id"],
    }
    assert (await current(c))["status"] == "completed"
    assert (await current(b))["status"] == "queued"


async def test_authorized_inbox(
    member_client: tuple[httpx.AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    cid = (await create_worker_conversation(client, f"{base}/conversations")).json()["id"]

    async def create(key: str) -> str:
        row = (
            await client.post(
                f"{base}/conversations/{cid}/messages",
                json={"content": key, "client_message_id": cid + key, "instance_policy": "new"},
            )
        ).json()
        return str(row["task_id"])

    sender = await create("producer")
    receiver = await create("consumer")
    source = f"{base}/tasks/{sender}"
    target = f"{base}/tasks/{receiver}"
    publication = {"client_message_id": "one", "topic": "facts", "content": "finding"}
    earlier = await create("earlier")
    earlier_path = f"{base}/tasks/{earlier}"
    cutoff = (await client.post(earlier_path + "/publish", json=publication)).json()
    missed = (
        await client.post(
            earlier_path + "/publish",
            json={**publication, "client_message_id": "two", "content": "backfilled"},
        )
    ).json()
    first = await client.post(source + "/publish", json=publication)
    assert first.status_code == 200, first.text
    for topic in ("facts", None):
        assert (
            await client.post(
                target + "/subscribe", json={"source_task_id": sender, "topic": topic, "after": 0}
            )
        ).status_code == 200
    assert (await client.post(source + "/publish", json=publication)).json() == first.json()
    inbox = (await client.get(target + "/messages")).json()
    assert [m["content"] for m in inbox] == ["finding"]
    assert "result_ref" not in inbox[0]
    request = await client.post(
        target + "/request",
        json={"client_message_id": "ask", "recipient_task_id": sender, "content": "why?"},
    )
    assert request.status_code == 200, request.text
    url = source + "/reply"
    response = {
        "client_message_id": "response",
        "request_id": request.json()["message_id"],
        "content": "because",
    }
    assert (await client.post(url, json=response)).status_code == 200
    assert (
        await client.post(url, json={**response, "client_message_id": "twice"})
    ).status_code == 409
    assert [m["content"] for m in (await client.get(target + "/messages")).json()] == [
        "finding",
        "because",
    ]

    path = f"{base}/conversations/{cid}"
    graph = (await client.get(path + "/graph")).json()
    snapshot = (await client.get(path + "/bootstrap")).json()
    assert graph["cursor"] == snapshot["cursor"]
    assert graph["links"] == snapshot["links"]
    assert sorted(link["kind"] for link in graph["links"]) == [
        "publish",
        "reply",
        "request",
        "subscribe",
        "subscribe",
    ]
    filtered = (await client.get(path + "/graph", params={"root_task_id": receiver})).json()
    assert [task["task_id"] for task in filtered["tasks"]] == [receiver]
    assert filtered["links"] == []
    assert [run["task_id"] for run in filtered["attempts"]] == [receiver]

    # A subscription can deliver an older publication behind the page cursor.
    current = (await client.get(target + "/messages")).json()
    cursor = current[-1]["sequence"]
    subscription = {"source_task_id": earlier, "after": int(cutoff["sequence"])}
    assert (await client.post(target + "/subscribe", json=subscription)).is_success
    assert not (await client.get(target + "/messages", params={"after": cursor})).json()
    page = (await client.get(target + "/messages", params={"after": subscription["after"]})).json()
    seen = {item["message_id"] for item in current}
    assert [item["message_id"] for item in page if item["message_id"] not in seen] == [
        missed["message_id"]
    ]

    old = await client.post(
        target + "/request",
        json={"client_message_id": "obsolete", "recipient_task_id": sender, "content": "old?"},
    )
    task = (await client.get(target)).json()
    revised = await client.post(
        target + "/revise",
        json={"attempt_id": task["attempt_id"], "goal_revision": 1, "content": "new"},
    )
    assert revised.status_code == 200
    stale = await client.post(
        url, json={**response, "client_message_id": "stale", "request_id": old.json()["message_id"]}
    )
    assert stale.status_code == 409


async def test_goal_revision_fences_old_controls(
    member_client: tuple[httpx.AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    cid = (await create_worker_conversation(client, f"{base}/conversations")).json()["id"]
    path = f"{base}/conversations/{cid}"
    original = (
        await client.post(f"{path}/messages", json={"client_message_id": cid, "content": "old"})
    ).json()
    endpoint = f"{base}/tasks/{original['task_id']}"
    old_control = {"attempt_id": original["attempt_id"], "goal_revision": 1}
    update = {**old_control, "content": "revised"}
    new = await client.post(endpoint + "/revise", json=update)
    assert new.status_code == 200, new.text
    assert new.json()["goal_revision"] == 2 and new.json()["goal"] == "revised"
    assert new.json()["task_id"] == original["task_id"]
    assert new.json()["attempt_id"] != original["attempt_id"]
    assert (await client.post(endpoint + "/revise", json=update)).json() == new.json()
    assert (await client.post(endpoint + "/cancel", json=old_control)).status_code == 409
    assert (await client.post(endpoint + "/retry", json=old_control)).status_code == 409
    assert (
        await client.post(endpoint + "/revise", json={**update, "content": "other"})
    ).status_code == 409
    assert (await client.get(path + "/bootstrap")).json()["tasks"] == [new.json()]


async def test_wake_completed_inbox_once(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    cid = (await create_worker_conversation(client, base + "/conversations")).json()["id"]
    path = f"{base}/conversations/{cid}"

    async def submit(label: str) -> dict[str, Any]:
        return dict(
            (
                await client.post(
                    path + "/messages",
                    json={
                        "content": label,
                        "client_message_id": cid + label,
                        "instance_policy": "new",
                    },
                )
            ).json()
        )

    source = await submit("source")
    target = await submit("consumer")
    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, target["attempt_id"])
        assert attempt
        attempt.queue = uuid4().hex
        repo = ExecutionAttemptRepository(db)
        cmd = await repo.reserve(attempt.queue)
        assert cmd
        lease = await repo.claim(cmd)
        assert lease and await repo.start(lease)
        assert await repo.finish(lease, "completed")
    consumer = f"{base}/tasks/{target['task_id']}"
    producer = f"{base}/tasks/{source['task_id']}"
    assert (
        await client.post(consumer + "/subscribe", json={"source_task_id": source["task_id"]})
    ).status_code == 200
    update = {"client_message_id": "news", "content": "evidence", "topic": "facts"}
    request = {
        "client_message_id": "ask",
        "recipient_task_id": target["task_id"],
        "content": "review",
    }

    async def wakes() -> list[dict[str, Any]]:
        snapshot = (await client.get(path + "/bootstrap")).json()
        return [t for t in snapshot["tasks"] if t["follows"] == target["task_id"]]

    expired = {**request, "client_message_id": "late", "expires_at": "2000-01-01T00:00:00Z"}
    assert (await client.post(producer + "/request", json=expired)).status_code == 200
    assert not await wakes()
    monkeypatch.setitem(config.multi_agent, "max_queued_per_workspace", 1)
    assert (await client.post(producer + "/publish", json=update)).status_code == 200
    assert not await wakes()
    monkeypatch.setitem(config.multi_agent, "max_queued_per_workspace", 32)
    from sqlalchemy import text

    from cubeplex.models import AgentTask, User
    from cubeplex.services.orchestration.wake import recover_inbox

    # A renewing worker holds the actor before it takes the conversation lock.
    async with session_factory.begin() as holder:
        owner = await holder.get(AgentTask, target["task_id"])
        assert owner
        await holder.get(User, owner.actor_user_id, with_for_update={"key_share": True})
        async with session_factory.begin() as db:
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            await recover_inbox(db)
    assert not await wakes()
    async with session_factory.begin() as db:
        await ExecutionAttemptRepository(db).reserve("agent")
    assert len(await wakes()) == 1
    for _ in range(2):
        assert (await client.post(producer + "/publish", json=update)).status_code == 200
        assert (await client.post(producer + "/request", json=request)).status_code == 200
    assert len(await wakes()) == 1
    wake = (await wakes())[0]
    history = (await client.get(path + "/bootstrap")).json()["messages"]
    assert not any(m.get("run_id") == wake["run_id"] for m in history)
    assert wake["instance_id"] == target["instance_id"]
    assert (await client.get(consumer)).json()["status"] == "completed"
    async with session_factory.begin() as db:
        active = await db.get(ExecutionAttempt, wake["attempt_id"])
        assert active and active.queue == "agent"
        active.queue = uuid4().hex
        repo = ExecutionAttemptRepository(db)
        cmd = await repo.reserve(active.queue)
        assert cmd
        lease = await repo.claim(cmd)
        assert lease and await repo.start(lease)
        assert await repo.finish(lease, "failed")
    assert (await client.post(producer + "/request", json=request)).status_code == 200
    assert (
        await client.post(producer + "/publish", json={**update, "client_message_id": "more"})
    ).status_code == 200
    assert [t["status"] for t in await wakes()] == ["failed"]


async def test_reconcile_unknown_run(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    cid = (await create_worker_conversation(client, base + "/conversations")).json()["id"]
    url = f"{base}/conversations/{cid}/messages"
    task = (await client.post(url, json={"content": "one", "client_message_id": "one"})).json()
    async with session_factory.begin() as db:
        a = await db.get(ExecutionAttempt, task["attempt_id"])
        assert a
        queue = a.queue = uuid4().hex
        now = datetime.now(UTC)
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        cmd = await repo.reserve(queue)
        assert cmd
        lease = await repo.claim(cmd)
        assert lease and await repo.start(lease)
        now += timedelta(seconds=65)
        assert await repo.reserve(queue) is None
    endpoint = f"{base}/tasks/{task['task_id']}"
    control = {"goal_revision": 1, "attempt_id": task["attempt_id"]}
    assert (await client.get(endpoint)).json()["status"] == "reconciling"
    assert (await client.post(endpoint + "/retry", json=control)).status_code == 409
    assert (await client.post(endpoint + "/cancel", json=control)).json()["status"] == "cancelled"
    next_task = (
        await client.post(
            url,
            json={
                "content": "two",
                "client_message_id": "two",
                "recipient_instance_id": task["instance_id"],
            },
        )
    ).json()
    async with session_factory.begin() as db:
        b = await db.get(ExecutionAttempt, next_task["attempt_id"])
        assert b
        b.queue = queue
        repo = ExecutionAttemptRepository(db)
        cmd = await repo.reserve(queue)
        assert cmd and cmd.attempt_id == b.id
        assert not await repo.finish(lease, "completed")
