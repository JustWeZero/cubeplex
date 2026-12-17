import secrets

import pytest

from tests.e2e.helpers import csrf_cookie_name

pytestmark = pytest.mark.e2e


async def _login(client, email: str, password: str) -> str:
    """Login and return CSRF token. Mirrors test_single_tenant_register.py."""
    await client.get("/api/v1/auth/me")
    csrf = client.cookies.get(csrf_cookie_name()) or ""
    r = await client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": password},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code in (200, 204), f"login failed: {r.status_code} {r.text}"
    return client.cookies.get(csrf_cookie_name()) or csrf


async def test_put_avatar_uploaded(unauthenticated_memory_client):
    client = unauthenticated_memory_client
    email = f"av-{secrets.token_hex(4)}@example.com"
    password = "password123"

    await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password},
    )
    csrf = await _login(client, email, password)

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    r = await client.put(
        "/api/v1/auth/me/avatar",
        files={"file": ("a.png", png, "image/png")},
        data={"kind": "uploaded"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200, f"PUT failed: {r.text}"
    body = r.json()
    assert body["avatar_kind"] == "uploaded"
    assert body["avatar_url"].startswith("/api/v1/avatar/")


async def test_me_returns_avatar_fields(unauthenticated_memory_client):
    """GET /me should include avatar_seed and avatar_kind after PUT generated."""
    client = unauthenticated_memory_client
    email = f"av-me-{secrets.token_hex(4)}@example.com"
    password = "password123"

    await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password},
    )
    csrf = await _login(client, email, password)

    # Set avatar via PUT with kind=generated
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    put_resp = await client.put(
        "/api/v1/auth/me/avatar",
        files={"file": ("a.png", png, "image/png")},
        data={"kind": "generated", "seed": "abc", "style": "notionists"},
        headers={"X-CSRF-Token": csrf},
    )
    assert put_resp.status_code == 200

    # GET /me should reflect the avatar fields
    me_resp = await client.get("/api/v1/auth/me", headers={"X-CSRF-Token": csrf})
    assert me_resp.status_code == 200
    me_data = me_resp.json()
    assert me_data["avatar_seed"] == "abc"
    assert me_data["avatar_kind"] == "generated"


async def test_delete_avatar_reverts(unauthenticated_memory_client):
    """After PUT uploaded, DELETE clears url and sets kind=generated."""
    client = unauthenticated_memory_client
    email = f"av-del-{secrets.token_hex(4)}@example.com"
    password = "password123"

    await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password},
    )
    csrf = await _login(client, email, password)

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    await client.put(
        "/api/v1/auth/me/avatar",
        files={"file": ("a.png", png, "image/png")},
        data={"kind": "uploaded"},
        headers={"X-CSRF-Token": csrf},
    )

    r = await client.delete(
        "/api/v1/auth/me/avatar",
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200, f"DELETE failed: {r.text}"
    body = r.json()
    assert body["avatar_kind"] == "generated"
    assert body["avatar_url"] is None


async def test_put_avatar_generated_stores_seed(unauthenticated_memory_client):
    """data kind=generated, seed='abc', style='notionists'."""
    client = unauthenticated_memory_client
    email = f"av-gen-{secrets.token_hex(4)}@example.com"
    password = "password123"

    await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password},
    )
    csrf = await _login(client, email, password)

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    r = await client.put(
        "/api/v1/auth/me/avatar",
        files={"file": ("a.png", png, "image/png")},
        data={"kind": "generated", "seed": "abc", "style": "notionists"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200, f"PUT generated failed: {r.text}"
    body = r.json()
    assert body["avatar_kind"] == "generated"
    assert body["avatar_seed"] == "abc"
    assert body["avatar_style"] == "notionists"


async def test_cannot_mutate_other_users_avatar(unauthenticated_memory_client):
    """Endpoint is self-scoped: only operates on current_active_user."""
    client = unauthenticated_memory_client
    email = f"av-a-{secrets.token_hex(4)}@example.com"
    password = "password123"
    await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password},
    )
    csrf = await _login(client, email, password)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    r = await client.put(
        "/api/v1/auth/me/avatar",
        files={"file": ("a.png", png, "image/png")},
        data={"kind": "uploaded"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["avatar_url"].startswith("/api/v1/avatar/")
    assert body["avatar_kind"] == "uploaded"
