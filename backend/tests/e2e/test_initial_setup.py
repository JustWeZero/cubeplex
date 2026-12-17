"""Setup must never hand a used installation to an anonymous caller."""

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from alembic.config import Config
from fastapi_users.password import PasswordHelper
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from cubeplex.api.app import mount_plugin_routes
from cubeplex.cache import reset_for_tests, set_redis
from cubeplex.config import config
from cubeplex.db.engine import _build_database_url
from cubeplex.models import OrgSkillInstall, Skill, User
from cubeplex.services.initial_setup import reconcile_defaults
from tests.e2e.conftest import _make_memory_test_app
from tests.e2e.helpers import csrf_cookie_name
from tests.e2e.test_background_task_migration import _isolated_database_ddl

INFO = "/api/v1/system/info"
SETUP = "/api/v1/system/setup"
BODY = {
    "org_name": "Company",
    "org_slug": "company",
    "workspace_name": "Everyone",
    "display_name": "Owner",
    "email": "owner@example.com",
    "password": "MyPass123456!",
}


def migrate(target: str) -> None:
    settings = Config()
    settings.set_main_option("script_location", str(Path(__file__).parents[2] / "alembic"))
    command.upgrade(settings, target)


@pytest_asyncio.fixture
async def installation() -> AsyncIterator[tuple[httpx.AsyncClient, AsyncSession]]:
    import cubeplex.db as db

    original_maker = db.async_session_maker
    original = str(config.get("database.name"))
    assert original.startswith("cubeplex_test")
    name = f"cubeplex_test_lifecycle_{uuid4().hex[:12]}"
    admin = make_url(_build_database_url()).set(database="postgres")
    await asyncio.to_thread(_isolated_database_ddl, admin, name, drop=False)
    try:
        config.set("database.name", name)
        await asyncio.to_thread(migrate, "6130134a0ea5")
        engine = create_async_engine(_build_database_url(), poolclass=NullPool)
        app = _make_memory_test_app()
        mount_plugin_routes(app)
        app.state.deployment_mode = "single_tenant"
        async with (
            AsyncSession(engine) as session,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client,
        ):
            yield client, session
    finally:
        db.async_session_maker = original_maker
        config.set("database.name", original)
        await asyncio.to_thread(_isolated_database_ddl, admin, name, drop=True)


@pytest.mark.parametrize("source", ["migration", "empty", "legacy"])
async def test_installation(
    installation: tuple[httpx.AsyncClient, AsyncSession], source: str
) -> None:
    client, db = installation
    assert await db.scalar(text("SELECT id FROM workspaces")) == "default-ws"
    if source == "empty":
        await db.execute(text("TRUNCATE organizations CASCADE"))
    if source == "legacy":
        admin = User(
            email=BODY["email"],
            hashed_password=PasswordHelper().hash(BODY["password"]),
            is_verified=True,
        )
        db.add(admin)
        await db.flush()
        # Insert only the columns that exist in this pre-upgrade schema.
        await db.execute(
            text(
                "INSERT INTO organization_memberships (org_id, user_id, role, created_at, updated_at) "
                "VALUES ('default-org', :user_id, 'admin', now(), now())"
            ),
            {"user_id": admin.id},
        )
    await db.commit()
    await asyncio.to_thread(migrate, "head")
    info = (await client.get(INFO)).json()
    if source == "legacy":
        assert info["setup_state"] == "recovery"
        assert (await client.post(SETUP, json=BODY)).status_code == 409
        login = await client.post(
            "/api/v1/auth/login", data={"username": BODY["email"], "password": BODY["password"]}
        )
        assert login.status_code in (200, 204)
        assert (await client.get("/api/v1/auth/me")).json()["org_memberships"][0]["role"] == "admin"
        return
    assert info["setup_state"] == "required"
    responses = await asyncio.gather(
        client.post(SETUP, json=BODY),
        client.post(SETUP, json={**BODY, "email": "second@example.com"}),
    )
    assert sorted(r.status_code for r in responses) == [201, 409]
    ws = next(r.json()["workspace_id"] for r in responses if r.status_code == 201)
    if source == "migration":
        assert ws == "default-ws"
    assert (await client.get(INFO)).json()["setup_state"] == "ready"
    assert await db.scalar(text("SELECT count(*) FROM users")) == 1
    assert await db.scalar(text("SELECT role FROM organization_memberships")) == "owner"
    assert await db.scalar(text("SELECT role FROM memberships")) == "admin"
    assert (await client.get("/api/v1/auth/me")).status_code == 200


