from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.e2e.conftest import create_worker_conversation, publish_test_worker

Clients = tuple[tuple[httpx.AsyncClient, str, str], tuple[httpx.AsyncClient, str, str]]


@pytest.mark.asyncio
async def test_publish_restore_and_revoke(four_layer_admin_and_member: Clients) -> None:
    (admin, ws, uid), (member, _, _) = four_layer_admin_and_member
    base = f"/api/v1/ws/{ws}/agents"
    draft = {"name": "writer", "description": "write", "system_prompt": "secret", "model_id": "pro"}
    assert (await member.post(base, json=draft)).status_code == 403
    role = (await admin.post(base, json=draft)).json()
    path = f"{base}/{role['id']}"
    assert (await member.get(path)).status_code == 404
    first = (await admin.post(path + "/publish", json={"name": "first"})).json()
    assert (await member.get(path)).json()["name"] == "writer"
    assert "secret" not in (await member.get(base)).text
    await admin.put(path + "/draft", json={**draft, "name": "new"})
    assert (await member.get(path)).json()["name"] == "writer"
    second = (await admin.post(path + "/publish", json={"name": "second"})).json()
    restored = (await admin.post(path + f"/revisions/{first['active_revision_id']}/restore")).json()
    assert restored["draft"]["name"] == "writer"
    assert restored["active_revision_id"] == second["active_revision_id"]
    assert (await member.get(path)).json()["name"] == "new"
    await admin.put(
        path + "/policy", json={"enabled": True, "allowed_user_ids": [uid], "allowed_tools": []}
    )
    assert (await member.get(path)).status_code == 404
    assert (await member.get(base)).json() == []


@pytest.mark.asyncio
async def test_instance_pins_revision_and_respects_policy(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from cubeplex.config import config

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    draft = {"name": "writer", "model_id": "pro", "system_prompt": "first"}
    role = (await admin.post(base + "/agents", json=draft)).json()
    path = base + "/agents/" + role["id"]
    await admin.post(path + "/publish", json={"name": "v1"})
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    conv = base + "/conversations/" + cid
    body = {
        "agent_id": role["id"],
        "instance_policy": "new",
        "content": "hello",
        "client_message_id": "one",
    }
    first = await member.post(conv + "/messages", json=body)
    assert first.status_code == 200, first.text
    assert (await member.post(conv + "/messages", json=body)).json() == first.json()
    iid = first.json()["instance_id"]
    assert len((await member.get(conv + "/instances")).json()) == 1
    follow = {"content": "again", "client_message_id": "two", "recipient_instance_id": iid}
    assert (await member.post(conv + "/messages", json=follow)).json()["instance_id"] == iid
    await admin.put(path + "/draft", json={**draft, "system_prompt": "second", "model_id": "lite"})
    await admin.post(path + "/publish", json={"name": "v2"})
    assert (
        await member.post(conv + "/messages", json={**follow, "client_message_id": "three"})
    ).status_code == 409
    auto = {**body, "instance_policy": "auto", "client_message_id": "four"}
    assert (await member.post(conv + "/messages", json=auto)).json()["instance_id"] != iid
    assert (
        await member.post(
            conv + "/messages", json={**body, "agent_id": "unknown", "client_message_id": "five"}
        )
    ).status_code == 404
    from cubeplex.models.execution_attempt import ExecutionAttempt
    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository

    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, first.json()["attempt_id"])
        assert attempt
        attempt.queue = attempt.id
        repo = ExecutionAttemptRepository(db)
        command = await repo.reserve(attempt.id)
        assert command and await repo.claim(command)
    steering = {"run_id": first.json()["run_id"], "steer_id": "before", "content": "hello"}
    assert (await member.post(conv + "/steer", json=steering)).status_code == 202
    graph = (await member.get(conv + "/graph")).json()
    assert graph["attempts"]
    await admin.put(
        path + "/policy", json={"enabled": False, "allowed_tools": [], "allowed_user_ids": []}
    )
    assert (
        await member.post(conv + "/steer", json={**steering, "steer_id": "after"})
    ).status_code == 404
    assert (await member.get(conv + "/bootstrap")).json()["roots"] == []
    restricted = (await member.get(conv + "/graph")).json()
    assert not restricted["attempts"] and not restricted["links"] and not restricted["tasks"]
    assert int(restricted["cursor"]) > int(graph["cursor"])
    assert (
        await member.get(conv + "/stream", headers={"Last-Event-ID": graph["cursor"]})
    ).status_code == 409
    assert (await member.post(conv + "/messages", json=body)).status_code == 404
    assert (await member.get(conv + "/instances")).json() == []
    assert (
        await member.post(conv + "/messages", json={**auto, "client_message_id": "six"})
    ).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("with_skill", [False, True])
