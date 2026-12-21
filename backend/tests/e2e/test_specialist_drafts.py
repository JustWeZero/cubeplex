import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.models.agent_role import AgentDefinition, OrganizationAgent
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
    assert (await admin.get(scope + "/external-agents")).json() == []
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
    assert await reference() != first
