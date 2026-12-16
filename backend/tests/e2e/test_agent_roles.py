import httpx
import pytest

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
