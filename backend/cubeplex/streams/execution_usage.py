"""Project usage only for attempts already authorized in the execution snapshot."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.auth.context import RequestContext
from cubeplex.models import Role
from cubeplex.models.billing import BillingEvent, LlmBillingEvent
from cubeplex.models.conversation_execution import ConversationExecutionAdmission
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.models.external_operation import ExternalOperation


async def add_usage(
    db: AsyncSession,
    ctx: RequestContext,
    tasks: list[dict[str, Any]],
    attempts: Sequence[ExecutionAttempt],
    *,
    trial_details: bool,
) -> None:
    roots = {t["task_id"]: t for t in tasks if t["task_id"] == t["root_task_id"]}
    if not roots:
        return
    owners = {t["task_id"]: t["root_task_id"] for t in tasks if t["root_task_id"] in roots}
    visible = {a.id: a for a in attempts if a.task_id in owners}
    ends = {
        row.id: row.run_terminal_at or row.run_finished_at
        for row in await db.scalars(
            select(ConversationExecutionAdmission).where(
                col(ConversationExecutionAdmission.id).in_(
                    [a.admission_id for a in visible.values()]
                )
            )
        )
    }
    now = datetime.now(UTC)
    earliest: dict[str, datetime] = {}
    for row in visible.values():
        if row.task_id:
            root = owners[row.task_id]
            earliest[root] = min(earliest.get(root, row.created_at), row.created_at)
    latest: dict[str, datetime] = {}
    for task in tasks:
        if task["task_id"] not in owners:
            continue
        root = task["root_task_id"]
        attempt = visible[task["attempt_id"]]
        end = ends.get(attempt.admission_id) or now
        if task["status"] not in ("completed", "failed", "cancelled"):
            end = now
        task["elapsed_ms"] = max(0, round((end - attempt.created_at).total_seconds() * 1000))
        latest[root] = max(latest.get(root, end), end)
    for key, task in roots.items():
        first = visible[task["attempt_id"]]
        task["usage"] = {
            "trial": bool(first.intent.get("trial_id")),
            "elapsed_ms": max(0, round((latest[key] - earliest[key]).total_seconds() * 1000)),
            "delegations": sum(
                1
                for t in tasks
                if t["root_task_id"] == key and t["parent_task_id"] and not t["inbox_summary"]
            ),
        }
    if ctx.role != Role.ADMIN and not trial_details:
        return
    for task in roots.values():
        task["usage"].update(calls=[], totals_micro={})
    rows = await db.execute(
        select(BillingEvent, LlmBillingEvent)
        .join(LlmBillingEvent, col(LlmBillingEvent.billing_event_id) == BillingEvent.id)
        .where(
            BillingEvent.org_id == ctx.org_id,
            BillingEvent.workspace_id == ctx.workspace_id,
            col(BillingEvent.attempt_id).in_(visible),
        )
        .order_by(col(BillingEvent.started_at), col(BillingEvent.id))
    )
    for event, detail in rows:
        if not event.attempt_id:
            continue
        attempt = visible[event.attempt_id]
        if event.trial_id != attempt.intent.get("trial_id") or not attempt.task_id:
            continue
        usage = roots[owners[attempt.task_id]]["usage"]
        totals = usage["totals_micro"]
        if detail.price_known:
            totals[event.currency] = totals.get(event.currency, 0) + event.cost_amount_micro
        fields = (detail.usage_fields or "").split(",")
        usage["calls"].append(
            {
                "id": event.id,
                "task_id": attempt.task_id,
                "attempt_id": attempt.id,
                "kind": event.event_type.removeprefix("trial_"),
                "status": event.status,
                "provider": detail.provider,
                "model": detail.model_id,
                "duration_ms": event.duration_ms,
                "currency": event.currency,
                "cost_micro": event.cost_amount_micro if detail.price_known else None,
                **{
                    field: getattr(detail, field + "_tokens") if field in fields else None
                    for field in ("input", "output", "cache_read", "cache_write")
                },
            }
        )
    for op in await db.scalars(
        select(ExternalOperation).where(
            ExternalOperation.org_id == ctx.org_id,
            ExternalOperation.workspace_id == ctx.workspace_id,
            col(ExternalOperation.attempt_id).in_(visible),
            col(ExternalOperation.state).not_in(["pending", "denied"]),
        )
    ):
        # A local validation failure can end an operation before submission.
        if "verify_until" not in (op.delivery or {}):
            continue
        roots[owners[op.task_id]]["usage"]["calls"].append(
            {
                "id": op.id,
                "task_id": op.task_id,
                "attempt_id": op.attempt_id,
                "kind": "external",
                "status": op.state,
                "provider": op.target,
                "cost_micro": None,
            }
        )
