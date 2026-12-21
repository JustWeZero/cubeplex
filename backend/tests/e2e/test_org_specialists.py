from secrets import token_hex

import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.models import Organization
from cubeplex.models.agent_role import AgentDefinition, OrganizationAgent
from tests.e2e.external_fixtures import Clients


async def test_org_specialist_distribution(
    four_layer_admin_and_member: Clients, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    path = "/api/v1/admin/agents"
    workers = f"/api/v1/ws/{ws}/external-workers"
    body = {
        "name": "Search",
        "protocol": "workflow",
        "endpoint": "https://10.0.0.7/v1",
        "api_key": "org-secret",
    }
    source = (await admin.post(path, json=body)).json()["id"]
    item = f"{path}/{source}"
    assert (await member.post(item + "/check")).status_code == 403

    async def publish() -> str:
        with respx.mock as network:
            network.post(url__startswith="http://test/").pass_through()
            network.get(body["endpoint"] + "/info").respond(json={"mode": "workflow"})
            network.get(body["endpoint"] + "/parameters").respond(json={"user_input_form": []})
            checked = await admin.post(item + "/check")
            assert checked.is_success, checked.text
            assert "org-secret" not in checked.text
            result = await admin.post(item + "/publish")
            assert result.is_success, result.text
            return str(result.json()["active_revision_id"])

    async def distribute(version: str, targets: list[str]) -> None:
        url = item + "/distribution"
        target = {"scope": "selected", "workspace_ids": targets, "revision_id": version}
        plan = (await admin.post(url + "/preview", json=target)).json()
        result = await admin.put(url, json={**target, "token": plan["token"]})
        assert result.is_success, result.text

    async with session_factory.begin() as db:
        other = Organization(name="Other", slug=token_hex(8))
        db.add(other)
        await db.flush()
        foreign = OrganizationAgent(org_id=other.id, kind="external", draft={"name": "Other"})
        db.add(foreign)
    assert (await admin.post(f"{path}/{foreign.id}/check")).status_code == 404

    first = await publish()
    assert not (await member.get(workers)).json()
    await distribute(first, [ws])
    listing = await member.get(workers)
    assert "org-secret" not in listing.text and "credential_id" not in listing.text
    local = listing.json()[0]
    assert local["available"]
    received = (await admin.get(workers + "/manage")).json()[0]
    assert received["protocol"] == "workflow" and received["endpoint"] == body["endpoint"]
    assert "draft" not in received and "credential_id" not in received
    url = f"{workers}/{local['id']}"
    assert (await admin.put(url + "/draft", json=body)).status_code == 404
    copy = url + "/copy"
    payload = {"revision_id": local["active_revision_id"]}
    assert (await admin.post(f"{workers}/{foreign.id}/copy", json=payload)).status_code == 404
    assert (await admin.post(copy, json=payload)).status_code == 422
    payload["api_key"] = "local-secret"
    assert (await member.post(copy, json=payload)).status_code == 403
    bad = await admin.post(copy, json={**payload, "credential_id": "fake"})
    assert bad.status_code == 422 and "local-secret" not in bad.text
    private = await admin.post(copy, json=payload)
    assert private.is_success, private.text
    assert "local-secret" not in private.text and not private.json().get("last_check")
    async with session_factory() as db:
        original = await db.get(OrganizationAgent, source)
        clone = await db.get(AgentDefinition, private.json()["id"])
        assert original and clone and clone.credential_id != original.credential_id
        assert clone.credential_id and not clone.source_agent_id and not clone.active_revision_id

    assert (await admin.put(item + "/draft", json={**body, "name": "New"})).is_success
    assert (await member.get(workers)).json()[0]["name"] == "Search"
    second = await publish()
    assert (await admin.post(copy, json=payload)).status_code == 409
    assert (await member.get(workers)).json()[0]["name"] == "New"
    await distribute(second, [])
    assert not (await member.get(workers)).json()
    assert (await admin.post(copy, json=payload)).status_code == 404
    assert (await admin.get(f"{workers}/{private.json()['id']}/manage")).is_success


async def test_anonymous_private_copy(four_layer_admin_and_member: Clients) -> None:
    (admin, ws, _), _ = four_layer_admin_and_member
    endpoint = "https://10.0.0.7/v1"
    path = "/api/v1/admin/agents"
    body = {"name": "Math", "endpoint": endpoint, "protocol": "a2a", "api_key": "org-key"}
    source = (await admin.post(path, json=body)).json()["id"]
    item = f"{path}/{source}"
    interface = {"url": endpoint, "protocolVersion": "1.0", "protocolBinding": "HTTP+JSON"}
    with respx.mock as network:
        network.post(url__startswith="http://test/").pass_through()
        card = network.get(endpoint + "/.well-known/agent-card.json").respond(
            json={"supportedInterfaces": [interface]}
        )
        assert (await admin.post(item + "/check")).is_success
        revision = (await admin.post(item + "/publish")).json()["active_revision_id"]
        target = {"scope": "all", "revision_id": revision}
        dist = item + "/distribution"
        preview = (await admin.post(dist + "/preview", json=target)).json()
        network.put(url__startswith="http://test/").pass_through()
        network.get(url__startswith="http://test/").pass_through()
        assert (await admin.put(dist, json={**target, "token": preview["token"]})).is_success
        path = f"/api/v1/ws/{ws}/external-workers"
        local = (await admin.get(path)).json()[0]
        copy = await admin.post(
            f"{path}/{local['id']}/copy", json={"revision_id": local["active_revision_id"]}
        )
        assert copy.is_success, copy.text
        checked = await admin.post(f"{path}/{copy.json()['id']}/check")
        assert checked.json()["last_check"]["reachable"]
        assert "authorization" not in card.calls.last.request.headers
