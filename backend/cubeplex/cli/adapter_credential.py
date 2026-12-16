"""Provision bearer tokens for deployment-managed external agent bindings."""

import asyncio
import getpass
import re
import sys
import warnings

import click
from cryptography.fernet import InvalidToken
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlmodel import col

from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.db import async_session_maker, engine
from cubeplex.models import Organization
from cubeplex.repositories.credential import CredentialRepository
from cubeplex.services.credential import CredentialService


def _read_token(token_stdin: bool) -> str:
    if token_stdin:
        if sys.stdin.isatty():
            raise click.UsageError("Redirect --token-stdin from a pipe or file.")
        try:
            raw = sys.stdin.buffer.read().decode("ascii")
        except (UnicodeError, OSError):
            raise click.ClickException("Cannot read bearer token.") from None
        token = raw.removesuffix("\r\n" if raw.endswith("\r\n") else "\n")
    else:
        if not sys.stdin.isatty():
            raise click.UsageError("Use --token-stdin for a pipe or file.")
        try:
            with warnings.catch_warnings():
                # getpass normally falls back to an echoed prompt when terminal setup fails.
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Bearer token: ")
        except (getpass.GetPassWarning, OSError, EOFError):
            raise click.ClickException("Cannot use hidden input. Use --token-stdin.") from None
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise click.ClickException("Invalid bearer token.")
    return token


@click.command(
    "adapter-credential",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
@click.option("--database", required=True, help="Expected database name. Never changes the target.")
@click.option("--org-slug", required=True, help="Organization owning the workspace.")
@click.option("--name", help="Create a new credential with this name.")
@click.option("--rotate", metavar="CREDENTIAL_ID", help="Replace the token at this reference.")
@click.option("--token-stdin", is_flag=True, help="Read one bearer token from standard input.")
@click.pass_context
def adapter_credential(
    ctx: click.Context,
    database: str,
    org_slug: str,
    name: str | None,
    rotate: str | None,
    token_stdin: bool,
) -> None:
    """Store an external agent token and print its credential_id."""
    # Click's default error includes the unexpected argument, which could be a token.
    if ctx.args:
        raise click.UsageError("Unexpected arguments. Enter the token at the prompt or via stdin.")
    if not database.strip() or database != config.get("database.name"):
        raise click.ClickException("Configured database does not match --database.")
    if (
        not org_slug.strip()
        or (name is None) == (rotate is None)
        or (rotate is not None and not rotate.strip())
    ):
        raise click.UsageError("Specify an organization and exactly one of --name or --rotate.")
    if name is not None and (not name.strip() or len(name) > 128):
        raise click.UsageError("Specify a credential name of 1 to 128 characters.")
    token = _read_token(token_stdin)
    # Keep this process's stdout machine-readable even with database.echo enabled.
    engine.echo = False
    try:
        ref = asyncio.run(_store(database, org_slug, name, rotate, token))
    except IntegrityError:
        raise click.ClickException(
            "Cannot create credential. Check for a duplicate name."
        ) from None
    except SQLAlchemyError:
        raise click.ClickException("Cannot access the credential database.") from None
    click.echo(ref)


async def _store(
    database: str, org_slug: str, name: str | None, rotate: str | None, token: str
) -> str:
    try:
        backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key") or ""))
    except (AttributeError, ValueError):
        raise click.ClickException("Set a valid CUBEPLEX_AUTH__VAULT_KEY.") from None
    async with async_session_maker.begin() as db:
        if await db.scalar(select(func.current_database())) != database:
            raise click.ClickException("Connected database does not match --database.")
        org = await db.scalar(select(Organization).where(col(Organization.slug) == org_slug))
        if org is None:
            raise click.ClickException("Organization not found.")
        repo = CredentialRepository(db, org_id=org.id)
        vault = CredentialService(repo, backend, org_id=org.id, actor_user_id=None)
        if name is not None:
            return await vault.stage_create(kind="agent_adapter", name=name, plaintext=token)
        assert rotate is not None
        entry = await repo.lock(rotate)
        if entry is None or entry.kind != "agent_adapter":
            raise click.ClickException("Adapter credential not found in this organization.")
        try:
            await backend.decrypt(entry.value_encrypted)
        except InvalidToken:
            raise click.ClickException(
                "Cannot decrypt the existing credential. Check vault keys."
            ) from None
        await vault.stage_update(credential_id=rotate, plaintext=token)
        return rotate
