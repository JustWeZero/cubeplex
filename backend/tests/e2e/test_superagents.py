import asyncio

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.e2e.test_workspace_model_presets_e2e import chat_endpoint as chat_endpoint

Client = tuple[httpx.AsyncClient, str, str]
Pair = tuple[Client, Client]
A = "/api/v1/admin/superagents"


@pytest.fixture
async def model(chat_endpoint: str, four_layer_admin_and_member: Pair) -> dict[str, str]:
    (admin, _, _), _ = four_layer_admin_and_member
    path = "/api/v1/admin/providers"
    p = await admin.post(
        path,
        json={
            "name": "Server",
            "provider_type": "openai-completions",
            "base_url": chat_endpoint,
            "api_key": "sk-test",
            "auth_type": "api_key",
        },
    )
    assert p.status_code == 201, p.text
    pid = p.json()["id"]
    path += f"/{pid}/models"
    m = await admin.post(
        path,
        json={
            "model_id": "same",
            "display_name": "same",
            "context_window": 8192,
            "max_tokens": 2048,
        },
    )
    assert m.status_code == 201, m.text
    mid = m.json()["id"]
    check = await admin.post(f"{path}/{mid}/test")
    assert check.status_code == 200 and not check.json()["blocking_failed"], check.text
    return {"provider_id": pid, "model_id": mid}


async def publish(
    admin: httpx.AsyncClient, path: str, data: dict[str, object]
) -> dict[str, object]:
    if path.endswith("/superagents"):
        data = {"dispatch_mode": "summary_only", **data}
    create = await admin.post(path, json=data)
    assert create.status_code == 200, create.text
    response = await admin.post(path + "/" + create.json()["id"] + "/publish")
    assert response.status_code == 200, response.text
    return dict(response.json())


async def test_distribution(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, actor) = four_layer_admin_and_member
    path = f"/api/v1/ws/{ws}/superagents"
    base: dict[str, object] = {"name": "Writer", "system_prompt": "never reveal", "model": model}
    worker = await publish(admin, "/api/v1/admin/agents", base)
    data = {**base, "worker_ids": [worker["id"]]}
    source = await publish(admin, A, data)
    root = f"{A}/{source['id']}"
    dist = root + "/distribution"
    target = {"scope": "all", "revision_id": source["active_revision_id"]}
    preview = await admin.post(dist + "/preview", json=target)
    assert preview.status_code == 200, preview.text
    assert preview.json()["workspaces"][ws][0]["status"] == "grantable"
    plan = {**target, "token": preview.json()["token"]}
    assert (await admin.put(dist, json=plan)).status_code == 422
    assert (await member.get(path)).json() == []
    approved = {**plan, "confirmed_ids": [worker["id"]]}
    concurrent = await asyncio.gather(
        admin.put(dist, json=approved), admin.put(dist, json=approved)
    )
    assert sorted(r.status_code for r in concurrent) == [200, 409]
    listing = await member.get(path)
    assert "never reveal" not in listing.text and "draft" not in listing.text
    local = path + "/" + listing.json()[0]["id"]
    authorized = await member.get(local + "/workers")
    assert authorized.status_code == 200, authorized.text
    assert [r["name"] for r in authorized.json()] == ["Writer"]
    assert "never reveal" not in authorized.text
    assert (await admin.put(local + "/default")).status_code == 200
    assert (await member.get(local)).json()["is_default"]
    from cubeplex.models import Membership, Workspace

    async with session_factory.begin() as db:
        current = await db.get(Workspace, ws)
        assert current
        personal = Workspace(org_id=current.org_id, name="Personal")
        db.add(personal)
        await db.flush()
        db.add(Membership(workspace_id=personal.id, user_id=actor, role="admin"))
    future = f"/api/v1/ws/{personal.id}/superagents"
    from cubeplex.sandbox.scope import resolve_sandbox_target_pure

    future_role = (await member.get(future)).json()[0]
    assert future_role["available"]

    async def submit(space: str, assistant: str) -> tuple[str, str]:
        url = f"/api/v1/ws/{space}/conversations"
        response = await member.post(url, params={"multi_agent": True, "superagent_id": assistant})
        assert response.status_code == 201, response.text
        cid = response.json()["id"]
        sent = await member.post(
            f"{url}/{cid}/messages", json={"client_message_id": "shared", "content": space}
        )
        assert sent.status_code == 200, sent.text
        sandbox = resolve_sandbox_target_pure(
            workspace_id=space,
            workspace_sandbox_mode="workspace",
            caller_user_id=actor,
            instance_id=sent.json()["instance_id"],
        )
        assert sandbox.scope_type == "instance"
        return f"{url}/{cid}/bootstrap", sandbox.scope_id

    first, left = await submit(ws, listing.json()[0]["id"])
    second, right = await submit(personal.id, future_role["id"])
    assert left != right
    assert (await member.get(first.replace(ws, personal.id))).status_code == 404
    assert (await member.get(second.replace(personal.id, ws))).status_code == 404
    assert (await member.get(first)).json()["tasks"][0]["goal"] == ws
    assert (await member.post(local + "/copy")).status_code == 403
    copy = await admin.post(local + "/copy")
    assert copy.status_code == 200, copy.text
    private = path + "/" + copy.json()["id"]
    assert (await admin.post(private + "/publish")).status_code == 200
    assert (await admin.put(local + "/policy", json={"enabled": False})).status_code == 200
    assert (await member.get(local)).status_code == 404
    assert (await member.get(local + "/workers")).status_code == 404
    assert not (await member.get(first)).json()["messages"]
    assert (await member.get(second)).json()["tasks"][0]["goal"] == personal.id
    assert (await admin.put(root + "/draft", json={**data, "name": "New"})).status_code == 200
    new = await admin.post(root + "/publish", json={"notes": "New brief"})
    assert new.status_code == 200, new.text
    assert new.json()["revisions"][0]["notes"] == "New brief"
    assert (await member.post(private + "/publish")).status_code == 403
    managed = (await admin.get(path + "/manage")).json()
    assert next(r for r in managed if r["id"] == copy.json()["id"])["available"]
    assert (await member.get(local)).status_code == 404
    assert (await member.get(future)).json()[0]["name"] == "New"
    assert (await member.get(private)).json()["name"] == "Writer"
    assert (
        await admin.put(
            local + "/policy", json={"member_access": "selected", "allowed_user_ids": [actor]}
        )
    ).status_code == 200
    assert (await member.get(local)).json()["name"] == "New"
    assert (await admin.get(local)).status_code == 404
    restore = await admin.post(root + f"/revisions/{source['active_revision_id']}/restore")
    assert restore.json()["draft"]["name"] == "Writer"
    assert (await member.get(local)).json()["name"] == "New"
    assert (await admin.get(private + "/manage")).json()["draft"]["name"] == "Writer"
    assert (await member.get(private + "/manage")).status_code == 403
    worker_path = f"/api/v1/ws/{ws}/agents/" + authorized.json()[0]["id"]
    workers = f"/api/v1/ws/{ws}/distributed-workers"
    assert (await member.get(workers)).status_code == 403
    assert (await admin.get(workers)).json()[0]["source_agent_id"] == worker["id"]
    assert ws in {w["id"] for w in (await admin.get("/api/v1/admin/agent-workspaces")).json()}
    duplicate = await admin.post(worker_path + "/copy", params={"model_id": "pro"})
    assert duplicate.status_code == 200, duplicate.text
    assert not duplicate.json()["active_revision_id"]
    assert (
        await admin.put(worker_path + "/restriction", json={"enabled": False})
    ).status_code == 200
    assert (await member.get(local + "/workers")).status_code == 404
    assert not (await member.get(private)).json()["available"]
    assert (await member.get(future)).json()[0]["available"]


