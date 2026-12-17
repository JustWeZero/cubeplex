"""Exercise public-space access with independent authenticated sessions."""

import json
import secrets
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import pytest
from cubeloop.hitl import ScriptedChannel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.agents.actions.capabilities.skills import (
    InstallInput,
    PublishSkillInput,
    SkillDeps,
    build_skills_capability,
)
from cubeplex.agents.actions.context import ScopeContext
from cubeplex.agents.actions.types import ActionPermissionDenied
from cubeplex.models import Artifact, Organization, Role, UserSandbox, Workspace
from cubeplex.skills.cache import SkillCache
from cubeplex.skills.service import SkillCatalogService
from cubeplex.skills.sources.registry import SkillsAdapterManager
from cubeplex.tools.builtin.persona import PersonaUpdateArgs, create_persona_tools
from tests.e2e.conftest import (
    _ensure_test_user_membership,
    _lifespan_context,
    _login_and_attach,
    _seed_same_ws_admin_and_member,
)
from tests.e2e.test_topics import _add_extra_workspace_member

pytestmark = pytest.mark.e2e


async def test_public_workspace_access(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    app, owner, pw, alice, alice_pw, ws = await _seed_same_ws_admin_and_member()
    bob_id, bob, bob_pw = await _add_extra_workspace_member(ws)
    async with session_factory() as session:
        workspace = await session.get(Workspace, ws)
        assert workspace
        org = await session.get(Organization, workspace.org_id)
        assert org
        org.public_workspace_id = ws
        org_id = org.id
        session.add(
            UserSandbox(
                org_id=org_id,
                workspace_id=ws,
                scope_type="user",
                scope_id=bob_id,
                user_id=bob_id,
                image="legacy",
            )
        )
        await session.commit()
        outsider = f"other-{secrets.token_hex(6)}@example.com"
        _, _, other_pw = await _ensure_test_user_membership(
            session, email=outsider, role=Role.ADMIN
        )

    app.state.deployment_mode = "multi_tenant"
    async with _lifespan_context(app), AsyncExitStack() as stack:

        async def login(email: str, password: str) -> httpx.AsyncClient:
            client = await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
            )
            await _login_and_attach(client, email, password)
            return client

        admin = await login(owner, pw)
        member = await login(alice, alice_pw)
        peer = await login(bob, bob_pw)
        other = await login(outsider, other_pw)
        root = f"/api/v1/ws/{ws}"
        private = await member.post(
            "/api/v1/workspaces", json={"name": "Personal", "org_id": org_id}
        )
        personal = f"/api/v1/ws/{private.json()['id']}"
        payload = {"system_prompt": "shared"}
        assert (await admin.put(f"{root}/settings/agent", json=payload)).status_code == 200
        assert (await member.put(f"{personal}/settings/agent", json=payload)).status_code == 200
        assert (await member.put(f"{root}/settings/agent", json=payload)).status_code == 403
        assert (await other.get(f"{root}/members")).status_code == 403
        assert bob in (await admin.get(f"{root}/members")).text
        roster = await member.get(f"{root}/members")
        assert bob_id in roster.text and bob not in roster.text
        available = await member.get(f"{personal}/members/available")
        assert bob_id in available.text and bob not in available.text
        added = await member.post(f"{personal}/members", json={"user_id": bob_id, "role": "member"})
        assert added.status_code == 201 and bob not in added.text
        assert bob not in (await member.get(f"{personal}/members")).text
        assert (await admin.post(f"/api/v1/workspaces/{ws}/archive")).status_code == 409
        assert (await admin.delete(f"/api/v1/workspaces/{ws}")).status_code == 409
        env = {"env_name": "MY_TOKEN", "secret_value": "mine", "is_secret": False}
        assert (await member.post(f"{root}/sandbox-env/workspace", json=env)).status_code == 403
        assert (await member.post(f"{root}/sandbox-env/me", json=env)).status_code == 201
        assert "MY_TOKEN" not in (await peer.get(f"{root}/sandbox-env/me")).text
        assert (await member.delete(f"{root}/settings/skills/unknown")).status_code == 403
        assert (await member.post(f"{root}/skills/publish", json={})).status_code == 403
        draft = {"name": "Test", "system_prompt": "test", "model_id": "test"}
        assert (await member.post(f"{root}/agents", json=draft)).status_code == 403
        assert (await member.delete(f"{root}/mcp/templates/unknown")).status_code == 403
        conv = (await peer.post(f"{root}/conversations")).json()["id"]
        async with session_factory() as session:
            artifact = Artifact(
                org_id=org_id,
                workspace_id=ws,
                conversation_id=conv,
                name="Private",
                artifact_type="text",
                path="private.txt",
            )
            session.add(artifact)
            await session.commit()
            artifact_id = artifact.id
        publish = await admin.post(f"{root}/skills/publish", json={"artifact_id": artifact_id})
        assert publish.status_code == 400 and "not found" in publish.text
        for viewer in [member, admin]:
            for suffix in ["", "/artifacts", "/attachments"]:
                assert (await viewer.get(f"{root}/conversations/{conv}{suffix}")).status_code == 404
            params = {"conversation_id": conv}
            for endpoint in ["terminal", "files", "status"]:
                assert (
                    await viewer.get(f"{root}/sandbox/{endpoint}", params=params)
                ).status_code == 404
            upload = await viewer.post(
                f"{root}/sandbox/files/upload",
                params={**params, "path": "/workspace/file.txt"},
                files={"file": ("file.txt", b"x")},
            )
            assert upload.status_code == 404
            deny = await viewer.post("/api/v1/shares", json=params)
            assert deny.status_code == 404
        share = await peer.post(
            "/api/v1/shares", json={"conversation_id": conv, "scope": "workspace"}
        )
        assert share.status_code == 201, share.text
        link = f"/api/v1/shares/{share.json()['id']}"
        assert (await member.get(link)).status_code == 200
        assert (await other.get(link)).status_code == 404
        alice_id = (await member.get("/api/v1/auth/me")).json()["id"]
        async with session_factory() as session:
            catalog = SkillCatalogService(session=session, cache=SkillCache(tmp_path))
            deps = SkillDeps(catalog, session, SkillsAdapterManager([]), org_id, org.slug, ws)
            operations = {op.name: op for op in build_skills_capability(deps).operations}
            stale_admin = ScopeContext(org_id, ws, alice_id, Role.ADMIN)
            for name, body in [
                ("install", InstallInput(candidate_id="candidate")),
                ("publish_skill", PublishSkillInput(artifact_id=artifact_id)),
            ]:
                with pytest.raises(ActionPermissionDenied):
                    await operations[name].handler(stale_admin, session, body)

        tools = create_persona_tools(
            actor_user_id=alice_id,
            org_id=org_id,
            workspace_id=ws,
            channel=ScriptedChannel([{"confirm": "yes"}]),
        )
        update = next(t for t in tools if t.name == "persona_update")
        result = await update.execute(
            "member", PersonaUpdateArgs(system_prompt="changed"), signal=None, on_update=None
        )
        assert json.loads(result.content[0].text)["reason"] == "not_allowed"
        assert (await admin.get(f"{root}/settings/agent")).json()["system_prompt"] == "shared"
        topic = await peer.post(
            f"{root}/topics",
            json={"title": "Team", "sandbox_mode": "creator", "member_user_ids": [alice_id]},
        )
        topic_id = topic.json()["topic"]["id"]
        details = await member.get(f"{root}/topics/{topic_id}")
        assert details.status_code == 200 and bob_id in details.text and bob not in details.text
        params = {"conversation_id": topic.json()["conversation"]["id"]}
        status = f"{root}/sandbox/status"
        assert (await member.get(status, params=params)).json()["status"] == "absent"
        assert (await peer.get(status, params=params)).json()["status"] == "running"

        group = f"{root}/conversations/{conv}"
        invite = await peer.post(f"{group}/invite-to-group", json={"user_ids": [alice_id]})
        assert invite.status_code == 201 and bob not in invite.text
        assert (await peer.get(status)).json()["status"] == "running"
        upgrade = await peer.post(f"{group}/upgrade-to-topic", json={"title": "Group"})
        assert upgrade.status_code == 201, upgrade.text
        assert (await peer.get(status)).json()["status"] == "running"
        assert (await member.get(status, params={"conversation_id": conv})).json()[
            "status"
        ] == "absent"
