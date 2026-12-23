"""Test the actual tools available to an executing supervisor and the caller's result API."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cubeloop.agent.types import AgentTool
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.llm.snapshot import load_llm_snapshot
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.workers.collaboration import collaboration_tools
from tests.e2e.conftest import create_worker_conversation, publish_test_worker

Clients = tuple[tuple[httpx.AsyncClient, str, str], tuple[httpx.AsyncClient, str, str]]
Sessions = async_sessionmaker[AsyncSession]


async def claim(sessions: Sessions, attempt_id: str, *, batch: bool = False) -> ExecutionLease:
    async with sessions.begin() as db:
        attempt = await db.get(ExecutionAttempt, attempt_id)
        assert attempt
        attempt.queue = uuid4().hex[:24]
        if attempt.intent.get("has_tool_jobs"):
            attempt.require_host_wait()
        now = datetime.now(UTC) + timedelta(seconds=61 if batch else 0)
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        command = await repo.reserve(attempt.queue)
        assert command
        lease = await repo.claim(command)
        assert lease
        return lease


async def tools_for(
    sessions: Sessions, member: httpx.AsyncClient, lease: ExecutionLease
) -> dict[str, AgentTool[Any]]:
    transport = member._transport
    assert isinstance(transport, httpx.ASGITransport)
    async with sessions.begin() as db:
        assert await ExecutionAttemptRepository(db).start(lease)
        snapshot = await load_llm_snapshot(db, lease.org_id, transport.app.state.encryption_backend)
    return {tool.name: tool for tool in collaboration_tools(lease, snapshot)}


async def call(tool: AgentTool[Any], **kwargs: Any) -> Any:
    result = await tool.execute(uuid4().hex, tool.parameters(**kwargs))
    return json.loads(result.content[0].text)


async def test_discover_only_authorized_publications(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (admin, ws, uid), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    draft = {
        "name": "inventory",
        "description": "Check warehouse stock",
        "model_id": "pro",
        "system_prompt": "private instructions",
    }
    expected = set()
    for index in range(9):
        created = await admin.post(base + "/agents", json=draft)
        agent = created.json()["id"]
        path = f"{base}/agents/{agent}"
        if index == 0:
            continue
        assert (await admin.post(path + "/publish", json={"name": "v1"})).is_success
        if index in (1, 2):
            policy = {"enabled": index == 1, "allowed_user_ids": [uid], "allowed_tools": []}
            assert (await admin.put(path + "/policy", json=policy)).is_success
        else:
            expected.add(agent)
            edited = {**draft, "name": "private draft"}
            assert (await admin.put(path + "/draft", json=edited)).is_success
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    root = await member.post(
        f"{base}/conversations/{cid}/messages",
        json={"content": "check stock", "client_message_id": cid},
    )
    lease = await claim(session_factory, root.json()["attempt_id"])
    tools = await tools_for(session_factory, member, lease)
    assert "list_agents" in tools
    page = await call(tools["list_agents"])
    assert len(page["agents"]) == 5 and page["next_after"]
    more = await call(tools["list_agents"], after=page["next_after"])
    assert more["next_after"] is None
    published = page["agents"] + more["agents"]
    assert len(published) == len(expected)
    assert {item["agent_id"] for item in published} == expected
    assert all(item["name"] == draft["name"] and item["version"] == 1 for item in published)
    assert all(item["description"] == draft["description"] for item in published)
    assert "private" not in str(published) and "model_id" not in str(published)


async def test_read_only_delivered_results_with_live_permissions(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cubeloop.providers.faux import FauxProvider, faux_assistant_message

    from cubeplex.workers.step import execute_step

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    draft = {
        "name": "audit",
        "model_id": "pro",
        "system_prompt": "inspect",
        "input_schema": {
            "type": "object",
            "properties": {"warehouse": {"type": "string", "default": "internal-only"}},
        },
        "output_schema": {"type": "object", "properties": {"stock": {"type": "integer"}}},
    }
    role = (await admin.post(base + "/agents", json=draft)).json()["id"]
    path = f"{base}/agents/{role}"
    assert (await admin.post(path + "/publish", json={"name": "v1"})).is_success
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    conv = f"{base}/conversations/{cid}"

    async def supervisor() -> tuple[str, dict[str, AgentTool[Any]]]:
        response = await member.post(
            conv + "/messages",
            json={
                "content": "coordinate",
                "client_message_id": uuid4().hex,
                "instance_policy": "new",
            },
        )
        lease = await claim(session_factory, response.json()["attempt_id"])
        return response.json()["task_id"], await tools_for(session_factory, member, lease)

    owner, tools = await supervisor()
    assert "read_task_result" in tools
    (published,) = (await call(tools["list_agents"]))["agents"]
    assert published.get("input_fields") == ["warehouse"]
    assert published.get("output_fields") == ["stock"]
    assert "internal-only" not in str(published)
    other, unrelated = await supervisor()
    payload = {"stock": 25, "notes": "禁止自动执行" * 1000}

    def answer(messages: Any, model: Any, prompt: str, tools: Any) -> Any:
        assert "warehouse" in prompt and '"stock"' in prompt and "changed_schema" not in prompt
        return faux_assistant_message(json.dumps(payload, ensure_ascii=False))

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        model = FauxProvider(provider_id="audit")
        model.set_responses([answer])
        return model

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    child = await member.post(
        f"{base}/tasks/{owner}/delegate",
        json={"agent_id": role, "client_message_id": "one", "content": "audit stock"},
    )
    producer = child.json()
    source = f"{base}/tasks/{producer['task_id']}"
    revised = {**draft, "output_schema": {"title": "changed_schema"}}
    assert (await admin.put(path + "/draft", json=revised)).is_success
    assert (await admin.post(path + "/publish", json={"name": "v2"})).is_success
    history = f"{base}/tasks/{owner}/replay"
    before = (await member.get(history)).json()["as_of"]
    candidates = history + "?at=1&include_candidates=true"
    recorded = (await member.get(candidates)).json()
    assert {"agent_id": role, "version": 1, "name": "audit", "candidate": True} in recorded["nodes"]
    assert "internal-only" not in str(recorded)

    assert (await call(tools["list_agents"]))["agents"] == [published]
    _, fresh = await supervisor()
    assert (await call(fresh["list_agents"]))["agents"][0]["version"] == 2
    await execute_step(await claim(session_factory, producer["attempt_id"]))
    current = (await member.get(source)).json()
    assert current["status"] == "completed" and current["result"] is None
    reference = current["result_ref"]
    assert reference not in (await member.get(history, params={"at": before})).text
    latest = await member.get(history)
    step = next(s for s in latest.json()["steps"] if s["attempt_id"] == producer["attempt_id"])
    assert datetime.fromisoformat(step["last_seen"]) > datetime.fromisoformat(step["first_seen"])
    assert reference in latest.text and "禁止自动执行" not in latest.text
    api = f"{base}/results/{reference}"
    envelope = (await member.get(api)).json()
    assert envelope["data"] == payload
    assert envelope["validation"] == {"source": "unknown", "status": "unknown"}
    assert (await admin.get(api)).status_code == 404
    assert (await member.get(f"{base}/results/missing")).status_code == 404
    read = tools["read_task_result"]
    entries = await call(tools["read_task_inbox"])
    assert entries[0]["result_ref"] == reference and "禁止自动执行" not in str(entries)
    fragments = []
    offset = 0
    while offset is not None:
        page = await call(read, result_ref=reference, offset=offset)
        assert 0 < len(page["fragment"]) <= 2048
        fragments.append(page["fragment"])
        assert len(fragments) < 10
        offset = page["next_offset"]
    assert json.loads("".join(fragments)) == envelope
    denied = await call(read, result_ref="missing")
    assert denied == {"error": "Result unavailable"}

    # A client can copy both the topic and the reference after the genuine publication.
    cursor = (await member.get(conv + "/graph")).json()["cursor"]
    subscription = {"source_task_id": producer["task_id"], "after": int(cursor)}
    assert (await member.post(f"{base}/tasks/{other}/subscribe", json=subscription)).is_success
    fake = {
        "client_message_id": "result:" + producer["attempt_id"],
        "topic": "result",
        "content": json.dumps({"result_ref": reference}),
    }
    assert (await member.post(source + "/publish", json=fake)).is_success
    messages = await call(unrelated["read_task_inbox"])
    assert messages and "result_ref" not in messages[0]
    assert await call(unrelated["read_task_result"], result_ref=reference) == denied
    # Even authentic replay to a separate root does not extend the other mandate.
    replay = {"source_task_id": producer["task_id"], "topic": "result", "after": 0}
    assert (await member.post(f"{base}/tasks/{other}/subscribe", json=replay)).is_success
    assert (await call(unrelated["read_task_inbox"]))[0]["result_ref"] == reference
    assert await call(unrelated["read_task_result"], result_ref=reference) == denied

    body = "任务证据" * 8000
    for index in range(3):
        ordinary = {"client_message_id": f"news-{index}", "topic": "facts", "content": body}
        assert (await member.post(source + "/publish", json=ordinary)).is_success
    after = int(messages[0]["sequence"])
    preview = await call(unrelated["read_task_inbox"], after=after)
    assert preview[0]["content"] == body[:600] and preview[0]["truncated"]
    assert 0 < len(preview) < 3
    more = await call(unrelated["read_task_inbox"], after=int(preview[-1]["sequence"]))
    assert len(more) + len(preview) == 3
    full = await member.get(f"{base}/tasks/{other}/messages", params={"after": after})
    assert all(item["content"] == body for item in full.json())

    second = await member.post(
        f"{base}/tasks/{owner}/delegate",
        json={"agent_id": role, "client_message_id": "two", "content": "audit another stock"},
    )
    await execute_step(await claim(session_factory, second.json()["attempt_id"]))
    assert (await member.get(f"{base}/tasks/{second.json()['task_id']}")).json()[
        "status"
    ] == "completed"

    revoked = {"enabled": False, "allowed_user_ids": [], "allowed_tools": []}
    assert (await admin.put(path + "/policy", json=revoked)).is_success
    assert role not in (await member.get(candidates)).text
    hidden = await member.get(history)
    assert reference not in hidden.text and producer["task_id"] not in hidden.text
    assert (await member.get(api)).status_code == 404
    with pytest.raises(PermissionError):
        await call(read, result_ref=reference, offset=2048)
    with pytest.raises(PermissionError):
        await call(unrelated["read_task_inbox"])
    # Restoring access must not revive a run that lost its authority.
    assert (await admin.put(path + "/policy", json={**revoked, "enabled": True})).is_success
    with pytest.raises(PermissionError):
        await call(tools["delegate_task"], agent_id=role, content="late action")


async def test_revising_read_evidence_fences_only_its_readers(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    cid = (await create_worker_conversation(client, base + "/conversations")).json()["id"]

    async def send(goal: str) -> dict[str, Any]:
        body = {"content": goal, "client_message_id": goal, "instance_policy": "new"}
        return dict((await client.post(f"{base}/conversations/{cid}/messages", json=body)).json())

    source = await send("source")
    reader = await send("reader")
    independent = await send("independent")
    endpoint = f"{base}/tasks/{source['task_id']}"
    for target in (reader, independent):
        subscription = {"source_task_id": source["task_id"]}
        path = f"{base}/tasks/{target['task_id']}/subscribe"
        assert (await client.post(path, json=subscription)).is_success
    publication = {"client_message_id": "v1", "topic": "news", "content": "old evidence"}
    assert (await client.post(endpoint + "/publish", json=publication)).is_success
    first = await claim(session_factory, reader["attempt_id"])
    other = await claim(session_factory, independent["attempt_id"])
    tools = await tools_for(session_factory, client, first)
    await tools_for(session_factory, client, other)
    assert (await call(tools["read_task_inbox"]))[0]["content"] == "old evidence"
    update = {"goal_revision": 1, "attempt_id": source["attempt_id"], "content": "new"}
    assert (await client.post(endpoint + "/revise", json=update)).is_success
    with pytest.raises(PermissionError):
        await call(tools["delegate_task"], agent_id="supervisor", content="late action")
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db)
        assert not await repo.finish(first, "completed")
        await repo.finish_stopped(first)
        assert await repo.finish(other, "completed")
    assert (await client.get(f"{base}/tasks/{reader['task_id']}")).json()["status"] == "cancelled"
    assert (await client.get(f"{base}/tasks/{independent['task_id']}")).json()[
        "status"
    ] == "completed"


async def queue_summary(
    client: httpx.AsyncClient, ws: str, session_factory: Sessions
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    base = f"/api/v1/ws/{ws}"
    worker_id = await publish_test_worker(ws)
    cid = (await create_worker_conversation(client, base + "/conversations")).json()["id"]
    path = f"{base}/conversations/{cid}"
    root = (
        await client.post(path + "/messages", json={"content": "review", "client_message_id": cid})
    ).json()
    lease = await claim(session_factory, root["attempt_id"])
    tools = await tools_for(session_factory, client, lease)
    child = await call(
        tools["delegate_task"], content="stock", agent_id=worker_id, wake_on_result=True
    )
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(lease, "completed")
    current = (await client.get(f"{base}/tasks/{child['task_id']}")).json()
    owned = await claim(session_factory, current["attempt_id"])
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db)
        assert await repo.start(owned)
        assert await repo.finish(owned, "completed")
    snapshot = (await client.get(path + "/bootstrap")).json()
    (follow,) = [row for row in snapshot["tasks"] if row["follows"]]
    return path, root, current, snapshot, follow


@pytest.mark.parametrize(("budget", "delay"), [(30, 15), (60, 30), (900, 60)])
async def test_summary_batch_leaves_time_to_claim(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    budget: int,
    delay: int,
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    monkeypatch.setitem(config.multi_agent, "attempt_timeout_seconds", budget)
    path, root, current, snapshot, follow = await queue_summary(client, ws, session_factory)
    cid = path.rsplit("/", 1)[-1]
    assert follow["root_task_id"] == root["task_id"]
    assert follow["inbox_summary"] and "read_task_inbox" not in follow["goal"]
    assert follow["status"] == "queued"
    (receipt,) = [link for link in snapshot["links"] if link.get("result_attempt_id")]
    assert receipt["result_attempt_id"] == current["attempt_id"]
    assert receipt["recipient_task_id"] == root["task_id"]
    assert int(receipt["sequence"]) <= int(snapshot["cursor"])

    from cubeplex.auth.dependencies import request_context
    from cubeplex.models import Conversation, User
    from cubeplex.streams.conversation_view import ConversationView

    async with session_factory() as db:
        conversation = await db.get(Conversation, cid)
        assert conversation
        actor = await db.get(User, conversation.creator_user_id)
        assert actor
        view = ConversationView(cid, await request_context(ws, actor, db))
    stream = view.stream(int(receipt["sequence"]) - 1)
    try:
        published = json.loads((await anext(stream)).split("data: ")[1])
        delivered = json.loads((await anext(stream)).split("data: ")[1])
        assert published["root_task_id"] == delivered["root_task_id"] == root["task_id"]
        assert published["attempt_id"] == receipt["result_attempt_id"]
        assert delivered["data"]["delivery_id"] == receipt["id"]
        assert delivered["data"]["message_id"] == receipt["message_id"]
        assert datetime.fromisoformat(delivered["occurred_at"]).tzinfo
        assert delivered["event_id"] != published["event_id"]
    finally:
        await stream.aclose()

    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, follow["attempt_id"])
        assert attempt
        attempt.queue = uuid4().hex
        start = attempt.deadline - timedelta(seconds=budget)
        now = start + timedelta(seconds=delay - 1)
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        assert not await repo.reserve(attempt.queue)
        now += timedelta(seconds=1)
        command = await repo.reserve(attempt.queue)
        assert command and await repo.claim(command)


@pytest.mark.parametrize("state", ["unread", "read", "revoked"])
async def test_upgrading_a_delegation_wakes_only_for_an_unread_passive_delivery(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    from cubeplex.services.orchestration.wake import recover_inbox

    (admin, ws, _), (client, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [])
    base = f"/api/v1/ws/{ws}"
    draft = {"name": "stock", "model_id": "pro", "system_prompt": "stock"}
    role = (await admin.post(base + "/agents", json=draft)).json()["id"]
    agent = f"{base}/agents/{role}"
    assert (await admin.post(agent + "/publish", json={"name": "v1"})).is_success
    cid = (await create_worker_conversation(client, base + "/conversations")).json()["id"]
    path = f"{base}/conversations/{cid}"
    root = (
        await client.post(path + "/messages", json={"content": "review", "client_message_id": cid})
    ).json()
    lease = await claim(session_factory, root["attempt_id"])
    tools = await tools_for(session_factory, client, lease)
    assignment = {"content": "stock", "agent_id": role}
    child = await call(tools["delegate_task"], **assignment)
    current = (await client.get(f"{base}/tasks/{child['task_id']}")).json()
    owned = await claim(session_factory, current["attempt_id"])
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db)
        assert await repo.start(owned)
        assert await repo.finish(owned, "completed")
    if state == "read":
        (message,) = await call(tools["read_task_inbox"])
        assert message["result_ref"]
    for _ in range(2):
        upgraded = await call(tools["delegate_task"], **assignment, wake_on_result=True)
        assert upgraded["task_id"] == child["task_id"]
    policy = {"enabled": False, "allowed_user_ids": [], "allowed_tools": []}
    if state == "revoked":
        assert (await admin.put(agent + "/policy", json=policy)).is_success
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(lease, "completed")
    for round_number in range(2):
        async with session_factory.begin() as db:
            await recover_inbox(db)
        snapshot = (await client.get(path + "/bootstrap")).json()
        follows = [row for row in snapshot["tasks"] if row["follows"] == root["task_id"]]
        assert len(follows) == (1 if state == "unread" else 0)
        if state == "revoked" and round_number == 0:
            policy["enabled"] = True
            assert (await admin.put(agent + "/policy", json=policy)).is_success
        replay = {"source_task_id": child["task_id"], "topic": "result"}
        assert (
            await client.post(f"{base}/tasks/{root['task_id']}/subscribe", json=replay)
        ).is_success
    assert len((await client.get(f"{base}/tasks/{root['task_id']}/messages")).json()) == 1


async def test_only_opted_in_results_wake_the_supervisor_once(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    worker_id = await publish_test_worker(ws)
    cid = (await create_worker_conversation(client, base + "/conversations")).json()["id"]
    path = f"{base}/conversations/{cid}"
    root = (
        await client.post(path + "/messages", json={"content": "compare", "client_message_id": cid})
    ).json()
    lease = await claim(session_factory, root["attempt_id"])
    tools = await tools_for(session_factory, client, lease)
    delegate = tools["delegate_task"]
    assert "wake_on_result" in delegate.parameters.model_fields
    assignment = {"content": "stock", "agent_id": worker_id, "wake_on_result": True}
    child = await call(delegate, **assignment)
    assert await call(delegate, **assignment) == child
    assert "result" not in child
    passive = await call(delegate, content="passive", agent_id=worker_id)
    failed = await call(delegate, **{**assignment, "content": "fail"})

    async def finish(child_id: str, success: bool = True) -> dict[str, Any]:
        task = f"{base}/tasks/{child_id}"
        attempt_id = (await client.get(task)).json()["attempt_id"]
        owned = await claim(session_factory, attempt_id)
        async with session_factory.begin() as db:
            repo = ExecutionAttemptRepository(db)
            assert await repo.start(owned)
            assert await repo.finish(owned, "completed" if success else "failed")
        return dict((await client.get(task)).json())

    async def follows() -> list[dict[str, Any]]:
        snapshot = (await client.get(path + "/bootstrap")).json()
        return [row for row in snapshot["tasks"] if row["follows"]]

    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(lease, "completed")
    with pytest.raises(PermissionError):
        await call(delegate, **assignment)
    other = await finish(passive["task_id"])
    broken = await finish(failed["task_id"], False)
    assert not broken["result_ref"] and not await follows()
    spoof = {"client_message_id": "fake", "topic": "result", "content": "pretend"}
    assert (await client.post(f"{base}/tasks/{child['task_id']}/publish", json=spoof)).is_success
    assert not await follows()
    completed = await finish(child["task_id"])
    (follow,) = await follows()
    assert follow["follows"] == root["task_id"] and follow["instance_id"] == root["instance_id"]
    resumed = await claim(session_factory, follow["attempt_id"], batch=True)
    active = await tools_for(session_factory, client, resumed)
    restricted = f"{base}/tasks/{follow['task_id']}"
    body = {"agent_id": worker_id, "content": "another", "client_message_id": "another"}
    assert (await client.post(restricted + "/delegate", json=body)).status_code == 409
    external = await client.post(restricted + "/external", json=body)
    assert external.status_code == 409
    (message,) = await call(active["read_task_inbox"])
    assert message["result_ref"] == completed["result_ref"]
    reader = active["read_task_result"]
    valid = await call(reader, result_ref=completed["result_ref"])
    assert (
        valid["untrusted_result"]
        == (await client.get(f"{base}/results/{completed['result_ref']}")).json()
    )
    assert await call(reader, result_ref=other["result_ref"]) == {"error": "Result unavailable"}
    with pytest.raises(PermissionError):
        await call(active["delegate_task"], **assignment)
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(resumed, "completed")
    assert [row["status"] for row in await follows()] == ["completed"]
    # A new user request can still hand off work on the same instance.
    manual = await client.post(
        path + "/messages",
        json={
            "content": "start again",
            "client_message_id": "manual",
            "recipient_instance_id": root["instance_id"],
            "task_id": root["task_id"],
            "goal_revision": 1,
        },
    )
    assert manual.is_success, manual.text
    delegated = await client.post(f"{base}/tasks/{manual.json()['task_id']}/delegate", json=body)
    assert delegated.is_success, delegated.text


async def test_history_window(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cubeplex.models import AgentTask
    from cubeplex.services.orchestration.inbox import publish

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    role = await publish_test_worker(ws)
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    root = (
        await member.post(
            f"{base}/conversations/{cid}/messages",
            json={"content": "report", "client_message_id": cid},
        )
    ).json()
    url = f"{base}/tasks/{root['task_id']}"
    child = (
        await member.post(
            url + "/delegate",
            json={"agent_id": role, "client_message_id": "one", "content": "audit"},
        )
    ).json()
    async with session_factory.begin() as session:
        task = await session.get(AgentTask, child["task_id"])
        attempt = await session.get(ExecutionAttempt, child["attempt_id"])
        assert task and attempt
        for i in range(101):
            await publish(
                session,
                task,
                attempt,
                kind="request",
                key=str(i),
                content="private",
                recipient=root["task_id"],
            )
    first = await member.get(url + "/timeline")
    assert first.status_code == 200
    assert (await admin.get(url + "/timeline")).status_code == 404
    page = first.json()
    assert page["has_more"] and page["history_complete"]
    through = page["through"]
    later = await member.post(
        f"{base}/tasks/{child['task_id']}/request",
        json={
            "recipient_task_id": root["task_id"],
            "client_message_id": "later",
            "content": "late",
        },
    )
    assert later.is_success
    items = page["items"]
    while page["has_more"]:
        page = (
            await member.get(
                url + "/timeline", params={"through": through, "after": page["next_cursor"]}
            )
        ).json()
        items.extend(page["items"])
    assert len({x["data"]["delivery_id"] for x in items if x["type"] == "inbox_updated"}) == 101
    assert "private" not in str(items)
    assert int(items[-1]["sequence"]) == int(through)
    old = (await member.get(url + "/replay", params={"at": items[0]["sequence"]})).json()
    assert len(old["nodes"]) == 1 and not old["edges"]
    assert child["task_id"] not in str(old)
    assert (await member.get(url + "/timeline?through=999999")).status_code == 409

    from sqlalchemy import delete

    from cubeplex.models.conversation_event import ConversationEvent

    async with session_factory.begin() as session:
        await session.execute(
            delete(ConversationEvent).where(ConversationEvent.id == items[0]["event_id"])
        )
    assert not (await member.get(url + "/replay")).json()["history_complete"]


async def test_history_shares_only_completed_root_answers(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cubeloop.providers.faux import FauxProvider, faux_assistant_message

    from cubeplex.workers.step import execute_step

    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}/conversations"
    cid = (await create_worker_conversation(member, base)).json()["id"]
    root = (
        await member.post(
            f"{base}/{cid}/messages", json={"content": "private input", "client_message_id": cid}
        )
    ).json()

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        model = FauxProvider(provider_id="review")
        model.set_responses([faux_assistant_message("final answer")])
        return model

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    await execute_step(await claim(session_factory, root["attempt_id"]))
    share = await member.post("/api/v1/shares", json={"conversation_id": cid})
    assert share.is_success, share.text
    public = (await member.get("/api/v1/shares/" + share.json()["id"])).json()
    assert "final answer" in str(public["messages"])
    for private in ("private input", root["run_id"], root["task_id"], "result_ref", "tool_call"):
        assert private not in str(public["messages"])


@pytest.mark.parametrize("stop_all", [False, True])
async def test_stop_before_summary_pickup(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    stop_all: bool,
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    path, root, child, snapshot, follow = await queue_summary(client, ws, session_factory)
    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, follow["attempt_id"])
        assert attempt
        queue = attempt.queue = uuid4().hex
        now = datetime.now(UTC) + timedelta(seconds=61)
        command = await ExecutionAttemptRepository(db, clock=lambda: now).reserve(queue)
        assert command
    if stop_all:
        response = await client.post(
            path + "/stop-all", json={"execution_generation": snapshot["execution_generation"]}
        )
    else:
        response = await client.post(
            f"{base}/tasks/{root['task_id']}/cancel",
            json={"goal_revision": 1, "attempt_id": root["attempt_id"]},
        )
    assert response.is_success, response.text
    snapshot = (await client.get(path + "/bootstrap")).json()
    assert not snapshot["active_runs"]
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        assert not await repo.claim(command)
        now += timedelta(seconds=40)
        assert not await repo.reserve(queue)
    snapshot = (await client.get(path + "/bootstrap")).json()
    assert {row["task_id"]: row["status"] for row in snapshot["tasks"]} == {
        root["task_id"]: "completed",
        child["task_id"]: "completed",
        follow["task_id"]: "cancelled",
    }


@pytest.mark.parametrize("stop_all", [False, True])
async def test_stopped_goal_cannot_resume_from_late_worker(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    stop_all: bool,
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    worker = await publish_test_worker(ws)
    sibling = await publish_test_worker(ws)
    created = await create_worker_conversation(client, base + "/conversations", autonomous=True)
    path = base + "/conversations/" + created.json()["id"]

    async def start(goal: str) -> dict[str, Any]:
        response = await client.post(
            path + "/messages", json={"content": goal, "client_message_id": goal}
        )
        assert response.is_success, response.text
        return dict(response.json())

    root = await start("review")
    other = await start("independent")
    lease = await claim(session_factory, root["attempt_id"])
    tools = await tools_for(session_factory, client, lease)
    batch = await call(
        tools["delegate_task"],
        content="stock",
        agent_id=worker,
        additional_steps=[{"agent_id": sibling, "content": "price"}],
    )
    child, parallel = batch["steps"]
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(lease, "completed")
    current = (await client.get(f"{base}/tasks/{child['task_id']}")).json()
    owned = await claim(session_factory, current["attempt_id"])
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).start(owned)

    snapshot = (await client.get(path + "/bootstrap")).json()
    if stop_all:
        response = await client.post(
            path + "/stop-all", json={"execution_generation": snapshot["execution_generation"]}
        )
    else:
        response = await client.post(
            f"{base}/tasks/{root['task_id']}/cancel",
            json={"goal_revision": 1, "attempt_id": root["attempt_id"]},
        )
    assert response.is_success, response.text
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db)
        assert not await repo.renew(owned)
        assert not await repo.finish(owned, "completed")
        await repo.finish_stopped(owned)
    state = (await client.get(path + "/bootstrap")).json()
    assert {item["task_id"]: item["status"] for item in state["tasks"]} == {
        root["task_id"]: "cancelled",
        child["task_id"]: "cancelled",
        parallel["task_id"]: "cancelled",
        other["task_id"]: "cancelled" if stop_all else "queued",
    }
    assert all(not item["result_ref"] for item in state["tasks"])
    assert {item["attempt_id"] for item in state["active_runs"]} == (
        set() if stop_all else {other["attempt_id"]}
    )