async def test_worker_runs_pinned_roles_after_republish(
    with_skill: bool,
    tmp_path: Path,
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_text

    from cubeplex.config import config
    from cubeplex.models.execution_attempt import ExecutionAttempt
    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from cubeplex.workers.step import execute_step

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    conv = base + "/conversations/" + cid
    from uuid import uuid4

    from cubeloop.providers.faux import faux_tool_call

    seen = []
    name = "review-" + uuid4().hex[:10]
    loaded = []

    def reply(messages: Any, model: Any, prompt: str, tools: Any) -> Any:
        seen.append((model.id, prompt.splitlines()[-1], [tool.name for tool in tools or []]))
        if with_skill and tools and model.id == "first":
            if not any("skill-secret" in str(m) for m in messages):
                return faux_assistant_message(
                    faux_tool_call("load_skill", {"skill_name": name}), stop_reason="tool_use"
                )
            loaded.append(True)
        return faux_assistant_message([faux_text("done")], stop_reason="stop")

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        result = FauxProvider(provider_id="roles")
        result.set_responses([reply, reply])
        return result

    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    from sqlmodel import select

    from cubeplex.models import Workspace
    from cubeplex.models.org_settings import MODEL_PRESETS_KEY, OrgSettings
    from tests.e2e.conftest import persisted_admission_models

    async with session_factory() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace
        if with_skill:
            from cubeplex.repositories.skill import (
                OrgSkillInstallRepository,
                SkillRepository,
                SkillVersionRepository,
                WorkspaceSkillBindingRepository,
            )

            skill = await SkillRepository(db).create_preinstalled(
                name=name, description="d", keywords=[], current_version="1.0.0"
            )
            version = await SkillVersionRepository(db).create(
                skill_id=skill.id,
                version="1.0.0",
                description="d",
                keywords=[],
                raw_metadata={},
                storage_prefix=name,
                entry_file="SKILL.md",
                uploaded_by_user_id=None,
                content_hash="",
            )
            install = await OrgSkillInstallRepository(db).upsert(
                org_id=workspace.org_id,
                skill_id=skill.id,
                installed_version="1.0.0",
                installed_by_user_id=four_layer_admin_and_member[0][2],
            )
            await WorkspaceSkillBindingRepository(
                db, org_id=workspace.org_id, workspace_id=ws
            ).enable(install.id)
            await db.commit()
            monkeypatch.setitem(config.skills, "cache_root", str(tmp_path))
            folder = tmp_path / version.id
            folder.mkdir()
            (folder / ".extracted").touch()
            (folder / "SKILL.md").write_text("skill-secret")
        async with persisted_admission_models(db, workspace.org_id):
            settings = await db.scalar(
                select(OrgSettings).where(
                    OrgSettings.org_id == workspace.org_id, OrgSettings.key == MODEL_PRESETS_KEY
                )
            )
            assert settings
            settings.value = {
                **settings.value,
                "custom_presets": [
                    {"label": key, "primary": "provider/" + key, "fallbacks": [], "description": ""}
                    for key in ("first", "next")
                ],
                "default_preset": "first",
            }
            await db.commit()
            for key in ("first", "next"):
                draft = {
                    "name": key,
                    "model_id": key,
                    "system_prompt": "pinned " + key,
                    "tools": ["calculator", "load_skill"] if with_skill else ["calculator"],
                    "skills": [name] if with_skill and key == "first" else [],
                }
                role = (await admin.post(base + "/agents", json=draft)).json()
                path = base + "/agents/" + role["id"]
                await admin.put(
                    path + "/policy",
                    json={
                        "enabled": True,
                        "allowed_user_ids": [],
                        "allowed_tools": ["calculator", "load_skill"],
                    },
                )
                assert (await admin.post(path + "/test", json={"message": "preview"})).json() == {
                    "answer": "done"
                }
                assert not (await member.get(conv + "/bootstrap")).json()["active_runs"]
                await admin.post(path + "/publish", json={"name": "first"})
                from cubeplex.models import Conversation
                from cubeplex.models.agent_role import AgentDefinition, AgentRevision

                conversation = await db.get(Conversation, cid)
                assert conversation and conversation.superagent_id
                supervisor = await db.get(AgentDefinition, conversation.superagent_id)
                assert supervisor and supervisor.active_revision_id
                rev = await db.get(AgentRevision, supervisor.active_revision_id)
                assert rev
                published = AgentRevision(
                    org_id=rev.org_id,
                    workspace_id=ws,
                    agent_id=supervisor.id,
                    version=rev.version + 1,
                    name=key,
                    notes="",
                    snapshot={**rev.snapshot, "worker_ids": [role["id"]]},
                )
                db.add(published)
                supervisor.active_revision_id = published.id
                await db.commit()
                result = (
                    await member.post(
                        conv + "/messages",
                        json={"agent_id": role["id"], "client_message_id": key, "content": "hello"},
                    )
                ).json()
                await admin.put(path + "/draft", json={**draft, "system_prompt": "later"})
                await admin.post(path + "/publish", json={"name": "second"})
                if key == "next":
                    await admin.put(
                        path + "/policy",
                        json={"enabled": True, "allowed_user_ids": [], "allowed_tools": []},
                    )
                async with session_factory.begin() as worker_db:
                    attempt = await worker_db.get(ExecutionAttempt, result["attempt_id"])
                    assert attempt and attempt.agent_version == 1
                    attempt.queue = attempt.id
                    repo = ExecutionAttemptRepository(worker_db)
                    command = await repo.reserve(attempt.id)
                    assert command
                    lease = await repo.claim(command)
                    assert lease
                await execute_step(lease)
    if with_skill:
        assert all("skill-secret" not in prompt for _, prompt, _ in seen)
        assert loaded
        return
    assert seen == [
        ("first", "pinned first", []),
        ("first", "pinned first", ["calculator"]),
        ("next", "pinned next", []),
        ("next", "pinned next", []),
    ]
    history = (await member.get(conv + "/bootstrap")).json()
    assert len(history["messages"]) == 4
    assert all(root["status"] == "completed" for root in history["roots"])

    import json
    from contextlib import aclosing

    from cubeplex.auth.dependencies import request_context
    from cubeplex.models import User
    from cubeplex.streams.conversation_view import ConversationView

    async with session_factory() as db:
        user = await db.get(User, four_layer_admin_and_member[1][2])
        assert user
        view = ConversationView(cid, await request_context(ws, user, db))
    fragments = {}
    async with aclosing(view.stream(0)) as stream:
        async for frame in stream:
            if frame.startswith(":"):
                break
            event = json.loads(frame.split("data: ")[1])
            if event["type"] == "text_delta":
                assert frame.startswith("data: ")
                parts = fragments.setdefault(event["attempt_id"], [])
                assert event["data"]["fragment_no"] == len(parts) + 1
                parts.append(event["data"]["text"])
    assert {key: "".join(parts) for key, parts in fragments.items()} == {
        r["attempt_id"]: "done" for r in history["roots"]
    }


@pytest.mark.parametrize("cancel", [False, True])
async def test_revoked_branch(
    four_layer_admin_and_member: Clients, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    from cubeplex.config import config

    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    role = (
        await admin.post(
            base + "/agents", json={"name": "review", "model_id": "pro", "system_prompt": "check"}
        )
    ).json()
    path = base + "/agents/" + role["id"]
    await admin.post(path + "/publish", json={"name": "v1"})
    worker_id = await publish_test_worker(ws)
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    body = {"content": "coordinate", "client_message_id": "root"}
    root = (await member.post(f"{base}/conversations/{cid}/messages", json=body)).json()
    tasks = base + "/tasks/"
    hidden = (
        await member.post(
            tasks + root["task_id"] + "/delegate", json={**body, "agent_id": role["id"]}
        )
    ).json()
    visible = (
        await member.post(
            tasks + hidden["task_id"] + "/delegate", json={**body, "agent_id": worker_id}
        )
    ).json()
    await admin.put(
        path + "/policy", json={"enabled": False, "allowed_user_ids": [], "allowed_tools": []}
    )
    assert (await member.get(tasks + hidden["task_id"])).status_code == 404
    if cancel:
        stopped = await member.post(
            tasks + root["task_id"] + "/cancel",
            json={"attempt_id": root["attempt_id"], "goal_revision": 1},
        )
        assert stopped.status_code == 200
        assert (await member.get(tasks + visible["task_id"])).json()["status"] == "cancelled"
    else:
        assert (await member.get(tasks + visible["task_id"])).json()["parent_task_id"] is None
