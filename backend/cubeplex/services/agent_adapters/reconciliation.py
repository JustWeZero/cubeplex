"""Read-only checks on a previously transmitted operation."""

import asyncio
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from fastapi import HTTPException
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.auth.context import RequestContext
from cubeplex.auth.dependencies import request_context
from cubeplex.db.engine import async_session_maker
from cubeplex.models import AgentTask, ExecutionAttempt, ExternalOperation, User
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.services.orchestration.tasks import TaskScope
from cubeplex.streams.conversation_events import append_event
from cubeplex.utils.time import utc_isoformat

from . import a2a, hermes
from .execution import VERIFICATION_WINDOW, audit, authenticate
from .network import connection_client
from .registry import Binding, Operations, fingerprint, resolve_operation
from .wire import Run


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    client_message_id: str = Field(min_length=1, max_length=128)
    operation_id: str
    state_version: int = Field(ge=1)
    action: Literal["query", "record"]
    conclusion: Literal["executed", "not_executed", "unknown"] | None = None
    evidence_ref: str | None = Field(default=None, min_length=1, max_length=256)


def verification(op: ExternalOperation) -> dict[str, Any]:
    delivery = op.delivery or {}
    records = delivery.get("records", [])
    if op.state != "unknown" and not records:
        return {}
    until = (
        datetime.fromisoformat(delivery["verify_until"])
        if "verify_until" in delivery
        else op.updated_at + VERIFICATION_WINDOW
    )
    can_poll = op.remote_id and delivery.get("revisions", {}).get("protocol") in ("hermes", "a2a")
    phase = "automatic" if can_poll and datetime.now(UTC) < until else "manual"
    return {
        "verification": phase if op.state == "unknown" else "verified",
        "verify_until": utc_isoformat(until),
        "state_version": len(records) + 1,
        "records": records,
    }


async def load(
    db: AsyncSession, ctx: RequestContext, task_id: str, body: Check
) -> tuple[AgentTask, ExecutionAttempt, ExternalOperation, Binding]:
    task, attempt = await TaskScope(db, ctx).load(task_id)
    op = await Operations(db, org_id=ctx.org_id, workspace_id=ctx.workspace_id).lookup(task.id)
    if not op or op.id != body.operation_id or attempt.id != op.attempt_id:
        raise HTTPException(409)
    item = await resolve_operation(db, attempt, ctx.user.id, op.target)
    if item.digest() != op.binding_hash:
        raise HTTPException(409)
    return task, attempt, op, item


def fresh(op: ExternalOperation, body: Check) -> bool:
    receipt = (op.delivery or {}).get("receipts", {}).get(body.client_message_id)
    if receipt:
        if receipt != fingerprint(body.model_dump()):
            raise HTTPException(409)
        return False
    if op.state != "unknown" or verification(op)["state_version"] != body.state_version:
        raise HTTPException(409)
    return True


async def query(
    ctx: RequestContext, task_id: str, body: Check, item: Binding, run: Run
) -> str | None:
    if not run.remote_id or item.kind not in ("a2a", "hermes"):
        return None

    async def authorize(request: httpx.Request) -> None:
        if request.method != "GET" and not a2a.is_poll(request):
            raise PermissionError
        async with async_session_maker() as db:
            _, _, op, current = await load(db, ctx, task_id, body)
            if not fresh(op, body) or not current.permits(request.url):
                raise HTTPException(409)
            await authenticate(db, request, current, ctx.user.id, ctx.org_id)

    try:
        async with asyncio.timeout(5):
            client = await connection_client(
                item.endpoint, item.settings.get("ca_pem"), item.timeout_seconds, authorize
            )
            async with client:
                if item.kind == "a2a":
                    return await a2a.query(client, run)
                return await hermes.query(client, run)
    except HTTPException:
        raise
    except Exception:
        # Poll errors (including "not found") never prove that the write failed.
        return None