async def test_setup_key_and_rollback(installation: tuple[httpx.AsyncClient, AsyncSession]) -> None:
    client, db = installation
    await asyncio.to_thread(migrate, "head")
    key = secrets.token_urlsafe()
    digest = hashlib.sha256(key.encode()).hexdigest()
    previous = config.get("auth.setup_key_sha256")
    try:
        config.set("auth.setup_key_sha256", digest)
        info = await client.get(INFO)
        assert info.json()["setup_key_required"] and digest not in info.text
        assert (await client.post(SETUP, json=BODY)).status_code == 403
        await db.execute(text("ALTER TABLE memberships ADD CONSTRAINT reject CHECK(false)"))
        await db.commit()
        body = {**BODY, "setup_key": key}
        assert (await client.post(SETUP, json=body)).status_code == 500
        assert await db.scalar(text("SELECT count(*) FROM users")) == 0
        assert await db.scalar(text("SELECT count(*) FROM initial_setup")) == 0
        assert await db.scalar(text("SELECT name FROM organizations")) == "Default"
        await db.execute(text("ALTER TABLE memberships DROP CONSTRAINT reject"))
        await db.commit()
        assert (await client.post(SETUP, json=body)).status_code == 201
        client.cookies.clear()
        replay = await client.post(SETUP, json=body, headers={"X-Forwarded-For": "10.0.0.2"})
        assert replay.status_code == 409
        assert await db.scalar(text("SELECT consumed_key_sha256 FROM initial_setup")) == digest
        await db.execute(text("TRUNCATE users, organizations CASCADE"))
        await db.commit()
        assert (await client.get(INFO)).json()["setup_state"] == "recovery"
    finally:
        config.set("auth.setup_key_sha256", previous)


async def test_catalog_retry_preserves_policy(
    installation: tuple[httpx.AsyncClient, AsyncSession],
) -> None:
    client, db = installation
    await asyncio.to_thread(migrate, "head")
    for name in ("existing", "missing"):
        skill = Skill(source="preinstalled", name=name, current_version="1", description=name)
        db.add(skill)
        await db.flush()
        if name == "existing":
            db.add(
                OrgSkillInstall(
                    org_id="default-org", skill_id=skill.id, installed_version="1", auto_bind=True
                )
            )
    await db.flush()
    await db.execute(
        text(
            "ALTER TABLE org_skill_installs ADD CONSTRAINT reject "
            "CHECK(installed_by_user_id IS NULL)"
        )
    )
    await db.commit()
    assert (await client.post(SETUP, json=BODY)).status_code == 201
    assert await db.scalar(text("SELECT defaults_pending FROM initial_setup"))
    assert (await client.get("/api/v1/auth/me")).status_code == 200
    await db.execute(text("ALTER TABLE org_skill_installs DROP CONSTRAINT reject"))
    await db.execute(text("UPDATE org_skill_installs SET auto_bind = false"))
    await db.commit()
    await reconcile_defaults(db)
    await reconcile_defaults(db)
    assert not await db.scalar(text("SELECT defaults_pending FROM initial_setup"))
    rows = await db.execute(
        text(
            "SELECT name,auto_bind FROM org_skill_installs "
            "JOIN skills ON skill_id=skills.id ORDER BY name"
        )
    )
    assert rows.all() == [("existing", False), ("missing", True)]


async def test_modified_placeholder_is_not_claimable(
    installation: tuple[httpx.AsyncClient, AsyncSession],
) -> None:
    client, db = installation
    await db.execute(text("UPDATE agent_configs SET system_prompt = 'production'"))
    await db.commit()
    await asyncio.to_thread(migrate, "head")
    assert (await client.get(INFO)).json()["setup_state"] == "recovery"
    assert (await client.post(SETUP, json=BODY)).status_code == 409


async def test_public_landing(installation: tuple[httpx.AsyncClient, AsyncSession]) -> None:
    client, db = installation
    await asyncio.to_thread(migrate, "head")
    public = (await client.post(SETUP, json=BODY)).json()["workspace_id"]
    client.cookies.clear()
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "employee@example.com", "password": BODY["password"]},
    )
    assert response.status_code == 201, response.text
    assert response.json()["default_workspace_id"] == public
    employee = {"username": "employee@example.com", "password": BODY["password"]}
    assert (await client.post("/api/v1/auth/login", data=employee)).is_success
    spaces = (await client.get("/api/v1/workspaces")).json()
    assert {row["name"]: row["role"] for row in spaces} == {
        "Everyone": "member",
        "Personal": "admin",
    }
    await client.get(INFO)
    client.headers["X-CSRF-Token"] = client.cookies[csrf_cookie_name()]
    settings = "/api/v1/admin/org"
    assert (await client.patch(settings, json={"registration_policy": "closed"})).status_code == 403
    personal = next(row["id"] for row in spaces if row["name"] == "Personal")
    landing = "/api/v1/auth/landing"
    assert (await client.get(landing)).json()["workspace_id"] == public
    assert (await client.post(landing, json={"workspace_id": personal})).is_success
    client.cookies.clear()
    await client.post("/api/v1/auth/login", data=employee)
    assert (await client.get(landing)).json()["workspace_id"] == personal
    assert (await client.get(landing, params={"workspace_id": public})).json()[
        "workspace_id"
    ] == public
    await db.execute(text("UPDATE workspaces SET archived_at=now() WHERE name='Personal'"))
    await db.commit()
    assert (await client.get(landing)).json()["workspace_id"] == public
    await db.execute(text("UPDATE workspaces SET archived_at=NULL WHERE name='Personal'"))
    await db.execute(text("DELETE FROM memberships WHERE role='member'"))
    await db.commit()
    client.cookies.clear()
    await client.post("/api/v1/auth/login", data=employee)
    unavailable = await client.get(landing, params={"workspace_id": public})
    assert unavailable.json()["workspace_id"] == personal
    assert len((await client.get("/api/v1/workspaces")).json()) == 1


