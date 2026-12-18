import pytest
import respx

from cubeplex.workers.step import execute_step
from tests.e2e.test_superagents import Pair
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_supervisor_delivery import Sessions, claim


async def test_isolated_trial(
    four_layer_admin_and_member: Pair, model: dict[str, str], session_factory: Sessions
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    base = f"/api/v1/ws/{ws}"
    path = base + "/superagents"
    draft = {"name": "Test", "system_prompt": "first", "model": model}
    profile = (await admin.post(path, json=draft)).json()
    root = path + "/" + profile["id"]
    trials = root + "/trials"
    body = {"draft_version": 1, "client_message_id": "test1", "content": "hello"}
    started = await admin.post(trials, json=body)
    assert started.status_code == 200, started.text
    data = started.json()
    assert data["attempt_id"]
    assert (await admin.post(trials, json=body)).json() == data
    record = trials + "/" + data["trial_id"]
    assert (await member.get(record)).status_code in (403, 404)
    conv = base + "/conversations/" + data["conversation_id"]
    assert data["conversation_id"] not in (await admin.get(base + "/conversations")).text
    assert (await admin.get(conv)).status_code == 404
    assert (
        await admin.post(conv + "/messages", json={"content": "bypass", "client_message_id": "x"})
    ).status_code == 404
    await execute_step(await claim(session_factory, data["attempt_id"]))
    history = (await admin.get(record)).json()
    assert history["tasks"][0]["status"] == "completed", history
    assert history["tasks"][0]["elapsed_ms"] >= 0
    usage = history["tasks"][0].get("usage")
    assert usage and usage["trial"] and usage["delegations"] == 0
    assert len(usage["calls"]) == 2, usage
    call = usage["calls"][0]
    assert call["attempt_id"] == data["attempt_id"]
    assert call["model"] == "same" and call["status"] == "success"
    assert call["cost_micro"] is None and usage["totals_micro"] == {}
    assert "OK" in str(history["messages"])
    share = await admin.post("/api/v1/shares", json={"conversation_id": data["conversation_id"]})
    assert share.status_code == 404
    search = await admin.get(base + "/conversations/search", params={"q": "hello"})
    assert search.is_success and data["conversation_id"] not in search.text
    later = await admin.post(record + "/messages", json={**body, "client_message_id": "test2"})
    assert later.is_success, later.text
    assert later.json()["trial_id"] == data["trial_id"]
    assert (await admin.put(root + "/draft", json={**draft, "system_prompt": "second"})).is_success
    assert (await admin.post(record + "/messages", json=body)).status_code == 409
    assert (await admin.get(record)).json()["snapshot"]["system_prompt"] == "first"
    fresh = await admin.post(
        trials, json={**body, "draft_version": 2, "client_message_id": "test3"}
    )
    assert fresh.json()["conversation_id"] != data["conversation_id"]
    assert len((await admin.get(trials)).json()) == 2
    stopped = await admin.post(
        conv + "/stop-all", json={"execution_generation": history["execution_generation"]}
    )
    assert stopped.is_success, stopped.text
    other = (await admin.get(trials + "/" + fresh.json()["trial_id"])).json()
    assert other["active_runs"][0]["attempt_id"] == fresh.json()["attempt_id"]
    assert (await admin.post(root + "/publish")).json()["revisions"][0]["version"] == 1


async def test_summary_trial_requires_consent_even_when_live_rules_allow(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.e2e.external_fixtures import claim_external, connected_worker
    from tests.e2e.test_supervisor_delivery import call, tools_for

    (admin, ws, _), _ = four_layer_admin_and_member
    worker, *_ = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "a2a", "https://10.2.3.5"
    )
    base = f"/api/v1/ws/{ws}"
    path = base + "/superagents"
    draft = {
        "name": "Invoice",
        "system_prompt": "Send invoice",
        "model": model,
        "dispatch_mode": "summary_only",
        "worker_ids": [worker],
        "risk_rules": {worker: "allow"},
    }
    profile = (await admin.post(path, json=draft)).json()
    path += "/" + profile["id"] + "/trials"
    started = await admin.post(
        path, json={"draft_version": 1, "content": "send", "client_message_id": "one"}
    )
    assert started.is_success, started.text
    parent = started.json()
    tools = await tools_for(
        session_factory, admin, await claim(session_factory, parent["attempt_id"])
    )
    receipt = await call(tools["delegate_task"], agent_id=worker, content="Send invoice 109")
    child = (await admin.get(f"{base}/tasks/{receipt['task_id']}")).json()
    lease = await claim_external(session_factory, child)
    with respx.mock(assert_all_called=False) as network:
        network.get("https://10.2.3.5/.well-known/agent-card.json").respond(403)
        await execute_step(lease)
        assert not network.calls
    view = (await admin.get(path + "/" + parent["trial_id"])).json()
    (approval,) = view["pending_approvals"]
    assert "Send invoice 109" in approval["payload"]["questions"][0]["prompt"]
    answer = {k: approval[k] for k in ("question_id", "attempt_id", "version")}
    conversation = f"{base}/conversations/{parent['conversation_id']}"
    response = await admin.post(
        f"{conversation}/approvals/{approval['approval_id']}/answers",
        json={**answer, "answer_id": "reject", "answers": {"decision": "deny"}},
    )
    assert response.is_success, response.text


async def test_org_trial_scoped_to_actor_workspace_and_session(
    four_layer_admin_and_member: Pair, model: dict[str, str], session_factory: Sessions
) -> None:
    from cubeplex.models import Membership, Workspace
    from cubeplex.repositories import WorkspaceRepository
    from tests.e2e.test_superagents import A, publish
    from tests.e2e.test_supervisor_delivery import call, tools_for

    (admin, ws, actor), (member, _, _) = four_layer_admin_and_member
    draft = {"name": "Hidden", "system_prompt": "trial", "model": model}
    worker = await publish(admin, "/api/v1/admin/agents", draft)
    source = (await admin.post(A, json={**draft, "worker_ids": [worker["id"]]})).json()
    async with session_factory() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace
        other = await WorkspaceRepository(db).create(org_id=workspace.org_id, name="second")
    path = f"{A}/{source['id']}/workspaces/{ws}/trials"
    denied = path.replace(ws, other.id)
    body = {"draft_version": 1, "client_message_id": "one", "content": "hello"}
    assert (await admin.post(denied, json=body)).status_code == 403
    result = await admin.post(path, json=body)
    assert result.is_success, result.text
    data = result.json()
    record = path + "/" + data["trial_id"]
    assert (await admin.get(record)).is_success
    assert (await member.get(record)).status_code == 403
    assert (await admin.post(path, json=body)).json() == data
    base = f"/api/v1/ws/{ws}"
    assert (await member.get(base + "/superagents")).json() == []
    assert (await admin.get(base + "/superagents/manage")).json() == []
    assert (await admin.get(A + "/" + source["id"])).json()["workspace_ids"] == []
    tools = await tools_for(
        session_factory, admin, await claim(session_factory, data["attempt_id"])
    )
    listing = await call(tools["list_agents"])
    (candidate,) = listing["agents"]
    assert candidate["name"] == "Hidden"
    child = await call(tools["delegate_task"], agent_id=candidate["agent_id"], content="write")
    assert child["task_id"]
    view = (await admin.get(record)).json()
    (node,) = view["workers"]
    assert node["agent_id"] == candidate["agent_id"]
    assert node["name"] == "Hidden"
    assert any(t["goal"] == "write" and t["agent_id"] == node["agent_id"] for t in view["tasks"])
    assert (await admin.get(base + "/agents/" + candidate["agent_id"])).status_code == 404
    assert (await admin.get(base + "/agents")).json() == []
    async with session_factory.begin() as db:
        membership = await db.get(Membership, (actor, ws))
        assert membership
        await db.delete(membership)
    assert (await admin.get(record)).status_code == 403
    assert (await admin.post(record + "/messages", json=body)).status_code == 403
    async with session_factory.begin() as db:
        db.add(Membership(user_id=actor, workspace_id=ws, role="member"))
    assert (await admin.post(path, json=body)).status_code == 404
    fresh = await admin.post(path, json={**body, "client_message_id": "fresh"})
    assert fresh.is_success, fresh.text
    assert fresh.json()["trial_id"] != data["trial_id"]
    assert (await admin.get(record)).status_code == 404
    assert (await admin.get(path + "/" + fresh.json()["trial_id"])).is_success
