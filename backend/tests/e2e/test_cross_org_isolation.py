"""Verify the workspace boundary documented in backend/docs/auth.md.

A 403 discloses that the workspace exists. Within a workspace the caller
can access, another organization's resources must remain indistinguishable
from missing resources.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------- helpers


async def _create_conversation(client: httpx.AsyncClient, ws_id: str) -> str:
    r = await client.post(f"/api/v1/ws/{ws_id}/conversations", params={"title": "cross-org"})
    r.raise_for_status()
    return r.json()["id"]


async def _create_scheduled_task(client: httpx.AsyncClient, ws_id: str) -> str:
    r = await client.post(
        f"/api/v1/ws/{ws_id}/scheduled-tasks",
        json={
            "name": "cross-org",
            "prompt": "ignored",
            "schedule_kind": "interval",
            "interval_seconds": 3600,
            "target_mode": "new_each_run",
        },
    )
    r.raise_for_status()
    return r.json()["id"]


async def _create_memory(client: httpx.AsyncClient, ws_id: str) -> str:
    r = await client.post(
        f"/api/v1/ws/{ws_id}/memory",
        json={"scope": "personal", "type": "preference", "content": "cross-org-test"},
    )
    r.raise_for_status()
    return r.json()["id"]


async def _create_trigger(client: httpx.AsyncClient, ws_id: str) -> str:
    r = await client.post(
        f"/api/v1/ws/{ws_id}/triggers",
        json={
            "name": "cross-org",
            "kind": "webhook",
            "config": {},
            "enabled": True,
        },
    )
    # Triggers route may 404 in deployments that disable the feature; only
    # use this resource type when the create succeeds.
    if r.status_code >= 400:
        pytest.skip(f"triggers feature unavailable: {r.status_code} {r.text}")
    return r.json()["id"]


# ---------------------------------------------------------------- seeded org_a


@pytest_asyncio.fixture
async def org_a_seeded(
    member_client_org_a: tuple[httpx.AsyncClient, str],
) -> AsyncIterator[tuple[httpx.AsyncClient, str, dict[str, str]]]:
    """org A with one of each business resource pre-seeded."""
    client_a, ws_a = member_client_org_a
    ids = {
        "conversation": await _create_conversation(client_a, ws_a),
        "scheduled_task": await _create_scheduled_task(client_a, ws_a),
        "memory": await _create_memory(client_a, ws_a),
    }
    yield client_a, ws_a, ids


# ---------------------------------------------------------------- negative paths


def _assert_non_member(response: httpx.Response) -> None:
    assert response.status_code == 403
    assert response.json() == {"detail": "You are not a member of this workspace"}


@pytest.mark.parametrize(
    "path",
    [
        "conversations",
        "scheduled-tasks",
        "memory",
        "triggers",
        "im/accounts",
        "mcp/connectors",
        "skills",
        "settings/agent",
    ],
)
async def test_org_b_cannot_read_org_a_workspace(
    path: str,
    member_client_org_a: tuple[httpx.AsyncClient, str],
    member_client_org_b: tuple[httpx.AsyncClient, str],
) -> None:
    _, ws_a = member_client_org_a
    client_b, _ = member_client_org_b
    _assert_non_member(await client_b.get(f"/api/v1/ws/{ws_a}/{path}"))


async def test_missing_workspace_returns_404(
    member_client_org_b: tuple[httpx.AsyncClient, str],
) -> None:
    client_b, _ = member_client_org_b
    missing = await client_b.get("/api/v1/ws/ws-missing/conversations")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "Workspace 'ws-missing' not found"}


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "conversations/{conversation}"),
        ("GET", "conversations/{conversation}/messages"),
        ("DELETE", "conversations/{conversation}"),
        ("GET", "scheduled-tasks/{scheduled_task}"),
        ("DELETE", "scheduled-tasks/{scheduled_task}"),
        ("PATCH", "memory/{memory}"),
        ("DELETE", "memory/{memory}"),
    ],
)
async def test_org_b_cannot_access_org_a_resource_through_either_workspace(
    method: str,
    path: str,
    org_a_seeded: tuple[httpx.AsyncClient, str, dict[str, str]],
    member_client_org_b: tuple[httpx.AsyncClient, str],
) -> None:
    client_a, ws_a, ids = org_a_seeded
    client_b, ws_b = member_client_org_b
    resource = path.format(**ids)
    body = {"content": "unauthorized change"} if method == "PATCH" else None
    original = f"/api/v1/ws/{ws_a}/{resource}"
    _assert_non_member(await client_b.request(method, original, json=body))

    foreign = await client_b.request(method, f"/api/v1/ws/{ws_b}/{resource}", json=body)
    assert foreign.status_code == 404
    if resource.startswith("memory/"):
        memories = await client_a.get(f"/api/v1/ws/{ws_a}/memory")
        memories.raise_for_status()
        item = next(m for m in memories.json()["items"] if m["id"] == ids["memory"])
        assert item["content"] == "cross-org-test"
    elif method == "DELETE":
        assert (await client_a.get(original)).status_code == 200


async def test_org_b_cannot_send_message_to_org_a_conversation(
    org_a_seeded: tuple[httpx.AsyncClient, str, dict[str, str]],
    member_client_org_b: tuple[httpx.AsyncClient, str],
) -> None:
    client_a, ws_a, ids = org_a_seeded
    client_b, ws_b = member_client_org_b
    path = f"conversations/{ids['conversation']}/messages"
    body = {"client_message_id": "cross-org-send", "content": "leak this"}
    original = f"/api/v1/ws/{ws_a}/{path}"
    _assert_non_member(await client_b.post(original, json=body))
    foreign = await client_b.post(f"/api/v1/ws/{ws_b}/{path}", json=body)
    assert foreign.status_code == 404
    history = await client_a.get(original)
    history.raise_for_status()
    assert history.json()["messages"] == []