async def test_invited_registration(installation: tuple[httpx.AsyncClient, AsyncSession]) -> None:
    client, db = installation
    await asyncio.to_thread(migrate, "head")
    public = (await client.post(SETUP, json=BODY)).json()["workspace_id"]
    await client.get(INFO)
    client.headers["X-CSRF-Token"] = client.cookies[csrf_cookie_name()]
    settings = "/api/v1/admin/org"
    register = "/api/v1/auth/register"
    assert (await client.get(settings)).json()["registration_policy"] == "open"
    token = (await client.post("/api/v1/admin/orgs/invites", json={"role": "admin"})).json()[
        "token"
    ]
    credentials = {"email": "invited@example.com", "password": BODY["password"]}
    for mode in ("closed", "invite_only"):
        assert (await client.patch(settings, json={"registration_policy": mode})).is_success
        result = await client.post(
            register, json={**credentials, **({"invite_token": token} if mode == "closed" else {})}
        )
        assert result.status_code == 403, result.text
        from fastapi_users.db import SQLAlchemyUserDatabase

        from cubeplex.auth.users import UserManager
        from cubeplex.sso.identity import SSOLoginRejected, resolve_identity

        previous = config.get("deployment.mode")
        try:
            config.set("deployment.mode", "single_tenant")
            with pytest.raises(SSOLoginRejected, match="registration_disabled"):
                await resolve_identity(
                    db,
                    user_manager=UserManager(SQLAlchemyUserDatabase(db, User)),
                    provider_type="google",
                    provider_id="google",
                    external_id="denied",
                    external_email="denied@example.com",
                    email_verified=True,
                )
        finally:
            await db.rollback()
            config.set("deployment.mode", previous)
    client.cookies.clear()
    result = await client.post(register, json={**credentials, "invite_token": token})
    assert result.status_code == 201, result.text
    assert result.json()["default_workspace_id"] == public
    assert (
        await client.post(register, json={**credentials, "invite_token": token})
    ).status_code == 400
    await client.post(
        "/api/v1/auth/login", data={"username": credentials["email"], "password": BODY["password"]}
    )
    assert (await client.get("/api/v1/auth/me")).json()["org_memberships"][0]["role"] == "admin"


async def test_registration_otp_lands_once(
    installation: tuple[httpx.AsyncClient, AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = installation
    await asyncio.to_thread(migrate, "head")
    public = (await client.post(SETUP, json=BODY)).json()["workspace_id"]
    client.cookies.clear()
    email = f"verified-{uuid4().hex}@example.com"
    codes: list[str] = []

    class Mailbox:
        async def send(self, *, context: dict[str, str], **kwargs: object) -> None:
            codes.append(context["code"])

    monkeypatch.setattr("cubeplex.auth.email_otp.get_email_service", Mailbox)
    redis_client: Redis = Redis.from_url(config.get("redis.url"), decode_responses=True)
    set_redis(redis_client)
    previous = config.get("auth.email_verification.enabled")
    try:
        config.set("auth.email_verification.enabled", True)
        body = {"email": email, "password": BODY["password"]}
        result = await client.post("/api/v1/auth/register", json=body)
        assert result.json()["verification_required"]
        login = await client.post(
            "/api/v1/auth/login", data={"username": email, "password": BODY["password"]}
        )
        assert login.status_code == 403
        otp = {"email": email, "code": codes[0]}
        assert (await client.post("/api/v1/auth/verify-otp", json=otp)).is_success
        assert (await client.get("/api/v1/auth/landing")).json()["workspace_id"] == public
        assert len((await client.get("/api/v1/workspaces")).json()) == 2
        client.cookies.clear()
        assert (await client.post("/api/v1/auth/verify-otp", json=otp)).status_code == 400
        assert (await client.post("/api/v1/auth/register", json=body)).status_code == 400
        assert (await client.get(INFO)).json()["setup_state"] == "ready"
    finally:
        reset_for_tests()
        await redis_client.aclose()
        config.set("auth.email_verification.enabled", previous)