async def test_confirm_specific_tools(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from cubeplex.mcp.dependencies import effective_connector_service
    from cubeplex.models import Credential, Membership, Workspace
    from cubeplex.models.mcp import MCPConnector, MCPConnectorTemplate, MCPCredentialGrant
    from cubeplex.models.skill import OrgSkillInstall, Skill, SkillVersion

    (admin, ws, publisher), (member, _, actor) = four_layer_admin_and_member
    async with session_factory.begin() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace
        org = workspace.org_id
        sibling = Workspace(org_id=org, name="Sibling")
        db.add(sibling)
        await db.flush()
        db.add(Membership(workspace_id=sibling.id, user_id=actor, role="member"))
        connectors = []
        for slug in ("oauth", "other"):
            url = f"https://{slug}.invalid/"
            template = MCPConnectorTemplate(
                slug=slug + org,
                name=slug,
                description="",
                provider="test",
                server_url=url,
                transport="streamable_http",
                supported_auth_methods=["oauth"],
                default_credential_policy="user",
                scope="org",
                org_id=org,
            )
            db.add(template)
            await db.flush()
            connector = MCPConnector(
                org_id=org,
                template_id=template.id,
                name=slug,
                slug_name=slug,
                server_url=url,
                server_url_hash=slug,
                transport="streamable_http",
                default_credential_policy="user",
                tools_cache=[{"name": "search"}],
            )
            db.add(connector)
            connectors.append(connector.id)
        skill = Skill(
            name=f"{org}:demo",
            source="uploaded",
            owner_org_id=org,
            current_version="v1",
            description="",
        )
        db.add(skill)
        await db.flush()
        version = SkillVersion(
            skill_id=skill.id, version="v1", description="", storage_prefix="demo/"
        )
        install = OrgSkillInstall(org_id=org, skill_id=skill.id, installed_version="v1")
        db.add_all([version, install])
    data: dict[str, object] = {
        "name": "Research",
        "system_prompt": "private",
        "model": model,
        "mcp_tools": [{"connector_id": connectors[0], "name": "search"}],
        "skill_version_ids": [version.id],
    }
    source = await publish(admin, A, data)
    dist = f"{A}/{source['id']}/distribution"
    target = {
        "scope": "selected",
        "workspace_ids": [ws, sibling.id],
        "revision_id": source["active_revision_id"],
    }
    plan = await admin.post(dist + "/preview", json=target)
    assert plan.status_code == 200, plan.text
    deps = plan.json()["workspaces"][ws]
    assert {d["id"] for d in deps} == {connectors[0], version.id}
    assert any(d["status"] == "personal" for d in deps)
    confirm = {
        **target,
        "token": plan.json()["token"],
        "confirmed_ids": [connectors[0], version.id],
    }
    assert (await admin.put(dist, json=confirm)).status_code == 200

    async def grant(space: str, user: str) -> str:
        async with session_factory.begin() as db:
            credential = Credential(
                org_id=org,
                kind="mcp_oauth_access_token",
                name=space + user,
                value_encrypted=b"opaque",
            )
            db.add(credential)
            await db.flush()
            db.add(
                MCPCredentialGrant(
                    org_id=org,
                    connector_id=connectors[0],
                    grant_scope="user",
                    workspace_id=space,
                    user_id=user,
                    auth_method="oauth",
                    credential_id=credential.id,
                    grant_status="valid",
                )
            )
            return credential.id

    await grant(ws, publisher)
    other = await grant(sibling.id, actor)
    own = await member.get(f"/api/v1/ws/{ws}/superagents")
    assert not own.json()[0]["available"] and "repair" in own.json()[0]
    mine = await grant(ws, actor)
    assert mine != other
    async with session_factory() as db:
        service = effective_connector_service(db, org)
        for space, expected in [(ws, mine), (sibling.id, other)]:
            specs = await service.list_runtime_specs(space, actor)
            assert [s.credential_id for s in specs if s.connector_id == connectors[0]] == [expected]

    async with session_factory.begin() as db:
        connector = await db.get(MCPConnector, connectors[0])
        assert connector
        connector.tools_cache = []
    again = await admin.post(dist + "/preview", json=target)
    assert any(d["status"] == "unavailable" for d in again.json()["workspaces"][ws])


async def test_external_worker_live_access(four_layer_admin_and_member: Pair) -> None:
    (admin, ws, _), (member, _, actor) = four_layer_admin_and_member
    path = f"/api/v1/ws/{ws}"
    connections = path + "/external-agents"
    body = {
        "name": "Gateway",
        "endpoint": "https://10.0.0.7/v1",
        "kind": "workflow",
        "api_key": "hidden",
        "enabled": True,
        "member_access": "all",
    }
    connection = await admin.post(connections, json=body)
    assert connection.status_code == 201, connection.text
    key = connection.json()["id"]
    workers = path + "/external-workers"
    role = await publish(
        admin, workers, {"name": "Search", "connection_id": key, "description": "look up"}
    )
    public = await member.get(workers)
    assert public.json()[0]["available"] and key not in public.text and "hidden" not in public.text
    changed = await admin.patch(connections + "/" + key, json={"member_access": "none"})
    assert changed.status_code == 200
    assert not (await member.get(workers + "/" + str(role["id"]))).json()["available"]


async def test_distribution_rechecks_connection(
    four_layer_admin_and_member: Pair, model: dict[str, str]
) -> None:
    (admin, ws, _), _ = four_layer_admin_and_member
    path = "/api/v1/admin/external-agents"
    connection = await admin.post(
        path,
        json={
            "name": "Gateway",
            "endpoint": "https://10.0.0.7/v1",
            "kind": "workflow",
            "api_key": "hidden",
            "enabled": True,
            "member_access": "all",
        },
    )
    assert connection.status_code == 201, connection.text
    key = connection.json()["id"]
    worker = await publish(admin, "/api/v1/admin/agents", {"name": "Search", "connection_id": key})
    supervisor = await publish(
        admin,
        A,
        {"name": "Find", "system_prompt": "Search", "model": model, "worker_ids": [worker["id"]]},
    )
    dist = f"/api/v1/admin/agents/{worker['id']}/distribution"
    target = {
        "scope": "selected",
        "workspace_ids": [ws],
        "revision_id": worker["active_revision_id"],
    }
    plan = await admin.post(dist + "/preview", json=target)
    assert plan.status_code == 200
    assert (await admin.patch(path + "/" + key, json={"api_key": "rotated"})).status_code == 200
    stale = await admin.put(dist, json={**target, "token": plan.json()["token"]})
    assert stale.status_code == 409, stale.text
    assert (await admin.patch(path + "/" + key, json={"enabled": False})).is_success
    profile = f"{A}/{supervisor['id']}"
    assert (await admin.post(profile + "/publish")).status_code == 422
    current = (await admin.get(profile)).json()
    assert current["active_revision_id"] == supervisor["active_revision_id"]
    assert current["draft_version"] == supervisor["draft_version"]


async def test_management_returns_every_draft_of_selected_kind(
    four_layer_admin_and_member: Pair, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    from cubeplex.models import Workspace
    from cubeplex.models.agent_role import AgentDefinition

    (admin, ws, _), _ = four_layer_admin_and_member
    async with session_factory.begin() as db:
        space = await db.get(Workspace, ws)
        assert space
        drafts = [
            AgentDefinition(
                org_id=space.org_id,
                workspace_id=ws,
                kind="supervisor" if i % 2 else "external",
                draft={"name": str(i)},
            )
            for i in range(202)
        ]
        db.add_all(drafts)
    catalog = await admin.get(f"/api/v1/ws/{ws}/superagents/manage")
    assert catalog.status_code == 200, catalog.text
    assert {item["name"] for item in catalog.json()} == {str(i) for i in range(1, 202, 2)}


async def test_pinned_conversation(
    model: dict[str, str],
    four_layer_admin_and_member: Pair,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from contextlib import AsyncExitStack

    from cubeplex.config import config
    from cubeplex.credentials.encryption import FernetBackend
    from cubeplex.credentials.keys import parse_vault_keys
    from cubeplex.llm.resolver import resolve_task_preset
    from cubeplex.models.execution_attempt import ExecutionAttempt
    from cubeplex.workers.model import build_worker_model, load_snapshot_and_release

    (admin, ws, uid), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    conv = base + "/conversations"
    assert (await member.post(conv + "?multi_agent=true")).status_code == 409
    data = {"name": "Writer", "system_prompt": "v1", "model": model}
    path = base + "/superagents"
    agent = await publish(admin, path, data)
    key = agent["id"]
    created = await member.post(f"{conv}?multi_agent=true&superagent_id={key}")
    assert created.status_code == 201, created.text
    assert created.json()["superagent_id"] == key
    assert (
        await member.post(
            f"{conv}/{created.json()['id']}/invite-to-group", json={"user_ids": [uid]}
        )
    ).status_code == 201
    url = f"{conv}/{created.json()['id']}/messages"
    body = {"client_message_id": "one", "content": "hi", "model": {**model, "max_tokens": 128}}
    first = await member.post(url, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["conversation_id"] == created.json()["id"]
    lookup = url.removesuffix("/messages") + "/admitted-run?client_message_id=one"
    assert (await member.get(lookup)).json()["run_id"]
    assert (await admin.get(lookup)).json()["run_id"] is None
    second = await admin.post(url, json={**body, "model": {**model, "max_tokens": 256}})
    assert second.status_code == 200, second.text
    assert second.json()["instance_id"] != first.json()["instance_id"]
    detail = f"{conv}/{created.json()['id']}"
    assert (await member.get(detail)).json()["member_model"]["max_tokens"] == 128
    assert (await admin.get(detail)).json()["member_model"]["max_tokens"] == 256
    assert (await member.post(url, json={**body, "inputs": {"x": 1}})).status_code == 409
    single = (await member.post(conv)).json()
    assert (await member.post(f"{conv}/{single['id']}/messages", json=body)).status_code == 409
    other = await publish(admin, path, {**data, "name": "Another"})
    assert (await admin.put(f"{path}/{other['id']}/default")).status_code == 200
    assert (await member.post(conv + "?multi_agent=true")).json()["superagent_id"] == other["id"]
    assert (await admin.post(f"{path}/{key}/publish")).status_code == 200
    assert (await member.post(url, json=body)).json() == first.json()
    assert (await member.post(url, json={**body, "model": model})).status_code == 409
    from sqlmodel import col, select

    from cubeplex.models.conversation_execution import ConversationExecutionAdmission

    legacy_body = {"client_message_id": "legacy", "content": "hello"}
    original = await member.post(url, json=legacy_body)
    assert original.status_code == 200
    async with session_factory.begin() as db:
        admission = await db.scalar(
            select(ConversationExecutionAdmission).where(
                ConversationExecutionAdmission.conversation_id == created.json()["id"],
                col(ConversationExecutionAdmission.source_id).endswith(":legacy"),
            )
        )
        assert admission
        admission.source_id = "web:legacy"
    assert (await member.post(url, json=legacy_body)).json() == original.json()
    assert (await member.post(url, json={**legacy_body, "content": "other"})).status_code == 409
    peer = await admin.post(url, json=legacy_body)
    assert peer.status_code == 200 and peer.json()["attempt_id"] != original.json()["attempt_id"]
    next_turn = await member.post(url, json={"client_message_id": "two", "content": "more"})
    assert next_turn.status_code == 200, next_turn.text
    assert next_turn.json()["instance_id"] != first.json()["instance_id"]
    async with session_factory() as db:
        for response in [first, next_turn]:
            attempt = await db.get(ExecutionAttempt, response.json()["attempt_id"])
            assert attempt and attempt.intent["model"] == body["model"]

            assert attempt.intent["superagent_id"] == key
        old = await db.get(ExecutionAttempt, first.json()["attempt_id"])
        assert old
        old.status = "failed"
        await db.commit()
        retry = await member.post(
            f"{base}/tasks/{old.task_id}/retry", json={"attempt_id": old.id, "goal_revision": 1}
        )
        assert retry.status_code == 200, retry.text
        retried = await db.get(ExecutionAttempt, retry.json()["attempt_id"])
        assert retried and retried.intent["profile_revision_id"] == agent["active_revision_id"]
        assert retried.intent["model"] == body["model"]

        backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
        selected = retried.intent["model"]
        snap = await load_snapshot_and_release(db, retried.org_id, backend, selected=selected)
        async with AsyncExitStack() as stack:
            bound = build_worker_model(
                snap, resolve_task_preset(snap, "compaction"), selected=selected, stack=stack
            )
            assert bound.spec.max_tokens == 128
            assert bound.spec.id == "same"

        from cubeplex.models.provider import Model

        entry = await db.get(Model, model["model_id"])
        assert entry
        entry.enabled = False
        await db.commit()
        with pytest.raises(ValueError, match="Model unavailable"):
            await load_snapshot_and_release(db, retried.org_id, backend, selected=selected)


@pytest.mark.parametrize(
    "autonomous,failure", [(False, ""), (True, ""), (True, "early"), (True, "late")]
)
async def test_direct_supervisor_delegates_to_workspace_preset(
    autonomous: bool,
    failure: str,
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from typing import Any

    from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_tool_call

    from cubeplex.config import config
    from cubeplex.workers.step import execute_step
    from tests.e2e.test_supervisor_delivery import claim

    (admin, ws, _), (member, _, actor) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    path = f"/api/v1/ws/{ws}"
    draft = {"name": "Warehouse", "model_id": "pro", "system_prompt": "Check inventory"}
    worker = (await admin.post(path + "/agents", json=draft)).json()["id"]
    assert (await admin.post(f"{path}/agents/{worker}/publish", json={"name": "v1"})).is_success
    agent = await publish(
        admin,
        path + "/superagents",
        {
            "name": "Dispatcher",
            "system_prompt": "Dispatch",
            "model": model,
            "worker_ids": [worker],
            "dispatch_mode": "autonomous" if autonomous else "summary_only",
        },
    )
    conv = await member.post(path + f"/conversations?multi_agent=true&superagent_id={agent['id']}")
    url = path + f"/conversations/{conv.json()['id']}"
    sent = await member.post(
        url + "/messages", json={"content": "check", "client_message_id": "main"}
    )
    assert sent.is_success, sent.text
    root = sent.json()
    role_path = f"{path}/agents/{worker}"
    updated = {**draft, "system_prompt": "New instructions"}
    assert (await admin.put(role_path + "/draft", json=updated)).is_success
    assert (await admin.post(role_path + "/publish", json={"name": "v2"})).is_success
    calls: list[str] = []

    def respond(messages: Any, model: Any, prompt: str, tools: Any) -> Any:
        if failure:
            return faux_assistant_message("Operation not performed")
        if len(calls) == (1 if autonomous else 2):
            assert "Check inventory" in prompt and "New instructions" not in prompt
        calls.append(model.id)
        if len(calls) == 1:
            return faux_assistant_message(
                faux_tool_call("delegate_task", {"agent_id": worker, "content": "count stock"}),
                stop_reason="tool_use",
            )
        if autonomous and len(calls) == 3:
            return faux_assistant_message(
                faux_tool_call("read_task_inbox", {}), stop_reason="tool_use"
            )
        if autonomous and len(calls) == 4:
            import json

            message = json.loads(messages[-1].content[0].text)[0]
            return faux_assistant_message(
                faux_tool_call("read_task_result", {"result_ref": message["result_ref"]}),
                stop_reason="tool_use",
            )
        if autonomous and len(calls) == 5:
            assert "17 units" in str(messages[-1])
            return faux_assistant_message(f"Available: 17\n{root['task_id']}\n{root['run_id']}")
        return faux_assistant_message(
            "17 units" if len(calls) == (2 if autonomous else 3) else "intermediate"
        )

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="test")
        faux.set_responses([respond, respond, respond])
        return faux

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    if failure:
        from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
        from tests.e2e.test_supervisor_delivery import call, tools_for

        lease = await claim(session_factory, root["attempt_id"])
        tools = await tools_for(session_factory, member, lease)
        delegated = await call(tools["delegate_task"], agent_id=worker, content="count stock")
        child_url = path + "/tasks/" + delegated["task_id"]
        child_attempt = (await member.get(child_url)).json()["attempt_id"]

        async def finish_parent() -> None:
            async with session_factory.begin() as db:
                assert await ExecutionAttemptRepository(db).finish(lease, "completed")

        if failure == "late":
            await finish_parent()
        owned = await claim(session_factory, child_attempt)
        async with session_factory.begin() as db:
            repo = ExecutionAttemptRepository(db)
            assert await repo.start(owned)
            assert await repo.finish(owned, "failed")
        if failure == "early":
            await finish_parent()
        resumed = (await member.get(path + "/tasks/" + root["task_id"])).json()
        assert resumed["status"] == "queued" and resumed["attempt_id"] != lease.attempt_id
        await execute_step(await claim(session_factory, resumed["attempt_id"]))
        final = (await member.get(path + "/tasks/" + root["task_id"])).json()
        assert final["status"] == "failed"
        assert final["business_status"] == "failed" and not final["final_result_ref"]
        assert final["unmet_requirements"] == ["count stock"]
        return
    await execute_step(await claim(session_factory, root["attempt_id"]))
    graph = (await member.get(url + "/bootstrap")).json()
    (child,) = [t for t in graph["tasks"] if t["parent_task_id"] == root["task_id"]]
    task_url = path + "/tasks/" + root["task_id"]
    if autonomous:
        current = (await member.get(task_url)).json()
        assert current["status"] == "running" and not current["result_ref"]
        assert any(r["task_id"] == root["task_id"] for r in graph["active_runs"])
        assert "intermediate" not in str(graph["messages"])
        overview = (await member.get(url + "/graph")).json()
        assert (
            next(t for t in overview["tasks"] if t["task_id"] == root["task_id"])["status"]
            == "running"
        )
        assert (
            next(a for a in overview["attempts"] if a["attempt_id"] == root["attempt_id"])["status"]
            == "completed"
        )
    await execute_step(await claim(session_factory, child["attempt_id"]))
    if autonomous:
        queued = (await member.get(task_url)).json()
        assert queued["status"] == "queued"
        await execute_step(await claim(session_factory, queued["attempt_id"]))
        final = (await member.get(task_url)).json()
        assert final["status"] == "completed" and final["result"] == "Available: 17"
        assert final["final_result_ref"] == final["result_ref"]
        result = (await member.get(path + "/results/" + final["result_ref"])).json()
        assert result["sources"] == [
            (await member.get(path + "/tasks/" + child["task_id"])).json()["result_ref"]
        ]
        history = (await member.get(task_url + "/timeline")).json()
        assert history["history_complete"]
        start = next(
            int(event["sequence"])
            for event in history["items"]
            if event["attempt_id"] == queued["attempt_id"]
        )
        replay = task_url + "/replay"
        recorded_calls = list(calls)
        first = next(e for e in history["items"] if e["task_id"] == child["task_id"])
        early = (await member.get(replay, params={"at": first["sequence"]})).json()
        worker_step = next(n for n in early["nodes"] if n["task_id"] == child["task_id"])
        assert worker_step["name"] == "Warehouse"
        assert worker_step["input"] == "count stock" and worker_step["version"] == 1
        assert "17 units" not in str(early) and "Available: 17" not in str(early)
        before = (await member.get(replay, params={"at": start - 1})).json()
        assert before["history_complete"] and queued["attempt_id"] not in str(before)
        resumed = (await member.get(replay, params={"at": start})).json()
        assert resumed["history_complete"]
        node = next(n for n in resumed["nodes"] if n["task_id"] == root["task_id"])
        assert node["attempt_id"] == queued["attempt_id"] and node["status"] == "queued"
        assert final["result_ref"] not in str(resumed)
        latest = (await member.get(replay)).json()
        assert latest["history_complete"] and final["result_ref"] in str(latest)
        assert "Available: 17" in str(latest) and "17 units" in str(latest)
        assert calls == recorded_calls
        assert (await member.get(task_url + "/timeline")).json() == history
        assert (await member.get(path + "/results/" + final["result_ref"])).json()[
            "data"
        ] == "Available: 17"
        view = (await member.get(url + "/bootstrap")).json()
        assert not view["active_runs"]
        assert len(view["messages"]) == 2 and "Available: 17" in str(view["messages"])
        import json

        from cubeplex.auth.dependencies import request_context
        from cubeplex.models import User
        from cubeplex.streams.conversation_view import ConversationView

        async with session_factory() as db:
            user = await db.get(User, actor)
            assert user
            events = ConversationView(conv.json()["id"], await request_context(ws, user, db))
        finished = []
        async for frame in events.stream(0):
            if frame.startswith(":"):
                break
            event = json.loads(frame.split("data: ")[1])
            if event["task_id"] == root["task_id"] and event["type"] in {
                "run_completed",
                "run_failed",
                "run_cancelled",
            }:
                finished.append((event["type"], event["attempt_id"]))
        assert finished == [("run_completed", final["attempt_id"])]
        return
    assert calls[:2] == ["same", "same"]
    import os

    assert calls[2:] == [os.environ["CUBEPLEX_E2E_LLM_MODEL_ID"]]


async def test_external_dispatch_routes(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from cubeplex.config import config
    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    path = f"/api/v1/ws/{ws}"
    connection = await admin.post(
        path + "/external-agents",
        json={
            "name": "Gateway",
            "endpoint": "https://10.0.0.7/v1",
            "input_mapping": {"private_key": "local"},
            "kind": "workflow",
            "api_key": "hidden",
            "enabled": True,
            "member_access": "all",
        },
    )
    key = connection.json()["id"]
    role = await publish(
        admin, path + "/external-workers", {"name": "Search", "connection_id": key}
    )
    agent = await publish(
        admin,
        path + "/superagents",
        {"name": "Writer", "system_prompt": "v1", "model": model, "worker_ids": [role["id"]]},
    )
    conv = await member.post(path + f"/conversations?multi_agent=true&superagent_id={agent['id']}")
    url = path + f"/conversations/{conv.json()['id']}/messages"
    body = {"agent_id": role["id"], "content": "search", "client_message_id": "request"}
    direct = await member.post(url, json=body)
    assert direct.status_code == 200, direct.text
    assert (await member.post(url, json=body)).json() == direct.json()
    task = path + f"/tasks/{direct.json()['task_id']}"
    root = (await member.get(task)).json()
    assert root["parent_task_id"] is None and root["root_task_id"] == root["task_id"]
    assert (await member.get(task + "/external")).json()["state"] == "pending"
    main = await member.post(url, json={"content": "start", "client_message_id": "parent"})
    parent = path + f"/tasks/{main.json()['task_id']}"
    lease = await claim(session_factory, main.json()["attempt_id"])
    tools = await tools_for(session_factory, member, lease)
    import respx

    form = [
        {
            "select": {
                "variable": "private_key",
                "required": True,
                "options": ["a", "b"],
                "label": "untrusted label",
                "default": "hidden",
            }
        },
        {"text-input": {"variable": "notes", "required": False, "max_length": 50}},
    ]
    expected = {
        "local": {"type": "string", "required": True, "enum": ["a", "b"]},
        "notes": {"type": "string", "required": False, "max_length": 50},
    }
    with respx.mock as network:
        network.post(url__startswith="http://test/").pass_through()
        network.get("https://10.0.0.7/v1/info").respond(json={"mode": "workflow"})
        network.get("https://10.0.0.7/v1/parameters").respond(json={"user_input_form": form})
        check = await admin.post(path + "/external-agents/" + key + "/check")
        assert check.json()["error"] is None, check.text
    workers = await member.get(path + f"/superagents/{agent['id']}/workers")
    assert workers.json()[0]["input_constraints"] == expected
    assert "private_key" not in workers.text and "hidden" not in workers.text
    page = await call(tools["list_agents"])
    assert page["agents"][0]["input_constraints"] == expected
    assert "private_key" not in str(page) and "untrusted label" not in str(page)
    assert [r["agent_id"] for r in page["agents"]] == [role["id"]]
    assert "hidden" not in str(page) and key not in str(page)
    assignment = {"agent_id": role["id"], "content": "lookup", "wake_on_result": True}
    automatic = await call(tools["delegate_task"], **assignment)
    assert await call(tools["delegate_task"], **assignment) == automatic
    auto_path = path + f"/tasks/{automatic['task_id']}"
    assert (await member.get(auto_path + "/external")).json()["state"] == "pending"
    for suffix in ["/delegate", "/external"]:
        child = await member.post(parent + suffix, json=body)
        assert child.status_code == 200, child.text
        assert child.json()["parent_task_id"] == main.json()["task_id"]
        assert (await member.post(parent + suffix, json=body)).json() == child.json()
        evidence = await member.get(path + f"/tasks/{child.json()['task_id']}/external")
        assert evidence.json()["state"] == "pending"
    forged = await member.post(parent + "/delegate", json={**body, "agent_id": "supervisor"})
    assert forged.status_code == 404
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(lease, "completed")
    auto_task = (await member.get(auto_path)).json()
    assert auto_task["parent_task_id"] == main.json()["task_id"]
    child_lease = await claim(session_factory, auto_task["attempt_id"])
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db)
        assert await repo.start(child_lease)
        assert await repo.finish(child_lease, "completed")
        assert not await repo.finish(child_lease, "completed")
    result = (await member.get(auto_path)).json()
    assert result["result_ref"]
    snapshot = (await member.get(url.removesuffix("/messages") + "/bootstrap")).json()
    assert [t["follows"] for t in snapshot["tasks"] if t["follows"]] == [main.json()["task_id"]]
    active = await member.post(url, json={"content": "next", "client_message_id": "second"})
    parent = path + f"/tasks/{active.json()['task_id']}"
    changed = await admin.patch(path + "/external-agents/" + key, json={"member_access": "none"})
    assert changed.status_code == 200
    assert (await member.post(url, json=body)).status_code == 404
    unavailable = await member.post(
        path + f"/conversations?multi_agent=true&superagent_id={agent['id']}"
    )
    assert unavailable.status_code == 409
    blocked = {**body, "client_message_id": "new"}
    for endpoint in [url, parent + "/delegate", parent + "/external"]:
        assert (await member.post(endpoint, json=blocked)).status_code == 404


async def external_task(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> tuple[str, str, str, dict[str, str], dict[str, str]]:
    from cubeplex.config import config

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    path = f"/api/v1/ws/{ws}"
    connection = await admin.post(
        path + "/external-agents",
        json={
            "name": "Gateway",
            "endpoint": "https://10.0.0.7/v1",
            "kind": kind,
            "api_key": "hidden",
            "enabled": True,
            "member_access": "all",
        },
    )
    key = connection.json()["id"]
    role = await publish(
        admin, path + "/external-workers", {"name": "Search", "connection_id": key}
    )
    agent = await publish(
        admin,
        path + "/superagents",
        {"name": "Writer", "system_prompt": "v1", "model": model, "worker_ids": [role["id"]]},
    )
    conv = await member.post(path + f"/conversations?multi_agent=true&superagent_id={agent['id']}")
    url = path + f"/conversations/{conv.json()['id']}/messages"
    body = {"agent_id": role["id"], "content": "search", "client_message_id": "request"}
    direct = await member.post(url, json=body)
    assert direct.status_code == 200, direct.text
    assert (await member.post(url, json=body)).json() == direct.json()
    task = path + f"/tasks/{direct.json()['task_id']}"
    root = (await member.get(task)).json()
    assert root["parent_task_id"] is None and root["root_task_id"] == root["task_id"]
    assert (await member.get(task + "/external")).json()["state"] == "pending"

    connection_path = path + "/external-agents/" + key
    return connection_path, url, task, root, body


async def test_external_target_confirmation(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import respx

    from cubeplex.workers.step import execute_step
    from tests.e2e.test_supervisor_delivery import claim

    (admin, _, _), (member, _, _) = four_layer_admin_and_member
    connection_path, url, task, root, body = await external_task(
        four_layer_admin_and_member, model, monkeypatch, "workflow"
    )
    main = (
        await member.post(url, json={"content": "dispatch", "client_message_id": "main"})
    ).json()
    assert (await admin.patch(connection_path, json={"api_key": "second"})).is_success
    tasks = task.rsplit("/", 1)[0]
    child = (await member.post(f"{tasks}/{main['task_id']}/delegate", json=body)).json()
    with respx.mock as network:
        await execute_step(await claim(session_factory, child["attempt_id"]))
        assert not network.calls
    notice = (await member.get(f"{tasks}/{child['task_id']}/external")).json()
    assert notice["state"] == "target_changed" and notice["changes"] == ["credential"]
    with respx.mock as network:
        await execute_step(await claim(session_factory, root["attempt_id"]))
        assert not network.calls
    assert (await member.get(task)).json()["status"] == "waiting"
    evidence = (await member.get(task + "/external")).json()
    assert evidence["state"] == "target_changed"
    assert evidence["changes"] == ["credential"]
    confirm = task + "/confirm-target"
    msg = {"client_message_id": "confirm", "target_revision": evidence["target_revision"]}
    assert (await admin.post(confirm, json=msg)).status_code == 404
    assert (await admin.patch(connection_path, json={"api_key": "third"})).is_success
    assert (await member.post(confirm, json=msg)).status_code == 409
    msg["target_revision"] = (await member.get(task + "/external")).json()["target_revision"]
    for _ in range(2):
        assert (await member.post(confirm, json=msg)).status_code == 200
    assert (
        await admin.patch(connection_path, json={"name": "Renamed", "allowed_user_ids": ["other"]})
    ).is_success
    with respx.mock as network:
        network.get("https://10.0.0.7/v1/info").respond(json={"mode": "workflow"})
        network.get("https://10.0.0.7/v1/parameters").respond(
            json={"user_input_form": [{"text-input": {"variable": "query", "required": True}}]}
        )
        calls = network.post("https://10.0.0.7/v1/workflows/run").respond(
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"event":"node_started","data":{"node_id":"1","inputs":"secret"}}\n\n'
                'data: {"event":"node_finished","data":{"node_id":"1","status":"succeeded",'
                '"elapsed_time":0.25,"outputs":"secret"}}\n\n'
                'data: {"event":"workflow_finished","data":{"status":"succeeded",'
                '"outputs":{"ok":true}}}\n\n'
            ),
        )
        await execute_step(await claim(session_factory, root["attempt_id"]))
        assert calls.call_count == 1
        assert calls.calls.last.request.headers["authorization"] == "Bearer third"
    evidence = (await member.get(task + "/external")).json()
    events = evidence["workflow_events"]
    assert [item["event"] for item in events] == [
        "node_started",
        "node_finished",
        "workflow_finished",
    ]
    assert events[1]["elapsed_ms"] == 250 and "secret" not in str(events)
    assert evidence["input_sources"] == {"query": {"source": "query"}}
    assert (await member.get(task)).json()["status"] == "completed"


async def test_external_chat_session(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import respx

    from cubeplex.workers.step import execute_step
    from tests.e2e.test_supervisor_delivery import claim

    (admin, _, _), (member, _, _) = four_layer_admin_and_member
    import json

    connection_path, url, task, root, body = await external_task(
        four_layer_admin_and_member, model, monkeypatch, "agent"
    )

    async def chat(attempt: str) -> dict[str, str]:
        with respx.mock as network:
            network.get("https://10.0.0.7/v1/info").respond(json={"mode": "agent"})
            network.get("https://10.0.0.7/v1/parameters").respond(json={"user_input_form": []})
            calls = network.post("https://10.0.0.7/v1/chat-messages").respond(
                headers={"content-type": "text/event-stream"},
                text='data: {"event":"message","answer":"ok"}\n\ndata: {"event":"message_end","conversation_id":"remote"}\n\n',
            )
            await execute_step(await claim(session_factory, attempt))
            payload: dict[str, str] = json.loads(calls.calls.last.request.content)
            return payload

    first = await chat(root["attempt_id"])
    from cubeplex.models import Role, Workspace
    from cubeplex.repositories import MembershipRepository, WorkspaceRepository
    from tests.e2e.external_fixtures import connected_worker

    (_, ws, admin_id), (_, _, member_id) = four_layer_admin_and_member
    async with session_factory() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace
        other = await WorkspaceRepository(db).create(org_id=workspace.org_id, name="second")
        for user, access in ((admin_id, Role.ADMIN), (member_id, Role.MEMBER)):
            await MembershipRepository(db).grant(user_id=user, workspace_id=other.id, role=access)
    worker, _, parent, _ = await connected_worker(
        ((admin, other.id, admin_id), (member, other.id, member_id)),
        monkeypatch,
        "agent",
        "https://10.0.0.7/v1",
    )
    cross = await member.post(
        f"/api/v1/ws/{other.id}/tasks/{parent['task_id']}/external",
        json={
            "agent_id": worker,
            "content": "cross",
            "client_message_id": "cross",
            "continue_task_id": root["task_id"],
        },
    )
    assert cross.status_code == 404
    from cubeplex.config import config

    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])

    follow = {
        "content": "follow",
        "client_message_id": "second",
        "task_id": root["task_id"],
        "goal_revision": root["goal_revision"],
        "recipient_instance_id": root["instance_id"],
        "instance_policy": "reuse",
    }
    reply = await member.post(url, json=follow)
    assert reply.is_success, reply.text
    second = await chat(reply.json()["attempt_id"])
    assert second.get("conversation_id") == "remote" and first["user"] == second["user"]
    queued = await member.post(url, json={**body, "client_message_id": "disabled"})
    assert (await admin.patch(connection_path, json={"enabled": False})).is_success
    with respx.mock as network:
        await execute_step(await claim(session_factory, queued.json()["attempt_id"]))
        assert not network.calls
    blocked = task.rsplit("/", 1)[0] + "/" + queued.json()["task_id"]
    assert (await member.get(blocked + "/external")).json()["state"] == "denied"


async def test_external_required_fields_and_disconnect(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import respx

    from cubeplex.workers.step import execute_step
    from tests.e2e.test_supervisor_delivery import claim

    (admin, _, _), (member, _, _) = four_layer_admin_and_member
    connection_path, url, task, root, body = await external_task(
        four_layer_admin_and_member, model, monkeypatch, "workflow"
    )
    import json

    parameters = {
        "user_input_form": [
            {"number": {"variable": "n", "required": True}},
            {"checkbox": {"variable": "check", "required": True}},
        ]
    }
    with respx.mock as network:
        network.get("https://10.0.0.7/v1/info").respond(json={"mode": "workflow"})
        network.get("https://10.0.0.7/v1/parameters").respond(json=parameters)
        await execute_step(await claim(session_factory, root["attempt_id"]))
        assert len(network.calls) == 2
    evidence = (await member.get(task + "/external")).json()
    assert evidence["state"] == "needs_input"
    assert set(evidence["missing"]) == {"check", "n"}
    msg = {
        "client_message_id": "input",
        "target_revision": evidence["target_revision"],
        "inputs": {"check": False, "n": 0},
    }
    invalid = {**msg, "inputs": {"check": 0, "n": False}}
    assert (await member.post(task + "/confirm-target", json=invalid)).status_code == 422
    assert (await member.post(task + "/confirm-target", json=msg)).is_success
    with respx.mock as network:
        network.get("https://10.0.0.7/v1/info").respond(json={"mode": "workflow"})
        network.get("https://10.0.0.7/v1/parameters").respond(json=parameters)
        post = network.post("https://10.0.0.7/v1/workflows/run").mock(
            side_effect=httpx.ReadError("disconnect")
        )
        await execute_step(await claim(session_factory, root["attempt_id"]))
        assert json.loads(post.calls.last.request.content)["inputs"] == {"check": False, "n": 0}
    assert (await member.get(task + "/external")).json()["state"] == "unknown"
    assert (
        await member.post(task + "/confirm-target", json={**msg, "client_message_id": "retry"})
    ).status_code == 409
    assert (await member.get(task)).json()["result_ref"] is None


async def test_supervisor_live_resources(
    model: dict[str, str],
    four_layer_admin_and_member: Pair,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from contextlib import AsyncExitStack

    from cubeloop.hitl import CheckpointedChannel, ask_user_tool

    from cubeplex.agents.checkpointer import shared_checkpointer
    from cubeplex.auth.dependencies import request_context
    from cubeplex.models import ExecutionAttempt, User
    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from cubeplex.services.agent_env import resolve_instance_env
    from cubeplex.streams import worker_fragments
    from cubeplex.streams.conversation_view import ConversationView
    from cubeplex.workers.role_tools import role_inputs
    from tests.e2e.test_supervisor_delivery import claim

    (admin, ws, _), (member, _, actor) = four_layer_admin_and_member
    base = f"/api/v1/ws/{ws}"
    draft = {
        "dispatch_mode": "summary_only",
        "name": "Writer",
        "system_prompt": "write",
        "tools": ["execute"],
        "model": model,
    }
    key = (await admin.post(base + "/superagents", json=draft)).json()["id"]
    path = f"{base}/superagents/{key}"
    secret = {"env_name": "TOKEN", "secret_value": "never-in-prompt", "hosts": ["api.example.com"]}
    env = await admin.post(f"{base}/agents/{key}/environment", json=secret)
    assert env.status_code == 201, env.text
    draft.update(env_ids=[env.json()["id"]])
    assert (await admin.put(path + "/draft", json=draft)).is_success
    assert (await admin.post(path + "/publish")).is_success
    created = await member.post(f"{base}/conversations?multi_agent=true&superagent_id={key}")
    url = f"{base}/conversations/{created.json()['id']}"
    sent = await member.post(url + "/messages", json={"client_message_id": "one", "content": "go"})
    lease = await claim(session_factory, sent.json()["attempt_id"])
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).start(lease)
        attempt = await db.get(ExecutionAttempt, lease.attempt_id)
        assert attempt
    transport = member._transport
    assert isinstance(transport, httpx.ASGITransport)
    async with AsyncExitStack() as stack, shared_checkpointer() as cp:
        channel = CheckpointedChannel(
            checkpointer=cp,
            thread_id=attempt.session_id,
            run_id=attempt.run_id,
            default_timeout=None,
        )
        prompt, tools, _ = await role_inputs(
            stack,
            lease,
            attempt,
            transport.app.state.encryption_backend,
            ask_user_tool(channel),
            8192,
        )
        assert prompt == "write"
        allowed = {t.name: t for t in tools}
        assert "execute" in allowed and "publish_file" not in allowed
        async with session_factory() as db:
            entries = await resolve_instance_env(db, attempt.org_id, ws, attempt.instance_id)
            assert [e.id for e in entries] == [env.json()["id"]]
        before = (await member.get(url + "/bootstrap")).json()
        assert before["active_runs"]
        async with session_factory() as db:
            user = await db.get(User, actor)
            assert user
            view = ConversationView(attempt.conversation_id, await request_context(ws, user, db))
        async with worker_fragments.cache() as cache:
            assert await worker_fragments.publish(cache, attempt.id, "first")
            assert await worker_fragments.publish(cache, attempt.id, "private")
        frames = view.stream(int(before["cursor"]))
        assert "first" in await anext(frames)
        draft.update(policy={"enabled": False})
        assert (await admin.put(path + "/draft", json=draft)).is_success
        assert (await admin.post(path + "/publish")).is_success
        assert "snapshot_required" in await anext(frames)
        await frames.aclose()
        after = (await member.get(url + "/bootstrap")).json()
        assert not after["active_runs"] and not after["messages"]
        assert int(after["cursor"]) > int(before["cursor"])
        stale = await member.get(url + "/stream", headers={"Last-Event-ID": before["cursor"]})
        assert stale.status_code == 409
        async with session_factory() as db:
            assert not await resolve_instance_env(db, attempt.org_id, ws, attempt.instance_id)
        with pytest.raises(PermissionError):
            await allowed["execute"].execute(
                "denied", allowed["execute"].parameters(description="Check access", command="true")
            )


@pytest.mark.parametrize("organization", [True, False])
async def test_dispatch_version(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    organization: bool,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), _ = four_layer_admin_and_member
    root = A if organization else f"/api/v1/ws/{ws}/superagents"
    data = {"name": "Writer", "system_prompt": "Write", "model": model}
    created = (await admin.post(root, json=data)).json()
    assert created["draft"]["dispatch_mode"] == "autonomous"
    path = f"{root}/{created['id']}"
    match = {"If-Match": str(created["draft_version"])}
    result = await admin.post(path + "/publish", headers=match, json={"version_name": "First"})
    assert result.status_code == 200, result.text
    live = result.json()
    assert live["revisions"][0]["version_name"] == "First"
    assert live["revisions"][0]["dispatch_mode"] == "autonomous"
    if not organization:
        conv = f"/api/v1/ws/{ws}/conversations"
        created_chat = await admin.post(f"{conv}?multi_agent=true&superagent_id={created['id']}")
        url = f"{conv}/{created_chat.json()['id']}/messages"
        goal = {"client_message_id": "one", "content": "Write"}
        accepted = await admin.post(url, json=goal)
        assert accepted.status_code == 200, accepted.text
        goal["client_message_id"] = "two"
    restore = f"{path}/revisions/{live['active_revision_id']}/restore"
    for stale in (
        await admin.post(path + "/publish", headers=match),
        await admin.post(restore, headers=match),
        await admin.put(path + "/draft", headers=match, json=data),
    ):
        assert stale.status_code == 412
        assert stale.json()["detail"]["draft_version"] == live["draft_version"]
    saved = await admin.put(
        path + "/draft",
        json={**data, "dispatch_mode": "summary_only"},
        headers={"If-Match": str(live["draft_version"])},
    )
    assert saved.json()["draft_version"] == live["draft_version"] + 1
    second = (await admin.post(path + "/publish")).json()
    restored = (await admin.post(restore)).json()
    assert restored["draft"]["dispatch_mode"] == "autonomous"
    assert restored["active_revision_id"] == second["active_revision_id"]
    assert restored["revisions"][0]["dispatch_mode"] == "summary_only"
    if not organization:
        accepted = await admin.post(url, json=goal)
        assert accepted.status_code == 200, accepted.text

    from cubeplex.models.agent_role import AgentRevision, OrganizationAgentRevision

    async with session_factory.begin() as db:
        table = OrganizationAgentRevision if organization else AgentRevision
        old = await db.get(table, live["active_revision_id"])
        assert old
        old.snapshot = {k: v for k, v in old.snapshot.items() if k != "dispatch_mode"}
    legacy = (await admin.post(restore)).json()
    assert legacy["draft"]["dispatch_mode"] == "summary_only"
    assert legacy["active_revision_id"] == second["active_revision_id"]


@pytest.fixture
async def autonomous_root(
    four_layer_admin_and_member: Pair, model: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> tuple[str, list[str], str]:
    from cubeplex.config import config

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    path = f"/api/v1/ws/{ws}"
    draft = {"name": "Warehouse", "model_id": "pro", "system_prompt": "Check inventory"}
    worker = (await admin.post(path + "/agents", json=draft)).json()["id"]
    assert (await admin.post(f"{path}/agents/{worker}/publish", json={"name": "v1"})).is_success
    calculator = (await admin.post(path + "/agents", json={**draft, "name": "Calc"})).json()["id"]
    assert (await admin.post(f"{path}/agents/{calculator}/publish", json={"name": "v1"})).is_success
    workers = [worker, calculator]
    for name in ("Balance", "Forecast", "Archive"):
        extra = (await admin.post(path + "/agents", json={**draft, "name": name})).json()["id"]
        assert (await admin.post(f"{path}/agents/{extra}/publish", json={"name": "v1"})).is_success
        workers.append(extra)
    agent = await publish(
        admin,
        path + "/superagents",
        {
            "name": "Dispatcher",
            "system_prompt": "Dispatch",
            "model": model,
            "worker_ids": workers,
            "dispatch_mode": "autonomous",
        },
    )
    conv = await member.post(path + f"/conversations?multi_agent=true&superagent_id={agent['id']}")
    url = path + f"/conversations/{conv.json()['id']}"
    sent = await member.post(
        url + "/messages", json={"content": "check", "client_message_id": "main"}
    )
    assert sent.is_success, sent.text
    root = sent.json()
    return url, workers, root["task_id"]


@pytest.mark.parametrize("failed", [False, True])
async def test_parallel_plan(
    failed: bool,
    four_layer_admin_and_member: Pair,
    autonomous_root: tuple[str, list[str], str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from typing import Any

    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    _, workers, root = autonomous_root

    async def view(task: str) -> dict[str, Any]:
        row: dict[str, Any] = (await member.get(f"/api/v1/ws/{ws}/tasks/{task}")).json()
        return row

    async def start(task: str) -> ExecutionLease:
        lease = await claim(session_factory, (await view(task))["attempt_id"])
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).start(lease)
        return lease

    async def finish(lease: ExecutionLease) -> None:
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).finish(lease, "completed")

    decision = await claim(session_factory, (await view(root))["attempt_id"])
    tools = await tools_for(session_factory, member, decision)
    for dependency in ("$1", root):
        with pytest.raises(PermissionError):
            await call(
                tools["delegate_task"],
                agent_id=workers[0],
                content="invalid",
                additional_steps=[
                    {"agent_id": workers[1], "content": "loop", "start_after": [dependency]}
                ],
            )
    batch = await call(
        tools["delegate_task"],
        agent_id=workers[0],
        content="slow",
        additional_steps=[
            {"agent_id": workers[1], "content": "fast"},
            {"agent_id": workers[2], "content": "use fast", "start_after": ["$1"]},
            {"agent_id": workers[3], "content": "prepare", "submit_after": ["$1"]},
        ],
    )
    await finish(decision)
    slow, fast, dependent, staged = [r["task_id"] for r in batch["steps"]]
    outstanding = await start(slow)
    quick = await start(fast)
    await finish(await start(staged))
    assert (await view(staged))["status"] == "preparing"
    assert (await view(dependent))["status"] == "blocked"
    if failed:
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).finish(quick, "failed")
        assert (await view(staged))["status"] == "failed"
        assert (await view(dependent))["status"] == "failed"
        assert (await view(slow))["status"] == "running"
        await finish(outstanding)
        for _ in range(4):
            if (await view(root))["status"] == "queued":
                await finish(await start(root))
        assert (await view(root))["status"] == "failed"
        return
    await finish(quick)
    assert (await view(staged))["status"] == "completed"
    assert (await view(slow))["status"] == "running"
    next_step = await start(dependent)
    wake = await start(root)
    await finish(next_step)
    await finish(wake)
    assert (await view(root))["status"] == "queued"
    again = await start(root)
    await finish(outstanding)
    await finish(again)
    final = await claim(session_factory, (await view(root))["attempt_id"])
    reader = await tools_for(session_factory, member, final)
    inbox = await call(reader["read_task_inbox"])
    assert [item["source_task_id"] for item in inbox] == [fast, staged, dependent, slow]
    await finish(final)
    # Staged and fast can share the first queued decision only within 300 ms.
    if (await view(root))["status"] == "queued":
        await finish(await start(root))
    # The worker leases finished, but none supplied business data or a file.
    empty = await view(root)
    assert empty["status"] == "failed" and empty["final_result_ref"] is None


@pytest.mark.parametrize("replace", [False, True])
async def test_original_delivery_after_failed_lookup(
    four_layer_admin_and_member: Pair,
    autonomous_root: tuple[str, list[str], str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    replace: bool,
) -> None:
    from typing import Any

    from cubeloop.providers.faux import FauxProvider, faux_assistant_message

    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from cubeplex.workers.step import execute_step
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    url, workers, root = autonomous_root
    base = f"/api/v1/ws/{ws}"
    original = '{"amount":17.00,"voucher":"007"}'

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="test")
        faux.set_responses([faux_assistant_message(original)])
        return faux

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)

    async def view(task: str) -> dict[str, Any]:
        row: dict[str, Any] = (await member.get(f"{base}/tasks/{task}")).json()
        return row

    async def delegate(agent: str, **kwargs: Any) -> str:
        lease = await claim(session_factory, (await view(root))["attempt_id"])
        tools = await tools_for(session_factory, member, lease)
        child = await call(tools["delegate_task"], agent_id=agent, content="lookup", **kwargs)
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).finish(lease, "completed")
        return str(child["task_id"])

    failed = await delegate(workers[0], reason="Stock")
    owned = await claim(session_factory, (await view(failed))["attempt_id"])
    async with session_factory.begin() as db:
        repo = ExecutionAttemptRepository(db)
        assert await repo.start(owned)
        assert await repo.finish(owned, "failed")
    child = await delegate(workers[1], **({"replaces": failed} if replace else {}))
    await execute_step(await claim(session_factory, (await view(child))["attempt_id"]))
    source = (await view(child))["result_ref"]
    lease = await claim(session_factory, (await view(root))["attempt_id"])
    from cubeloop.providers.faux import faux_tool_call

    def deliver(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="test")
        args_dict = {"result_ref": source, "deliver_original": True}
        faux.set_responses(
            [
                faux_assistant_message(
                    faux_tool_call("read_task_result", args_dict), stop_reason="tool_use"
                )
            ]
        )
        return faux

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", deliver)
    await execute_step(lease)
    result = await view(root)
    assert result["status"] == ("completed" if replace else "failed")
    assert result["business_status"] == ("completed" if replace else "partial")
    assert result["unmet_requirements"] == ([] if replace else ["Stock"])
    assert result["result_ref"] == (result["final_result_ref"] if replace else None)
    delivery = (await member.get(f"{base}/results/{result['final_result_ref']}")).json()
    assert delivery["sources"] == [source]
    assert delivery["original"] == original
    assert delivery["data"]["voucher"] == "007"
    history = (await member.get(url + "/bootstrap")).json()["messages"]
    reply = [m for m in history if m["role"] == "assistant"]
    assert len(reply) == 1 and original in reply[0]["content"][0]["text"]
    assert "read_task_result" not in str(reply) and source not in str(reply)
    if not replace:
        assert "Stock" in str(reply)
    (admin, _, _), _ = four_layer_admin_and_member
    revoked = {"enabled": False, "allowed_user_ids": [], "allowed_tools": []}
    assert (await admin.put(f"{base}/agents/{workers[1]}/policy", json=revoked)).is_success
    assert (await member.get(f"{base}/results/{result['final_result_ref']}")).status_code == 404
    assert original not in str((await member.get(url + "/bootstrap")).json())


async def test_replan_from_delivered_receipts(
    four_layer_admin_and_member: Pair,
    autonomous_root: tuple[str, list[str], str],
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import json
    from typing import Any
    from uuid import uuid4

    from cubeloop.providers.faux import FauxProvider, faux_assistant_message
    from fastapi import HTTPException

    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from cubeplex.workers.step import execute_step
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    url, workers, task_id = autonomous_root
    worker, calculator = workers[:2]
    path = f"/api/v1/ws/{ws}"
    root = {"task_id": task_id}
    tokens: list[str] = []
    received: list[str] = []

    def respond(messages: Any, model: Any, prompt: str, tools: Any) -> Any:
        received.append(str(messages[-1]))
        tokens.append(uuid4().hex)
        data = {"id": tokens[-1], "private": "omit-me", "amounts": [False, 0]}
        return faux_assistant_message(json.dumps(data))

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="test")
        faux.set_responses([respond])
        return faux

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    task_url = path + "/tasks/"
    root_url = task_url + root["task_id"]

    async def dispatch(agent_id: str, text: str, **kwargs: Any) -> dict[str, Any]:
        current = (await member.get(root_url)).json()
        lease = await claim(session_factory, current["attempt_id"])
        tools = await tools_for(session_factory, member, lease)
        child = await call(tools["delegate_task"], agent_id=agent_id, content=text, **kwargs)
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).finish(lease, "completed")
        child_url = task_url + child["task_id"]
        attempt = (await member.get(child_url)).json()["attempt_id"]
        await execute_step(await claim(session_factory, attempt))
        result: dict[str, Any] = (await member.get(child_url)).json()
        assert result["status"] == "completed"
        assert result["result_ref"] is not None
        return result

    proof = await dispatch(worker, "verify")
    fields = {"voucher": {"result_ref": proof["result_ref"], "path": "/id"}}
    calculation = await dispatch(calculator, "calculate", inputs=fields)
    assert tokens[0] in received[1] and "omit-me" not in received[1]
    assert calculation["start_after"] == [proof["task_id"]]
    current = (await member.get(root_url)).json()
    lease = await claim(session_factory, current["attempt_id"])
    tools = await tools_for(session_factory, member, lease)
    inbox = await call(tools["read_task_inbox"])
    assert [(item["source_agent_id"], item["result_ref"]) for item in inbox] == [
        (worker, proof["result_ref"]),
        (calculator, calculation["result_ref"]),
    ]
    for malformed in (
        "fabricated",
        {"result_ref": proof["result_ref"], "path": "/producer/attempt_id"},
        {"result_ref": proof["result_ref"], "path": "/amounts"},
    ):
        with pytest.raises(PermissionError):
            await call(
                tools["delegate_task"],
                agent_id=calculator,
                inputs={"voucher": malformed},
                content="try untrusted field",
            )
    repeated = await call(
        tools["delegate_task"], agent_id=calculator, content="compute it again", inputs=fields
    )
    assert repeated["task_id"] == calculation["task_id"]
    assert repeated["status"] == "completed"
    assert repeated["reused"] is True
    correction = await call(
        tools["delegate_task"],
        agent_id=calculator,
        content="recalculate",
        reason="Updated receipt",
        inputs={"voucher": {"result_ref": calculation["result_ref"], "path": "/id"}},
    )
    assert correction["task_id"] != calculation["task_id"]
    view = (await member.get(url + "/bootstrap")).json()
    assert len([t for t in view["tasks"] if t["parent_task_id"] == root["task_id"]]) == 3
    latest = (await member.get(task_url + correction["task_id"])).json()
    assert latest["reason"] == "Updated receipt" and latest["required"]
    assert latest["start_after"] == [calculation["task_id"]]
    pending = await call(
        tools["delegate_task"],
        agent_id=calculator,
        content="redo",
        inputs={"voucher": {"result_ref": calculation["result_ref"], "path": "/id"}},
    )
    assert pending == correction
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(lease, "completed")
    await execute_step(await claim(session_factory, latest["attempt_id"]))
    assert len(received) == 3 and tokens[1] in received[2]
    assert tokens[0] not in received[2]

    latest_root = (await member.get(root_url)).json()
    lease = await claim(session_factory, latest_root["attempt_id"])
    tools = await tools_for(session_factory, member, lease)
    # Two previous calculations plus six new business requests exhaust this worker.
    for index in range(6):
        child = await call(
            tools["delegate_task"],
            agent_id=calculator,
            content="check",
            inputs={f"line{index}": fields["voucher"]},
        )
    with pytest.raises(HTTPException, match="eight"):
        await call(
            tools["delegate_task"],
            agent_id=calculator,
            content="check",
            inputs={"last": fields["voucher"]},
        )

    # Keep one branch returning while other approved work remains in flight.
    # Decision 16 can still issue delegations 32 and 33 to eligible workers.
    for turn in range(12):
        async with session_factory.begin() as db:
            assert await ExecutionAttemptRepository(db).finish(lease, "completed")
        current_child = (await member.get(task_url + child["task_id"])).json()
        worker_lease = await claim(session_factory, current_child["attempt_id"])
        async with session_factory.begin() as db:
            repo = ExecutionAttemptRepository(db)
            assert await repo.start(worker_lease)
            assert await repo.finish(worker_lease, "completed")
        next_root = (await member.get(root_url)).json()
        lease = await claim(session_factory, next_root["attempt_id"])
        tools = await tools_for(session_factory, member, lease)
        jobs = [
            {
                "agent_id": workers[2 + n % 3],
                "content": "check",
                "inputs": {f"line{n}": fields["voucher"]},
            }
            for n in (2 * turn, 2 * turn + 1)
        ]
        receipt = await call(tools["delegate_task"], **jobs[0], additional_steps=jobs[1:])
        child = receipt["steps"][0]
    graph = (await member.get(url + "/bootstrap")).json()
    assert len([t for t in graph["tasks"] if t["parent_task_id"] == task_id]) == 33


async def test_shared_goal_slots(
    four_layer_admin_and_member: Pair,
    autonomous_root: tuple[str, list[str], str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from tests.e2e.test_supervisor_delivery import call, claim, tools_for

    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    _, workers, root = autonomous_root

    async def attempt(task: str) -> str:
        return str((await member.get(f"/api/v1/ws/{ws}/tasks/{task}")).json()["attempt_id"])

    decision = await claim(session_factory, await attempt(root))
    tools = await tools_for(session_factory, member, decision)
    batch = await call(
        tools["delegate_task"],
        agent_id=workers[0],
        content="check",
        additional_steps=[{"agent_id": w, "content": "check"} for w in workers[1:]],
    )
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).finish(decision, "completed")
    # Claim each of the first four on a separate queue to exclude workspace queue limits.
    active = [await claim(session_factory, await attempt(r["task_id"])) for r in batch["steps"][:4]]
    async with session_factory.begin() as db:
        from cubeplex.models import ExecutionAttempt

        fifth = await db.get(ExecutionAttempt, await attempt(batch["steps"][4]["task_id"]))
        assert fifth
        fifth.queue = fifth.id
        repo = ExecutionAttemptRepository(db, workspace_limit=10)
        assert await repo.reserve(fifth.queue) is None
        assert await repo.start(active[0])
        assert await repo.finish(active[0], "completed")
    await claim(session_factory, await attempt(batch["steps"][4]["task_id"]))


async def test_a2a_candidate_details(
    four_layer_admin_and_member: Pair, model: dict[str, str]
) -> None:
    import respx

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    path = f"/api/v1/ws/{ws}"
    endpoint = "https://10.0.0.7/v1"
    connection = await admin.post(
        path + "/external-agents",
        json={
            "name": "Calculator",
            "endpoint": endpoint,
            "kind": "a2a",
            "enabled": True,
            "member_access": "all",
        },
    )
    key = connection.json()["id"]
    url = path + "/external-agents/" + key
    workers = path + "/external-workers"
    role = await publish(admin, workers, {"name": "Math", "connection_id": key})
    agent = await publish(
        admin,
        path + "/superagents",
        {"name": "Lead", "system_prompt": "v1", "model": model, "worker_ids": [role["id"]]},
    )
    interface = {"url": endpoint, "protocolVersion": "1.0", "protocolBinding": "HTTP+JSON"}
    with respx.mock as network:
        network.post(url__startswith="http://test/").pass_through()
        network.get(endpoint + "/.well-known/agent-card.json").respond(
            json={
                "supportedInterfaces": [interface],
                "skills": [{"id": "calculate", "description": "private"}, {"id": {"bad": 1}}],
                "defaultInputModes": ["text/plain"],
                "defaultOutputModes": ["text/plain", "application/json"],
            }
        )
        check = await admin.post(url + "/check")
        assert check.json()["error"] is None, check.text
    published = path + f"/superagents/{agent['id']}/workers"
    for response in (
        await member.get(published),
        await member.get(workers),
        await admin.get(workers + "/manage"),
    ):
        assert response.json()[0]["a2a"] == {
            "skills": ["calculate"],
            "inputs": ["text/plain"],
            "outputs": ["text/plain", "application/json"],
        }
        assert endpoint not in response.text and "private" not in response.text
    assert key not in (await member.get(published)).text
    assert (await admin.patch(url, json={"timeout_seconds": 22})).is_success
    assert "calculate" not in (await member.get(published)).text


async def wait_for_connection_lock(db: AsyncSession, request: asyncio.Task[httpx.Response]) -> None:
    from sqlalchemy import text

    blocked = text(
        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
    )
    async with asyncio.timeout(10):
        while not await db.scalar(blocked):
            assert not request.done(), "request completed before the connection lock was released"
            await asyncio.sleep(0.01)


async def test_external_execution_serializes_revocation(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from cubeplex.models import ExecutionAttempt
    from cubeplex.services.agent_adapters.registry import resolve_operation

    (admin, _, _), (_, _, actor) = four_layer_admin_and_member
    url, _, _, root, _ = await external_task(
        four_layer_admin_and_member, model, monkeypatch, "workflow"
    )
    target = url.rsplit("/", 1)[-1]
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        async with session_factory.begin() as db:
            attempt = await db.get(ExecutionAttempt, root["attempt_id"])
            assert attempt
            await resolve_operation(db, attempt, actor, target)
            revoke = tasks.create_task(admin.patch(url, json={"member_access": "none"}))
            await wait_for_connection_lock(db, revoke)
    assert revoke.result().status_code == 200
    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, root["attempt_id"])
        assert attempt
        with pytest.raises(HTTPException) as denied:
            await resolve_operation(db, attempt, actor, target)
        assert denied.value.status_code == 404


async def test_concurrent_catalog_reads(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cubeplex.config import config
    from cubeplex.models import mixins
    from cubeplex.models.external_connection import WorkspaceConnection
    from cubeplex.models.public_id import PREFIX_AGENT_DEFINITION

    (admin, ws, _), _ = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    path = f"/api/v1/ws/{ws}"
    keys: list[str] = []
    revisions: dict[str, object] = {}
    generate = mixins.generate_public_id
    # Python puts X first, PostgreSQL en_US puts it last.
    stem = generate(PREFIX_AGENT_DEFINITION)[:-1]
    letters = iter("Xcde")

    def worker_id(prefix: str) -> str:
        return stem + next(letters) if prefix == PREFIX_AGENT_DEFINITION else generate(prefix)

    with monkeypatch.context() as patch:
        patch.setattr(mixins, "generate_public_id", worker_id)
        for i, kind in enumerate(("workflow", "chatflow", "a2a", "a2a")):
            name = f"Gateway {i}"
            response = await admin.post(
                path + "/external-agents",
                json={
                    "name": name,
                    "endpoint": f"https://10.0.0.{i + 1}/v1",
                    "kind": kind,
                    "api_key": "hidden",
                    "enabled": True,
                    "member_access": "all",
                },
            )
            assert response.status_code == 201, response.text
            keys.append(response.json()["id"])
            worker = await publish(
                admin,
                path + "/external-workers",
                {"name": name, "connection_id": keys[-1], "description": "lookup"},
            )
            revisions[str(worker["id"])] = worker["active_revision_id"]
    agent = await publish(
        admin,
        path + "/superagents",
        {
            "name": "Dispatcher",
            "system_prompt": "Dispatch",
            "model": model,
            "worker_ids": list(revisions),
            "dispatch_mode": "autonomous",
        },
    )

    async def refresh() -> None:
        paths = ("superagents", "superagents/manage", "external-workers", "external-workers/manage")
        async with asyncio.timeout(15):
            results = await asyncio.gather(*(admin.get(f"{path}/{route}") for route in paths))
        for route, result in zip(paths, results, strict=True):
            assert result.status_code == 200, result.text
            expected = (
                {str(agent["id"]): agent["active_revision_id"]}
                if route.startswith("superagents")
                else revisions
            )
            assert {
                item["id"]: item["active_revision_id"]
                for item in result.json()
                if item["id"] in expected and item["available"]
            } == expected

    await refresh()
    supervisor = f"{path}/superagents/{agent['id']}"
    candidates = await admin.get(supervisor + "/workers")
    assert {row["id"] for row in candidates.json()} == set(revisions)

    # Even with bytewise collation, every catalog must finish before a writer commits.
    async with asyncio.timeout(25), asyncio.TaskGroup() as tasks:
        async with session_factory.begin() as db:
            connection = await db.get(WorkspaceConnection, keys[0], with_for_update=True)
            assert connection
            connection.settings = {**connection.settings, "enabled": False}
            connection.revision += 1
            await db.flush()
            await refresh()

            # Publishing must wait for that same change and then reject the disabled worker.
            publishing = tasks.create_task(admin.post(supervisor + "/publish"))
            await wait_for_connection_lock(db, publishing)
    assert publishing.result().status_code == 422
    detail = (await admin.get(supervisor)).json()
    assert not detail["available"]
    assert detail["active_revision_id"] == agent["active_revision_id"]
