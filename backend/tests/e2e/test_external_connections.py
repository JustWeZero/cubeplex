import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.models import Credential, Workspace
from cubeplex.models.agent_role import AgentDefinition, OrganizationAgent
from cubeplex.repositories.external_connection import Connections
from tests.e2e.external_fixtures import Clients


@pytest.mark.parametrize("organization", [False, True])
async def test_manage_connection(
    four_layer_admin_and_member: Clients,
    organization: bool,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    workspace = f"/api/v1/ws/{ws}/external-agents"
    org = "/api/v1/admin/external-agents"
    path, other = (org, workspace) if organization else (workspace, org)
    payload = {
        "name": "test",
        "kind": "workflow",
        "endpoint": "http://10.2.3.4/v1",
        "api_key": "secret1",
    }
    assert (await member.post(path, json=payload)).status_code == 403
    invalid = await admin.post(path, json={**payload, "credential_id": "fake"})
    assert invalid.status_code == 422 and "secret1" not in invalid.text
    malformed = await admin.post(path, json={"api_key": "secret1"})
    assert malformed.status_code == 422 and "secret1" not in malformed.text
    response = await admin.post(path, json=payload)
    assert response.is_success and "secret1" not in response.text, response.text
    cid = response.json()["id"]
    url = path + "/" + cid
    assert (await admin.get(other + "/" + cid)).status_code == 404
    assert (await admin.get(url)).json()["plaintext_http"]
    with respx.mock as network:
        network.post(url__startswith="http://test/").pass_through()
        network.patch(url__startswith="http://test/").pass_through()
        route = network.get("http://10.2.3.4/v1/info")
        route.respond(401, text="secret1")
        failed = await admin.post(url + "/check")
        assert failed.json()["error"] == "authentication_failed" and "secret1" not in failed.text
        route.respond(json={"mode": "agent-chat"})
        assert (await admin.post(url + "/check")).json()["error"] == "incompatible"
        updated = await admin.patch(url, json={"api_key": "secret2", "enabled": True})
        assert updated.json()["last_check"] is None and "secret2" not in updated.text
        route.respond(json={"mode": "workflow"})
        parameters = network.get("http://10.2.3.4/v1/parameters")
        parameters.respond(json={"user_input_form": []})
        await admin.post(url + "/check")
        field = {"number": {"variable": "amount", "required": True}}
        parameters.respond(json={"user_input_form": [field]})
        checked = (await admin.post(url + "/check")).json()
        assert checked["capabilities"]["form_changes"] == {"amount": "added"}
        assert checked["revision"] == 2 and checked["capabilities"]["mode"] == "workflow"
        assert route.calls.last.request.headers["Authorization"] == "Bearer secret2"
    assert (await admin.get(url)).json()["last_check"] == checked
    async with session_factory.begin() as db:
        space = await db.get(Workspace, ws)
        assert space
        connection = await Connections(db, space.org_id, None if organization else ws).get(cid)
        cred = await db.get(Credential, connection.credential_id)
        assert cred and cred.value_revision == 2 and b"secret2" not in cred.value_encrypted
        draft = {"connection_id": cid}
        role = (
            OrganizationAgent(org_id=space.org_id, kind="workflow", draft=draft)
            if organization
            else AgentDefinition(org_id=space.org_id, workspace_id=ws, kind="workflow", draft=draft)
        )
        db.add(role)
    assert (await admin.get(url + "/references")).json()["agents"] == [role.id]
    assert (await admin.delete(url)).status_code == 409
    async with session_factory.begin() as db:
        await db.delete(role)
    assert (await admin.delete(url)).is_success
    async with session_factory.begin() as db:
        assert await db.get(Credential, connection.credential_id) is None
    assert (await admin.get(url)).status_code == 404


async def test_only_a2a_allows_anonymous_access(four_layer_admin_and_member: Clients) -> None:
    (admin, ws, _), _ = four_layer_admin_and_member
    path = f"/api/v1/ws/{ws}/external-agents"
    base = "http://10.2.3.4"
    payload = {"name": "anonymous", "endpoint": base}
    for kind in ("workflow", "chatflow", "agent", "hermes"):
        assert (await admin.post(path, json={**payload, "kind": kind})).status_code == 422
    response = await admin.post(path, json={**payload, "kind": "a2a"})
    assert response.is_success, response.text
    url = path + "/" + response.json()["id"]
    assert (await admin.patch(url, json={"kind": "hermes"})).status_code == 422
    with respx.mock as network:
        network.post(url__startswith="http://test/").pass_through()
        route = network.get(base + "/.well-known/agent-card.json")
        interface = {"url": base, "protocolVersion": "1.0", "protocolBinding": "JSONRPC"}
        route.respond(json={"supportedInterfaces": [interface]})
        assert (await admin.post(url + "/check")).json()["capabilities"]["agent_card"]
        assert "Authorization" not in route.calls.last.request.headers
