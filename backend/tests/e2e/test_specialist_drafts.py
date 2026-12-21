from typing import Any

import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.models import Credential
from cubeplex.models.agent_role import AgentDefinition, AgentRevision, OrganizationAgent
from tests.e2e.external_fixtures import Clients


@pytest.mark.parametrize("organization", [True, False])
async def test_specialist_draft_owns_access(
    four_layer_admin_and_member: Clients,
    session_factory: async_sessionmaker[AsyncSession],
    organization: bool,
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    scope = "/api/v1/admin" if organization else f"/api/v1/ws/{ws}"
    path = scope + ("/agents" if organization else "/external-workers")
    body = {
        "name": "Search",
        "protocol": "workflow",
        "endpoint": "https://10.0.0.7/v1",
        "api_key": "hidden-key",
    }
    assert (await member.post(path, json=body)).status_code == 403
    result = await admin.post(path, json=body)
    assert result.is_success, result.text
    assert "hidden-key" not in result.text
    key = result.json()["id"]
    item = f"{path}/{key}"
    read = await admin.get(item + ("" if organization else "/manage"))
    assert "hidden-key" not in read.text
    draft = read.json()["draft"]
    assert "api_key" not in draft and draft["protocol"] == "workflow"
    assert (await admin.get(scope + "/external-agents")).status_code == 404
    model = OrganizationAgent if organization else AgentDefinition

    async def reference() -> str:
        async with session_factory() as db:
            row = await db.get(model, key)
            assert row and row.credential_id and "api_key" not in row.draft
            return row.credential_id

    first = await reference()
    edit = item + "/draft"
    for patch in ({"protocol": "agent"}, {"protocol": "invalid"}, {"connection_id": "bad"}):
        rejected = await admin.put(edit, json={**body, **patch})
        assert rejected.status_code == 422 and "hidden-key" not in rejected.text
    assert (await admin.put(edit, json={**draft, "name": "Rename"})).is_success
    assert await reference() == first
    changed = {**draft, "endpoint": "https://10.0.0.8/v1"}
    assert (await admin.put(edit, json=changed)).status_code == 422
    assert (await admin.put(edit, json={**changed, "api_key": "rotated"})).is_success
    second = await reference()
    assert second != first
    assert (await member.delete(item)).status_code == 403
    assert (await admin.delete(item)).status_code == 204
    async with session_factory() as db:
        assert await db.get(model, key) is None
        assert await db.get(Credential, first) is None
        assert await db.get(Credential, second) is None


async def test_workspace_specialist_release(
    four_layer_admin_and_member: Clients,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    path = f"/api/v1/ws/{ws}/external-workers"
    endpoint = "http://10.2.3.4/v1"
    body = {"name": "Ask", "protocol": "workflow", "endpoint": endpoint, "api_key": "secret1"}
    assert (await admin.post("/api/v1/admin/agents", json=body)).is_success
    first = (await admin.post(path, json=body)).json()
    assert not first["duplicate"]
    item = path + "/" + first["id"]
    assert (await admin.post(path, json=body)).json()["duplicate"]
    assert (await member.post(item + "/check")).status_code == 403
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        info = network.get(endpoint + "/info").respond(json={"mode": "agent"})
        assert (await admin.post(item + "/check")).json()["last_check"]["error"] == "incompatible"
        assert (await admin.post(item + "/publish")).status_code == 422
        info.respond(json={"mode": "workflow"})
        network.get(endpoint + "/parameters").respond(json={"user_input_form": []})
        checked = (await admin.post(item + "/check")).json()
        assert checked["last_check"]["capabilities"]["mode"] == "workflow"
        preview = await admin.post(item + "/preview")
        assert preview.is_success and "credential_id" not in preview.json()
        live = (await admin.post(item + "/publish")).json()["active_revision_id"]
        change = await admin.put(item + "/draft", json={**body, "api_key": "secret2"})
        assert not change.json()["duplicate"] and change.json()["last_check"] is None
        assert (await admin.post(item + "/publish")).status_code == 422
        assert (await member.get(item)).json()["available"]
        await admin.post(item + "/check")
        assert info.calls.last.request.headers["Authorization"] == "Bearer secret2"
        updated = (await admin.post(item + "/publish")).json()["active_revision_id"]
        async with session_factory() as db:
            v1, v2 = await db.get(AgentRevision, live), await db.get(AgentRevision, updated)
            assert v1 and v2 and v1.snapshot["credential_id"] != v2.snapshot["credential_id"]
            assert "secret2" not in str(v2.snapshot)
        assert (await admin.post(item + f"/revisions/{live}/restore")).is_success
        await admin.post(item + "/check")
        assert info.calls.last.request.headers["Authorization"] == "Bearer secret1"
        async with session_factory.begin() as db:
            credential = await db.get(Credential, v1.snapshot["credential_id"])
            assert credential
            credential.value_revision += 1
        assert (await admin.post(item + "/publish")).status_code == 422
        assert (await admin.post(item + f"/revisions/{live}/restore")).status_code == 422
        assert (await member.get(item)).json()["active_revision_id"] == updated


async def test_agent_discovery_and_refresh(four_layer_admin_and_member: Clients) -> None:
    (admin, ws, _), _member = four_layer_admin_and_member
    path = f"/api/v1/ws/{ws}/external-workers"
    url = "http://10.2.3.4/v1"
    body = {"name": "Agent", "protocol": "agent", "endpoint": url, "api_key": "private-key"}
    item = path + "/" + (await admin.post(path, json=body)).json()["id"]

    async def refresh() -> dict[str, Any]:
        response = await admin.post(item + "/check")
        assert response.is_success and "private-key" not in response.text
        check: dict[str, Any] = response.json()["last_check"]
        return check

    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        info = network.get(url + "/info").respond(json={"mode": "agent-chat"})
        assert (await refresh())["error"] == "legacyAgent"
        info.respond(json={"mode": "advanced-chat"})
        assert (await refresh())["error"] == "agentModeMismatch"
        info.respond(json={"mode": "agent"})
        params = network.get(url + "/parameters").respond(404)
        assert (await refresh())["error"] == "agentUnavailable"
        assert (await admin.post(item + "/publish")).status_code == 422
        fields = [
            {"checkbox": {"variable": "query", "default": False, "required": True}},
            {"select": {"variable": "区", "options": ["A", "B"], "default": "B"}},
            {"future": {"variable": "other", "config": {"nested": 0}}},
        ]
        params.respond(json={"user_input_form": fields, "file_upload": {"enabled": False}})
        first = await refresh()
        assert first["capabilities"]["user_input_form"] == fields
        assert first["capabilities"]["file_upload"] == {"enabled": False}
        assert params.calls.last.request.headers["Authorization"] == "Bearer private-key"
        params.respond(
            json={
                "user_input_form": [
                    {"number": {"variable": "query", "default": 0}},
                    {"paragraph": {"variable": "new"}},
                ]
            }
        )
        second = await refresh()
        assert second["checked_at"] >= first["checked_at"]
        assert second["capabilities"]["form_changes"] == {
            "query": "changed",
            "区": "removed",
            "other": "removed",
            "new": "added",
        }
        assert (await admin.post(item + "/publish")).is_success
        assert (
            await admin.post(path, json={**body, "input_mapping": {"a": "b"}})
        ).status_code == 422
