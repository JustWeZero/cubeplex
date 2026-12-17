"""No public registration before the first owner claims the installation."""

import secrets

import httpx
import pytest
from fastapi_users.db import SQLAlchemyUserDatabase
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.auth.email_otp import issue_otp
from cubeplex.auth.users import UserManager
from cubeplex.config import config
from cubeplex.models import User
from cubeplex.sso.identity import SSOLoginRejected, resolve_identity


async def test_first_register_cannot_claim(
    fresh_db_unauth_client_single_tenant: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    response = await fresh_db_unauth_client_single_tenant.post(
        "/api/v1/auth/register", json={"email": "owner@example.com", "password": "password123"}
    )
    assert response.status_code == 409 and "setup_required" in response.text
    async with session_factory() as db:
        previous = config.get("deployment.mode")
        try:
            config.set("deployment.mode", "single_tenant")
            with pytest.raises(SSOLoginRejected, match="setup_required"):
                await resolve_identity(
                    db,
                    user_manager=UserManager(SQLAlchemyUserDatabase(db, User)),
                    provider_type="google",
                    provider_id="google",
                    external_id="first",
                    external_email="first@example.com",
                    email_verified=True,
                )
        finally:
            config.set("deployment.mode", previous)
        assert await db.scalar(text("SELECT count(*) FROM users")) == 0


async def test_setup_verifies_email_and_password(
    fresh_db_unauth_client_single_tenant: httpx.AsyncClient,
) -> None:
    client = fresh_db_unauth_client_single_tenant
    previous = config.get("auth.email_verification.enabled")
    body = {
        "email": f"setup-{secrets.token_hex(6)}@example.com",
        "password": "Passphrase123!",
        "workspace_name": "Company",
        "org_name": "Example",
        "org_slug": "example",
        "display_name": "Example",
    }
    try:
        config.set("auth.email_verification.enabled", True)
        assert (await client.get("/api/v1/system/info")).json()["setup_email_verification_required"]
        url = "/api/v1/system/setup"
        weak = await client.post(url, json={**body, "password": "x"})
        assert weak.status_code == 400 and "weak_password" in weak.text
        assert (await client.post(url, json=body)).status_code == 400
        code = await issue_otp(body["email"])
        result = await client.post(url, json={**body, "otp": code})
        assert result.status_code == 201, result.text
        assert (await client.get("/api/v1/auth/me")).json()["is_verified"]
    finally:
        config.set("auth.email_verification.enabled", previous)
