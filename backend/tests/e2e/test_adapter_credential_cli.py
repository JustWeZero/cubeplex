"""Run the installed operator command against the same isolated vault as the workers."""

import os
import secrets
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.models import Credential, Organization
from cubeplex.repositories import OrganizationRepository
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.services.credential import CredentialService


@pytest.fixture
async def org(db_session: AsyncSession) -> AsyncIterator[Organization]:
    org = await OrganizationRepository(db_session).create("Adapters", "ops-" + secrets.token_hex(6))
    try:
        yield org
    finally:
        await db_session.execute(delete(Credential).where(col(Credential.org_id) == org.id))
        await db_session.delete(org)
        await db_session.commit()


def invoke(slug: str, *args: str, token: str) -> subprocess.CompletedProcess[str]:
    database = os.environ["CUBEPLEX_DATABASE__NAME"]
    assert os.environ["ENV_FOR_DYNACONF"] == "test" and database.startswith("cubeplex_test")
    command = [
        sys.executable,
        "-m",
        "cubeplex.cli",
        "admin",
        "adapter-credential",
        "--database",
        database,
        "--org-slug",
        slug,
        "--token-stdin",
        *args,
    ]
    result = subprocess.run(
        command,
        cwd=Path(__file__).resolve().parents[2],
        input=token + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert token not in result.stdout + result.stderr
    return result


def service(db: AsyncSession, org: Organization) -> CredentialService:
    return CredentialService(
        CredentialRepository(db, org_id=org.id),
        FernetBackend(parse_vault_keys(config.get("auth.vault_key"))),
        org_id=org.id,
        actor_user_id=None,
    )


async def test_create_and_explicit_rotation_keep_one_worker_usable_reference(
    db_session: AsyncSession, org: Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CUBEPLEX_DATABASE__ECHO", "true")
    token = "app-test.a~b+/=="
    result = invoke(org.slug, "--name", "dify", token=token)
    assert result.returncode == 0, result.stderr
    ref = result.stdout.strip()
    assert ref.startswith("cred-")
    duplicate = invoke(org.slug, "--name", "dify", token="replacement")
    assert duplicate.returncode != 0
    vault = service(db_session, org)
    assert await vault.get_decrypted(credential_id=ref, requesting_kind="agent_adapter") == token
    rotated = invoke(org.slug, "--rotate", ref, token="replacement")
    assert rotated.returncode == 0, rotated.stderr
    assert rotated.stdout.strip() == ref
    assert (
        await vault.get_decrypted(credential_id=ref, requesting_kind="agent_adapter")
        == "replacement"
    )


async def test_rotation_preserves_other_organizations_and_other_credential_kinds(
    db_session: AsyncSession, org: Organization
) -> None:
    other = await OrganizationRepository(db_session).create(
        "Other", "other-" + secrets.token_hex(6)
    )
    try:
        vault = service(db_session, org)
        for kind, slug in [("agent_adapter", other.slug), ("provider_api_key", org.slug)]:
            ref = await vault.create(kind=kind, name="existing", plaintext="unchanged")
            denied = invoke(slug, "--rotate", ref, token="not-allowed")
            assert denied.returncode != 0 and "not found" in denied.stderr.lower()
            assert await vault.get_decrypted(credential_id=ref, requesting_kind=kind) == "unchanged"
    finally:
        await db_session.delete(other)
        await db_session.commit()