async def reconcile(ctx: RequestContext, task_id: str, body: Check) -> None:
    output = None
    if body.action == "query":
        if body.conclusion or body.evidence_ref:
            raise HTTPException(422)
        async with async_session_maker() as db:
            _, attempt, op, item = await load(db, ctx, task_id, body)
            if not fresh(op, body):
                return
            if attempt.status == "running":
                raise HTTPException(409)
            run = Run(
                "",
                op.id,
                session=op.remote_session,
                remote_id=op.remote_id,
                a2a_rpc=(op.delivery or {}).get("rpc", False),
            )
        output = await query(ctx, task_id, body, item, run)
    elif not body.conclusion or not body.evidence_ref:
        raise HTTPException(422)
    async with async_session_maker.begin() as db:
        task, attempt, op, _ = await load(db, ctx, task_id, body)
        if not fresh(op, body):
            return
        if attempt.status == "running":
            raise HTTPException(409)
        now = datetime.now(UTC)
        evidence = verification(op)
        delivery = op.delivery or {}
        record = {
            "actor": ctx.user.id,
            "at": utc_isoformat(now),
            "action": body.action,
            "conclusion": "executed" if output else body.conclusion or "unknown",
            "evidence_ref": body.evidence_ref,
        }
        op.delivery = {
            **delivery,
            "verify_until": evidence["verify_until"],
            "records": [*evidence["records"], record],
            "receipts": {
                **delivery.get("receipts", {}),
                body.client_message_id: fingerprint(body.model_dump()),
            },
        }
        if output:
            op.state = "success"
            op.output = output
            op.remote_session = run.session
            if not task.cancelled and attempt.status == "reconciling":
                await audit(TaskScope(db, ctx), op, "success")
                await ExecutionAttemptRepository(db).finish_verified(task, attempt, output)
        elif (
            body.action == "record"
            and body.conclusion in {"executed", "not_executed"}
            and not task.cancelled
            and attempt.status == "reconciling"
        ):
            # A receipt settles transmission, but is never a worker result.
            op.state = "success" if body.conclusion == "executed" else "rejected"
            await ExecutionAttemptRepository(db).finish_verified(task, attempt, None)
            if attempt.status == "reconciling":
                raise HTTPException(409)
        await append_event(
            db,
            task.conversation_id,
            event_type="operation_reconciled",
            actor_user_id=ctx.user.id,
            attempt_id=attempt.id,
            task_id=task.id,
            session_id=attempt.session_id,
            run_id=attempt.run_id,
            instance_id=attempt.instance_id,
            data={
                **record,
                "operation_id": op.id,
                "state": op.state,
                "state_version": body.state_version + 1,
            },
        )


async def recover() -> None:
    """A fresh dispatcher needs only committed operation and attempt state."""
    async with async_session_maker() as db:
        rows = (
            await db.execute(
                text("""
            SELECT op.id, t.actor_user_id
            FROM external_operations op
            JOIN agent_tasks t ON t.id=op.task_id AND t.attempt_id=op.attempt_id
            JOIN execution_attempts a ON a.id=op.attempt_id
            WHERE op.state='unknown' AND op.remote_id IS NOT NULL
                AND a.status IN ('reconciling','failed') AND NOT t.cancelled
                AND op.delivery->'revisions'->>'protocol' IN ('a2a', 'hermes')
                AND COALESCE((op.delivery->>'verify_until')::timestamptz,
                             op.updated_at + CAST(:window AS interval)) > now()
            ORDER BY op.updated_at, op.id LIMIT 16
        """),
                {"window": VERIFICATION_WINDOW},
            )
        ).all()
    for key, actor in rows:
        try:
            async with async_session_maker.begin() as db:
                op = await db.get(ExternalOperation, key, with_for_update=True)
                if (
                    not op
                    or op.state != "unknown"
                    or verification(op)["verification"] != "automatic"
                ):
                    continue
                op.delivery = {
                    **(op.delivery or {}),
                    "verify_until": verification(op)["verify_until"],
                }
                op.updated_at = datetime.now(UTC)
                user = await db.get(User, actor)
                if not user or not user.is_active:
                    continue
                ctx = await request_context(op.workspace_id, user, db)
                version = verification(op)["state_version"]
                body = Check(
                    client_message_id=f"auto-{key}-{version}",
                    operation_id=key,
                    state_version=version,
                    action="query",
                )
                task_id = op.task_id
            await reconcile(ctx, task_id, body)
        except HTTPException:
            continue
        except Exception:
            logger.warning("Could not verify external operation {}", key)


async def monitor() -> None:
    while True:
        try:
            await recover()
        except Exception:
            logger.warning("External operation recovery unavailable")
        await asyncio.sleep(10)
